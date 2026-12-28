"""Optional contradiction audit for the course-wide final review note.

Runs after the note has been generated (and proofread).  It asks the model for
*high-confidence, serious* contradictions or hard errors only, and appends a
``### 待核对`` section quoting the original text — the note body itself is
never rewritten.  Output is validated (quotes must appear verbatim in the
note, JSON must parse, issue count is capped); any failure or suspicious
answer leaves the note untouched.

Controlled by ``config.CONTENT_AUDIT_ENABLED`` (default on),
``CONTENT_AUDIT_TIMEOUT`` and ``CONTENT_AUDIT_MAX_ISSUES``.  The LLM call goes
through ``Summarizer.audit_note()`` so lightweight test doubles that only
implement ``complete()`` are skipped automatically.
"""

from __future__ import annotations

import json
import re

from src.runtime import config

AUDIT_PROMPT_VERSION = "content-audit-v1"

AUDIT_SYSTEM_PROMPT = r"""你是一名极其谨慎的大学课程助教，负责审核一份已经整理好的《课程期末复习笔记》，只找出**严重的自相矛盾或硬性错误**，供学生在考前向老师/助教核实。

只报告满足以下任一条件、且你有很高把握的问题：
1. **前后直接矛盾**：同一概念、定理、公式、数值、结论或适用条件在笔记不同位置出现相反或不一致的表述。
2. **明显的数学/逻辑硬伤**：推导明显不成立、等式两边量纲/次数不一致、正负号或等号/不等号方向错误、上下限颠倒导致结论错误、定义与随后使用的公式互相冲突。
3. **与确定无疑的基础事实严重冲突**：仅限你非常确定、且属于课程基础常识的事实错误。

严格排除（不要报告）：
- 表述不够严谨、详略差异、口语化、排版或标点问题；
- 符号写法不同但数学上等价；老师个人的记号约定、观点或学派差异；
- 你不确定、需要外部教材或专业知识才能判断的内容；
- 单纯“可以更详细”或“可能有更优写法”的建议。

输出要求：
- 只输出一个 JSON 对象，不要输出任何解释、Markdown 围栏或额外文字。
- 格式：{"issues": [{"location": "所在章节/标题或位置", "quote": "笔记中逐字出现的原文片段（10–80 字，不得改写）", "issue": "严重矛盾或错误是什么", "evidence": "矛盾的另一处原文或判断依据", "confidence": "high"}]}
- 每条 issue 的 `quote` 必须是从笔记中逐字复制的连续片段；`confidence` 必须是 "high"。
- 如果没有发现符合条件的问题，输出 {"issues": []}；宁缺毋滥，最多报告 {max_issues} 条。"""

AUDIT_USER_TEMPLATE = "以下是《课程期末复习笔记》全文，请按规则审核：\n\n{note}"

_JSON_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)
_WS_RE = re.compile(r"\s+")
_SECTION_MARKER = "### 待核对"


def build_audit_prompt(note_text: str, max_issues: int = 5) -> tuple[str, str]:
    """Return ``(system_prompt, user_prompt)`` for the note audit call."""
    system_prompt = AUDIT_SYSTEM_PROMPT.replace(
        "{max_issues}", str(max(1, int(max_issues))),
    )
    user_prompt = AUDIT_USER_TEMPLATE.format(note=note_text)
    return system_prompt, user_prompt


def _norm_for_match(text: str) -> str:
    """Collapse all whitespace so quotes match across line wrapping."""
    return _WS_RE.sub("", text or "")


