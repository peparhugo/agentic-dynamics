"""Deploy-gate detection: firebase production commands and output signatures.

Extracted from :mod:`agentic_dynamics.runtime.workflow_runner`; names are re-exported
there for existing callers and tests.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# ── Deploy gate (cap_runner_hardening p2) ──────────────────────────────────────────────────
#
# The measured disease: terra ran ``firebase deploy`` from a non-deploy phase and silently
# overwrote the production site (the revamp2 p3 session — the replay evidence is the transcript
# line whose bash input was ``firebase deploy --only hosting && firebase deploy --only hosting
# --project agentic-dynamics``). The gate is the technical, deterministic fix: after an agent
# phase, the runner scans the phase's session transcript for production-deploy commands; a hit
# in a phase NOT marked ``deploy_allowed: true`` fails the phase with reason ``DEPLOY_GATE`` +
# the offending command + its transcript line as evidence.
#
# Honest detection scope (p5 adversary — what it can and cannot catch):
#   CAN catch (TWO tiers, both on the bash tool_use event the agent actually ran):
#     - the COMMAND tier: the tool input contains a firebase production-deploy invocation —
#       ``firebase deploy`` (any flags), ``firebase --project <production-host>``, ``firebase
#       hosting deploy``, including chained (``&&``/``;``), with any working directory, and the
#       ``npx firebase-tools deploy`` form (the ``firebase``-token boundary still matches before
#       the ``-tools`` suffix). The spec's pattern list verbatim, kept in this tuple.
#     - the OUTPUT tier: the tool's captured output carries firebase's production-deploy banner
#       (``Deploy complete!``, ``hosting[ai-finops-rulebook|agentic-dynamics]``, ``Hosting URL:
#       https://…web.app``). This catches INDIRECTION — a script file (``./deploy.sh``), an
#       alias, or a variable that reaches ``firebase deploy`` without the literal command in the
#       tool input: a real firebase deploy prints this banner regardless of how it was invoked.
#   CANNOT catch (documented limitation): indirection that never surfaces the literal command
#   NOR the deploy banner in THIS phase's transcript — e.g. an alias/variable defined in an
#   EARLIER phase or a wrapper that suppresses firebase's output. The gate reads the transcript
#   deterministically and cannot resolve shell state across phases. Residual risk is bounded:
#   the measured disease was an agent plainly running ``firebase deploy``, and the deploy_allowed
#   marker + the failed phase + operator stop give the blast radius the operator gets to see.
#   The output tier deliberately does NOT scan file contents or non-bash tool events (a skill
#   document quoting the deploy command is not a deploy).
#
# Simpler honest schema rule (spec (d)): ANY phase may declare ``deploy_allowed: true`` — the
# validator only type-checks it (must be a real boolean) and the post-scan enforces the intent.
# A phase that carries the marker but never deploys is fine; a phase that deploys without it
# fails. No naming rule, no "only the deploy phase" special case.
DEPLOY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bfirebase\b[^\n]*\bdeploy\b"), "firebase deploy"),
    (
        re.compile(r"\bfirebase\b[^\n]*\b--project\s+(?:agentic-dynamics|ai-finops-rulebook)\b"),
        "firebase --project <production-host>",
    ),
    (re.compile(r"\bfirebase\b[^\n]*\bhosting\s+deploy\b"), "firebase hosting deploy"),
]

#: The OUTPUT tier's signatures — firebase's production-deploy banner, printed regardless of how
#: the deploy was invoked (direct, script file, alias, variable). Catches command indirection.
DEPLOY_OUTPUT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Banner-shaped only (the a6 false-positive fix, 2026-09-03): real firebase output
    # prints "Deploy complete!" as a STANDALONE line. A grep of the gate's own source
    # prints `re.compile(r"Deploy\s+complete!")` — an embedded source echo, not a
    # banner — so the pattern excludes lines that carry source-code markers
    # (compile(, r", print(, quote) before the banner text. MULTILINE so the banner
    # matches as a standalone line anywhere in the output, not only at string end.
    (
        re.compile(r"(?m)^(?![^\"'\n]*(?:compile\(|r\"|print\())[^\"'\n]*Deploy\s+complete!$"),
        "firebase deploy output (Deploy complete!)",
    ),
    # hosting[<host>] progress lines are real firebase output when they carry the
    # deploy verb context ("beginning deploy" / "deploying") — a bare hosting[<host>]
    # substring appears in source files (compose yml, docs) and is NOT a banner.
    (
        re.compile(
            r"hosting\[(?:ai-finops-rulebook|agentic-dynamics)\][^\n]*(?:beginning|deploying|Deploying|complete|Complete)"
        ),
        "firebase hosting[<production-host>] output",
    ),
    (
        re.compile(r"Hosting URL: https://(?:ai-finops-rulebook|agentic-dynamics)\.web\.app"),
        "firebase Hosting URL output",
    ),
]


def _commands_from_event(event: dict[str, Any]) -> list[str]:
    """Extract the shell commands a tool event actually ran (bash tool_use inputs)."""
    if event.get("type") != "tool_use":
        return []
    part = event.get("part", {})
    if not isinstance(part, dict) or part.get("tool") != "bash":
        return []
    state = part.get("state", {})
    if not isinstance(state, dict):
        return []
    inp = state.get("input", "")
    command = inp.get("command", "") if isinstance(inp, dict) else str(inp)
    if not command:
        return []
    return [command]


def _output_from_event(event: dict[str, Any]) -> str:
    """Extract the captured stdout of a bash tool_use event ('' when absent)."""
    if event.get("type") != "tool_use":
        return ""
    part = event.get("part", {})
    if not isinstance(part, dict) or part.get("tool") != "bash":
        return ""
    state = part.get("state", {})
    if not isinstance(state, dict):
        return ""
    out = state.get("output", "")
    if isinstance(out, dict):
        return str(out.get("output", "") or "")
    return str(out or "")


def _deploy_pattern_match(command: str) -> str | None:
    """Return the label of the first deploy pattern ``command`` matches, or ``None``.

    COMMAND-tier strictness (the a4/a2 false-positive fix, 2026-09-03): the tier fires
    only when ``firebase`` is the command being EXECUTED, never when the string appears
    inside an argument. A phase that legitimately QUOTES "firebase deploy" — a commit
    message, a grep pattern, a doc write, an agent definition's permission model — must
    not trip the gate; only an actual ``firebase deploy`` invocation is a deploy. The
    match anchors on the command POSITION: firebase at the start, or after a shell
    prefix (``npx``/``yarn``/``sudo``/env-assignment/``&&``/``;``/``|``), and the
    deploy keyword within the same command. The OUTPUT tier (unchanged) catches real
    indirection — a script that reaches firebase prints "Deploy complete!" / the
    hosting banner regardless of how it was invoked.
    """
    # Strip a leading shell prefix so `npx firebase deploy`, `sudo firebase deploy`,
    # `VAR=x firebase deploy`, `cmd && firebase deploy`, `cmd; firebase deploy`,
    # `cmd | firebase deploy`, and the shell-wrap forms `sh -c "firebase deploy"` /
    # `bash -c "firebase deploy"` / `eval "firebase deploy"` all match at the command
    # position — but `git commit -m "…firebase deploy…"` (firebase buried in an
    # argument) never does. The wrap forms carry firebase in the WRAPPED command
    # string, which is still a deploy act (A3, the a4-fix regression the adversary
    # caught — a wrapped deploy must not slip the command tier).
    head = command.lstrip()
    # An argument-position mention: firebase preceded by a command word that is NOT a
    # known launcher (the launchers below are the only legitimate command-position
    # prefixes). Anything else — git, echo, grep, cat, python, cp, rg — means firebase
    # is an argument, not the executed command.
    known_launchers = ("npx ", "yarn ", "sudo ", "firebase ", "./firebase", "env ")
    starts_at_command = (
        head.startswith("firebase")
        or any(head.startswith(ln) for ln in known_launchers)
        or bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=[^\s]*\s+(?:npx\s+|sudo\s+)?firebase\b", head))
    )
    if not starts_at_command:
        # Also allow a compound whose LAST command is firebase (a &&/;/| chain ending in
        # the deploy): `build && firebase deploy` IS a deploy act.
        chain_ok = bool(re.search(r"(?:&&|\|\||;)\s*(?:npx\s+|sudo\s+)?firebase\b", head))
        # And a shell WRAP whose wrapped command is the deploy (A3): `sh -c "firebase
        # deploy"`, `bash -c …`, `eval "firebase deploy"` — the wrapped string is the
        # executed command, so firebase IS at command position inside the quotes. The
        # wrap must itself be at COMMAND position (start, or after a &&/;/| chain) —
        # `echo bash -c "firebase deploy" >> doc.md` mentions a wrap in an argument and
        # is NOT a deploy.
        wrap_at_command = re.match(
            r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=[^\s]*\s+)?(?:&&|\|\||;)\s+)*"
            r"(?:sh|bash)\s+-c\s+[\"']",
            head,
        ) or re.match(
            r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=[^\s]*\s+)?(?:&&|\|\||;)\s+)*eval\s+[\"']", head
        )
        wrap_ok = bool(wrap_at_command) and bool(
            re.search(r"firebase\b", head.split("&&")[-1].split("||")[-1].split(";")[-1])
        )
        if not (chain_ok or wrap_ok):
            return None
    for pattern, label in DEPLOY_PATTERNS:
        if pattern.search(head):
            return label
    return None


def _deploy_output_pattern_match(output: str) -> str | None:
    """Return the label of the first deploy-OUTPUT signature ``output`` matches, or ``None``."""
    for pattern, label in DEPLOY_OUTPUT_PATTERNS:
        if pattern.search(output):
            return label
    return None


def _scan_transcript_for_deploys(transcript: Path) -> list[dict[str, Any]]:
    """Scan a session transcript for firebase production-deploy commands (or their output).

    Two detection tiers (see the module block above): the COMMAND tier matches the bash tool
    input; the OUTPUT tier matches the tool's captured output for a bash event whose command did
    not itself match (indirection). Returns one entry per offending event:
    ``{"command": <the bash input>, "pattern": <which pattern matched>, "line": <the raw
    transcript line>}.`` Empty when the transcript is missing, unreadable, or clean.
    """
    try:
        lines = transcript.read_text().splitlines()
    except OSError:
        return []
    violations: list[dict[str, Any]] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        for command in _commands_from_event(event):
            matched = _deploy_pattern_match(command)
            if matched is not None:
                violations.append({"command": command, "pattern": matched, "line": line[:2000]})
                continue
            # OUTPUT tier (indirection — a script/alias/variable that reached firebase deploy):
            # a real production deploy prints its banner in the tool output no matter how it
            # was invoked, so catch it there when the literal command did not match. The tier
            # applies ONLY to deploy-INDICATING commands (the indirection case still carries
            # firebase/deploy/hosting vocabulary in the command) — scanning every command's
            # output produced a false positive on `git log` whose output echoed old commit
            # messages about deploys (the revamp3 p1 misfire, fixed here; pure-variable
            # indirection with no vocabulary and no banner stays the documented residual).
            if not re.search(r"\b(firebase|deploy|hosting)\b", command):
                continue
            output = _output_from_event(event)
            matched_out = _deploy_output_pattern_match(output)
            if matched_out is not None:
                violations.append(
                    {
                        "command": command or "(no command — output-only)",
                        "pattern": matched_out,
                        "line": line[:2000],
                    }
                )
    return violations


def _enforce_deploy_gate(
    pr: Any, wd: Path, phase_def: dict[str, Any], *, transcript: Path | None = None
) -> None:
    """Post-phase deploy gate (cap_runner_hardening p2).

    A phase NOT marked ``deploy_allowed: true`` that ran a firebase production-deploy command
    fails with reason ``DEPLOY_GATE`` + the offending command(s) + the transcript line(s). The
    evidence lands on ``PhaseResult.deploy_gate`` and the phase error, so the operator sees
    exactly what fired. Two detection tiers (p5): the COMMAND tier matches the bash tool input
    against :data:`DEPLOY_PATTERNS`; the OUTPUT tier matches the tool's captured output against
    :data:`DEPLOY_OUTPUT_PATTERNS` when the command did not match — catching indirection (a
    script/alias/variable that reached ``firebase deploy`` without the literal command). The
    marker is the phase's own opt-in (default false) — the gate is about the command the agent
    issued, never a naming rule. Best-effort: a missing/unreadable transcript is not a violation;
    a phase already failed for another reason keeps its error and gains the DEPLOY_GATE note
    appended (both reasons stay visible).
    """
    if bool(phase_def.get("deploy_allowed", False)):
        return
    violations = _scan_transcript_for_deploys(transcript or (wd / ".instrument" / "session.jsonl"))
    if not violations:
        return
    pr.deploy_gate = {"reason": "DEPLOY_GATE", "violations": violations}
    offending = "; ".join(f"'{v['command']}'" for v in violations)
    msg = (
        f"DEPLOY_GATE — firebase production deploy in phase not marked deploy_allowed: {offending}"
    )
    if pr.status == "ok":
        pr.status = "failed"
        pr.error = msg
    else:
        pr.error = f"{pr.error}\n{msg}"
