"""ANSI pane classification and blocking-prompt extraction.

Adapts the verified SGR-faint rules from wideboi-babysitting so ghost
autocomplete text (ESC[2m) is never confused with a real blocking Ask or
permission prompt.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .models import AttentionState, BlockingPrompt

SGR = re.compile(r"\x1b\[([0-9;]*)m")
CSI_OTHER = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

COMPOSER = re.compile(r"^\s*❯\s?(.*)$")
ASK_RADIO = re.compile(r"^\s*(?:│\s*)?❯?\s*[◉○]\s+")
ASK_SUBMIT = re.compile(r"^\s*(?:│\s*)?Submit\s*│?\s*$")
ASK_FOOTER = re.compile(r"↑/↓ to navigate|enter to select|Esc to cancel", re.IGNORECASE)
NUMBERED_OPTION = re.compile(r"^\s*(?:│\s*)?[❯>]?\s*(\d+)\.\s+(.+?)\s*$")
PERM_HEADER = re.compile(
    r"(Do you want to proceed\?|Allow .* to |Approve .*|Allow this tool|Run this command\?)",
    re.IGNORECASE,
)

BUSY_MARKERS = re.compile(
    r"Waiting for background job|\bCrunching…|\bPerusing…|Sautéed|Baked|"
    r"Churned|Cogitated|Lollygagging|Enchanting|Propagating|Smooshing|"
    r"Noodling|Bunning|Nebulizing|Ruminating|esc to interrupt"
)
# Covers Claude Code spinners and oh-my-pi status-bar spinners (`⠋ 1m`, `⠏ 42s`, etc.)
SPINNER = re.compile(r"^\s*[⠀-⣿]\s+\d+[ms]")
TURN_DONE = re.compile(r"·?\s*done\s+\d{1,2}:\d{2}\s*(?:AM|PM)?", re.IGNORECASE)
LIVE_TAIL = 8

NON_AGENT_TITLES = re.compile(
    r"(?:^(?:btop|htop|top|watch|ghflow(?:\s+watch|\s+runner)?|tail|less|vim|nvim)$|\bghflow-runner\b)",
    re.IGNORECASE,
)
SHELL_PROMPT_TITLE = re.compile(r"^[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+:.*$")
AGENT_TITLE_HINT = re.compile(
    r"(?:^[π✳◐◑◒◓⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]|\b(?:claude|codex|opencode|omp)\b)",
    re.IGNORECASE,
)
AGENT_SCREEN_HINT = re.compile(
    r"(?:DeepSeek|auto mode on|Cooked for|Claude Code|OpenAI Codex|opencode|"
    r"ctrl\+o to expand|shift\+tab to cycle|⎋|⤵\s+\d+\s+⤴\s+\d+)",
    re.IGNORECASE,
)


def strip_sgr(text: str) -> str:
    text = OSC.sub("", text)
    text = SGR.sub("", text)
    text = CSI_OTHER.sub("", text)
    return text.replace("\u00a0", " ")


def unbox(line: str) -> str:
    return strip_sgr(line).strip().strip("│╭╮╰╯┌┐└┘─").strip()


_SPINNER_PREFIX = re.compile(r"^[\u2800-\u28ff]\s*")
_COUNTER = re.compile(
    r"[↓↑]\s*[\d.,]+\s*k?\s*(?:tokens?|cr)?|\b[\d.,]+\s*(?:tokens?|cr)\b",
    re.IGNORECASE,
)
_ELAPSED = re.compile(r"\b\d+[hms](?:\s*\d+[ms])*\b")
_PERCENT = re.compile(r"\b\d{1,3}\s?%")


def normalize_prompt_text(text: str) -> str:
    """Reduce prompt text to stable content for fingerprinting.

    Strips ANSI, spinner glyphs, elapsed timers, token counters, and
    percentages so a screen redraw does not invalidate a live fingerprint.
    """
    text = strip_sgr(text)
    text = _SPINNER_PREFIX.sub("", text)
    text = _COUNTER.sub("", text)
    text = _ELAPSED.sub("", text)
    text = _PERCENT.sub("", text)
    text = re.sub(r"\(\s*[·,\s]*\)", " ", text)
    text = re.sub(r"\s*·\s*", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" │╭╮╰╯┌┐└┘─·()").strip()


def faint_spans(line: str) -> list[str]:
    spans: list[str] = []
    buf: list[str] = []
    faint = False
    i = 0
    while i < len(line):
        m = SGR.match(line, i)
        if m:
            params = m.group(1)
            codes = [c for c in params.split(";") if c != ""] or ["0"]
            for code in codes:
                if code in ("0", "22", "21"):
                    if faint and buf:
                        spans.append("".join(buf))
                        buf = []
                    faint = False
                elif code == "2":
                    faint = True
            i = m.end()
            continue
        if faint:
            buf.append(line[i])
        i += 1
    if faint and buf:
        spans.append("".join(buf))
    return spans


def prompt_fingerprint(question: str, options: list[str]) -> str:
    import json

    payload = json.dumps(
        {
            "q": normalize_prompt_text(question),
            "opts": [normalize_prompt_text(o) for o in options],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def is_agent_pane(
    *,
    title: str,
    wideboi_status: str,
    lines: list[str],
    matched_process: str = "",
) -> bool:
    """Return True if a wideboi pane looks like a coding agent (not btop/shell/watcher)."""
    clean_title = title.strip()
    if matched_process in ("claude", "codex", "omp", "opencode"):
        return True
    if NON_AGENT_TITLES.match(clean_title):
        return False
    if matched_process in ("btop", "htop", "top", "ghflow"):
        return False
    if AGENT_TITLE_HINT.search(clean_title):
        return True
    stripped_tail = "\n".join(strip_sgr(l) for l in lines[-20:])
    if AGENT_SCREEN_HINT.search(stripped_tail):
        return True
    # Bare shell title with no agent screen markers -> exclude
    if SHELL_PROMPT_TITLE.match(clean_title):
        return False
    return False


@dataclass
class PaneClassification:
    attention_state: AttentionState
    blocking_prompt: BlockingPrompt | None = None
    reason: str = ""
    suggestion_text: str = ""
    extra: dict[str, str] = field(default_factory=dict)


def classify_pane(
    *,
    wideboi_status: str,
    lines: list[str],
    process_status: str = "",
) -> PaneClassification:
    """Classify a live agent pane's ANSI lines into an AttentionState."""
    ask_opts = [unbox(l) for l in lines if ASK_RADIO.match(unbox(l))]
    has_ask = bool(ask_opts) and (
        any(ASK_SUBMIT.match(unbox(l)) for l in lines)
        or any(ASK_FOOTER.search(unbox(l)) for l in lines)
    )

    if has_ask:
        first_opt = next(i for i, l in enumerate(lines) if ASK_RADIO.match(unbox(l)))
        q_lines: list[str] = []
        for line in reversed(lines[:first_opt]):
            cleaned = unbox(line)
            if not cleaned or cleaned == "Ask":
                if q_lines:
                    break
                continue
            q_lines.append(cleaned)
        question = " ".join(reversed(q_lines)).strip()
        return PaneClassification(
            attention_state=AttentionState.NEEDS_YOU,
            blocking_prompt=BlockingPrompt(
                kind="question",
                question=question,
                options=ask_opts,
                fingerprint=prompt_fingerprint(question, ask_opts),
            ),
            reason="ask_panel",
        )

    # Permission prompt (numbered options + Esc to cancel / Do you want to proceed?)
    tail_clean = [strip_sgr(l) for l in lines[-16:]]
    perm_idx = None
    for idx, line in enumerate(tail_clean):
        if PERM_HEADER.search(line):
            perm_idx = idx
    if perm_idx is not None:
        opts = []
        for line in tail_clean[perm_idx + 1 :]:
            m = NUMBERED_OPTION.match(line)
            if m:
                opts.append(f"{m.group(1)}. {m.group(2)}")
        if opts or any("Esc to cancel" in l for l in tail_clean[perm_idx:]):
            question = tail_clean[perm_idx].strip()
            return PaneClassification(
                attention_state=AttentionState.NEEDS_YOU,
                blocking_prompt=BlockingPrompt(
                    kind="permission",
                    question=question,
                    options=opts,
                    fingerprint=prompt_fingerprint(question, opts),
                ),
                reason="permission_prompt",
            )

    composer_raw = None
    for line in lines:
        if COMPOSER.match(strip_sgr(line)):
            composer_raw = line
    composer_text = ""
    if composer_raw is not None:
        m = COMPOSER.match(strip_sgr(composer_raw))
        if m:
            composer_text = m.group(1).strip()
    composer_faint = faint_spans(composer_raw) if composer_raw else []
    is_ghost = bool(composer_text) and bool(composer_faint) and any(
        composer_text in span or span.strip() in composer_text
        for span in (s.strip() for s in composer_faint)
    )

    tail = lines[-LIVE_TAIL:]
    tail_stripped = [strip_sgr(l) for l in tail]
    tail_text = "\n".join(tail_stripped)
    finished = any(TURN_DONE.search(l) for l in tail_stripped)

    if not finished and (
        any(SPINNER.match(l) for l in tail_stripped)
        or (
            BUSY_MARKERS.search(tail_text)
            and "Waiting for background job" in tail_text
        )
        or wideboi_status == "working"
        or process_status == "busy"
    ):
        return PaneClassification(
            attention_state=AttentionState.WORKING,
            reason="spinner_or_working",
        )

    if composer_text and is_ghost:
        return PaneClassification(
            attention_state=AttentionState.YOUR_TURN,
            reason="ghost_suggestion",
            suggestion_text=composer_text,
        )

    if composer_text:
        return PaneClassification(
            attention_state=AttentionState.NEEDS_YOU,
            blocking_prompt=BlockingPrompt(
                kind="unknown",
                question="Unclassified input waiting in composer",
                options=[],
                fingerprint=prompt_fingerprint(composer_text, []),
            ),
            reason="unfaint_composer_text",
        )

    return PaneClassification(
        attention_state=AttentionState.YOUR_TURN,
        reason="done_or_prompt_waiting",
    )