def _clean_line(value, max_len: int = 260) -> str:
    text = _WS_RE.sub(" ", str(value or "")).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def _extract_json(raw: str):
    """Best-effort parse of a JSON object/array from model output."""
    text = (raw or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
    candidates = [text]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            candidates.append(text[start:end + 1])
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except Exception:
            pass
        for idx, ch in enumerate(candidate):
            if ch in "{[":
                try:
                    value, _ = decoder.raw_decode(candidate, idx)
                    return value
                except Exception:
                    continue
    return None


def _pick(mapping: dict, *keys):
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return ""


def parse_audit_issues(raw_output: str, note_text: str,
                       max_issues: int = 5) -> list[dict]:
    """Parse + validate audit output against ``note_text``.

    Issues with missing fields, non-high confidence, or a ``quote`` that does
    not occur verbatim (whitespace-insensitive) in the note are dropped.
    """
    payload = _extract_json(raw_output)
    if payload is None:
        return []
    if isinstance(payload, dict):
        items = payload.get("issues") or payload.get("问题") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    if not isinstance(items, list):
        return []

    normalized_note = _norm_for_match(note_text)
    issues: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        quote_raw = _WS_RE.sub(
            " ", str(_pick(item, "quote", "原文", "quote_text") or ""),
        ).strip()
        issue = _clean_line(_pick(item, "issue", "问题", "疑点"))
        evidence = _clean_line(_pick(item, "evidence", "依据", "reason"))
        location = _clean_line(_pick(item, "location", "位置"), 100)
        confidence = str(_pick(item, "confidence", "置信度")).strip().lower()
        if confidence and confidence not in ("high", "高", "确定", "very high"):
            continue
        if not quote_raw or not issue:
            continue
        norm_quote = _norm_for_match(quote_raw)
        if len(norm_quote) < 4 or norm_quote not in normalized_note:
            continue
        quote = (quote_raw if len(quote_raw) <= 160
                 else quote_raw[:160].rstrip() + "…")
        key = (norm_quote, issue)
        if key in seen:
            continue
        seen.add(key)
        issues.append({
            "location": location,
            "quote": quote,
            "issue": issue,
            "evidence": evidence,
            "confidence": "high",
        })
        if len(issues) >= max(1, int(max_issues)):
            break
    return issues


def render_audit_section(issues: list[dict]) -> str:
    """Render validated issues as a clearly separated '待核对' section."""
    if not issues:
        return ""
    lines = [
        _SECTION_MARKER + "（自动校对发现的疑似矛盾/明显错误）",
        "",
        "> 以下疑点由自动校对标注，原文未作改动，也不代表老师一定讲错；"
        "请以课件、教材或向老师/助教确认的结果为准。",
        "",
    ]
    for item in issues:
        location = item.get("location") or "笔记正文"
        lines.append(f"- **位置**：{location}")
        lines.append(f"    - 原文：“{item.get('quote', '')}”")
        lines.append(f"    - 疑点：{item.get('issue', '')}")
        if item.get("evidence"):
            lines.append(f"    - 依据：{item['evidence']}")
    return "\n".join(lines) + "\n"


def audit_note_content(text: str, *, summarizer=None,
                       enabled: bool | None = None,
                       timeout: int | None = None,
                       max_issues: int | None = None) -> str:
    """Append a '待核对' section when high-confidence issues are found.

    Never raises and never edits the original note body; on any failure or
    when disabled / unavailable, returns ``text`` unchanged.
    """
    if not text or not text.strip():
        return text
    if enabled is None:
        enabled = bool(config.CONTENT_AUDIT_ENABLED)
    if not enabled or summarizer is None:
        return text
    audit_fn = getattr(summarizer, "audit_note", None)
    if not callable(audit_fn):
        return text
    limit = max(1, int(
        max_issues if max_issues is not None
        else config.CONTENT_AUDIT_MAX_ISSUES
    ))
    try:
        raw = audit_fn(
            text, timeout=timeout or config.CONTENT_AUDIT_TIMEOUT,
        )
    except Exception as e:  # audit is best-effort only
        print(f"[ContentAudit] Audit failed: {type(e).__name__}: {e}")
        return text
    if isinstance(raw, tuple):
        raw = raw[0] if raw else None
    if not isinstance(raw, str):
        return text
    issues = parse_audit_issues(raw, text, max_issues=limit)
    if not issues:
        print("[ContentAudit] No high-confidence issues found")
        return text
    section = render_audit_section(issues)
    if not section:
        return text
    print(f"[ContentAudit] Flagged {len(issues)} issue(s)")
    return text.rstrip() + "\n\n" + section
