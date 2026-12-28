"""Post-generation proofreading layer for summaries, review outlines and notes.

Two independent layers, both safe to disable / fail open:

1. **Deterministic LaTeX delimiter normalisation** (``normalize_math_delimiters``)
   Runs unconditionally and never calls an LLM.  It canonicalises math
   delimiters to ``$...$`` (inline) / ``$$...$$`` (display), repairs common
   mangled forms emitted by LLMs (mixed ``\\(`` + ``\\[``, unclosed inline
   math, stray closing delimiters), escapes unmatched ``$`` so Markdown renders
   it literally, and leaves code blocks / inline code / ``\\\\[4pt]`` spacing
   untouched.  It is idempotent and is also applied at render time (email /
   PDF / frontend) so already-stored content benefits without regeneration.

2. **LLM proofreading pass** (``ContentProofreader``)
   When the injected summarizer exposes ``proofread()`` (the real
   ``Summarizer`` does; lightweight test doubles do not), the generated text is
   sent back to the configured model with a strict proofreading prompt: fix
   obvious typos and formula slips (missing exponent, wrong sign/index,
   unmatched brackets, broken LaTeX) without rewriting content, changing
   facts or changing length/structure.  Every correction is validated before
   being accepted; any error, refusal, truncation or suspicious output falls
   back to the deterministic-normalised original so generation never gets
   worse or fails because of this layer.

Controlled by ``config.CONTENT_PROOFREAD_ENABLED`` /
``CONTENT_PROOFREAD_TIMEOUT`` / ``CONTENT_PROOFREAD_CHUNK_CHARS``.
"""

from __future__ import annotations

import difflib
import re

from src.runtime import config

PROOFREAD_PROMPT_VERSION = "content-proofread-v1"

KIND_LABELS = {
    "summary": "单次课课堂笔记摘要",
    "review": "单讲复习提纲",
    "note": "课程期末复习笔记",
}

PROOFREAD_SYSTEM_PROMPT = r"""你是一名严谨的学术文稿校对员，负责在完整保留原文结构、内容与语气的前提下，修正大学课程笔记中的笔误与公式/LaTeX 错误。

请逐段校对用户给出的 Markdown 文稿，并严格遵守以下规则：

1. **公式正确性（重点）**：
   - 逐个检查数学公式的指数、下标、系数、正负号、括号配对、等号/不等号方向、积分/求和上下限与变量、分数与根号范围等，结合上下文推导、量纲/次数一致性和数学常识，修正明显的笔误（例如漏写平方、上下标写错、符号颠倒、分子分母写反、遗漏负号、上下限写反等）。
   - 同一概念/公式在文中多次出现时保持前后一致，并对照上下文中的定义与结论判断正确形式。
   - 只有能明确判断是笔误时才修改；无法确定时保持原样。严禁编造原文没有出现的内容、结论、条件或推导。
2. **文字笔误**：修正明显的错别字、同音字、重复字、术语/人名/书名错误。
3. **LaTeX 与渲染规范**：
   - 行内公式统一改用 `$...$`，行间（独立）公式统一用 `$$...$$`，并保证前后各空一行。
   - 修复错配或残缺的定界符：如 `\(` 与 `\[` 混用、缺少闭合的 `\)` / `\]`、多余的定界符等，确保每个 `$` / `$$` 都成对出现且内容正确。
   - 修复无法被 KaTeX/MathJax 解析的写法：花括号不配对、`\left`/`\right` 不配对、`\begin`/`\end` 环境不配对、多余的反斜杠、拼错的 LaTeX 命令等。
   - 公式内不要出现中文（确需汉字时用 `\text{...}` 包裹）。
4. **保持原样**：保留全部标题层级、列表、表格、段落、链接、代码块与整体篇幅；不要增删章节，不要改写没有错误的内容，不要总结或缩写，不要添加任何开场白、结束语、解释或代码块围栏。

只输出校对修正后的完整 Markdown 正文。"""

PROOFREAD_USER_TEMPLATE = (
    "文稿类型：{kind_label}\n"
    "请校对以下文稿，修正笔误与公式/LaTeX 错误，并输出修正后的完整 Markdown 正文"
    "（不要输出任何解释或前后缀）：\n\n{text}"
)


# ── Deterministic LaTeX delimiter normalisation ───────────────────────────

_FENCE_LINE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
# Inline code span (single line; honours multi-backtick spans).
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_MATH_HINT_RE = re.compile(r"[A-Za-z\\^_=+\-*/<>{}|~]")


def _looks_like_inline_math(raw_body: str) -> bool:
    """Heuristic guard so a currency ``$5`` isn't paired with later math.

    Text containing CJK without any LaTeX/operator hint is prose, not math.
    """
    if not raw_body.strip():
        return False
    if _CJK_RE.search(raw_body) and not _MATH_HINT_RE.search(raw_body):
        return False
    return True


def _split_protected_code(text: str):
    """Yield ``(is_code, segment)`` pairs preserving every character.

    Fenced code blocks (``` / ~~~) are kept whole; inline code spans inside a
    normal region are split out by :func:`_split_inline_code`.
    """
    lines = text.splitlines(keepends=True)
    buf: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _FENCE_LINE_RE.match(line)
        if m:
            if buf:
                yield False, "".join(buf)
                buf = []
            marker = m.group(1)
            fence_lines = [line]
            i += 1
            while i < len(lines):
                fence_lines.append(lines[i])
                if lines[i].lstrip(" \t").startswith(marker):
                    i += 1
                    break
                i += 1
            yield True, "".join(fence_lines)
        else:
            buf.append(line)
            i += 1
    if buf:
        yield False, "".join(buf)


def _split_inline_code(segment: str):
    """Yield ``(is_code, piece)`` for inline backtick code spans."""
    pos = 0
    for m in _INLINE_CODE_RE.finditer(segment):
        if m.start() > pos:
            yield False, segment[pos:m.start()]
        yield True, m.group(0)
        pos = m.end()
    if pos < len(segment):
        yield False, segment[pos:]


def _normalize_math_region(segment: str) -> str:
    """Normalise math delimiters inside a region with no code spans."""
    out: list[str] = []
    after_display = [False]
    n = len(segment)

    def emit_text(piece: str) -> None:
        if not piece:
            return
        if after_display[0] and not piece.startswith("\n"):
            out.append("\n\n")
        after_display[0] = False
        out.append(piece)

    def emit_inline(body: str) -> None:
        if after_display[0]:
            out.append("\n\n")
            after_display[0] = False
        if out and out[-1].endswith("$"):
            out.append(" ")
        out.append("$" + body + "$")

    def emit_display(body: str) -> None:
        if out and not out[-1].endswith("\n"):
            out.append("\n\n")
        out.append("$$" + body + "$$")
        after_display[0] = True

    i = 0
    while i < n:
        c = segment[i]

        if c == "\\" and i + 1 < n:
            nxt = segment[i + 1]
            preceded_by_slash = i > 0 and segment[i - 1] == "\\"
            if not preceded_by_slash and nxt in "([":
                kind = "display" if nxt == "[" else "inline"
                closing = "\\]" if nxt == "[" else "\\)"
                j = i + 2
                found = -1
                conflict = -1
                while j < n - 1:
                    if segment[j] == "\\" and (j == 0 or segment[j - 1] != "\\"):
                        pair = segment[j:j + 2]
                        if pair == closing:
                            found = j
                            break
                        if pair in ("\\(", "\\["):
                            # A new opener before this one closed: abandon
                            # the dangling opener (e.g. "\(a\[...\]").
                            conflict = j
                            break
                    if kind == "inline" and segment[j] == "\n":
                        conflict = j
                        break
                    j += 1
                if found != -1:
                    body = segment[i + 2:found].strip()
                    if body:
                        if kind == "inline":
                            emit_inline(body)
                        else:
                            emit_display(body)
                    i = found + 2
                    continue
                if conflict != -1:
                    # Drop the unmatched opener, keep the intervening text.
                    emit_text(segment[i + 2:conflict])
                    i = conflict
                    continue
                # No closing delimiter anywhere: drop the opener, keep text.
                emit_text(segment[i + 2:])
                i = n
                continue
            if not preceded_by_slash and nxt in ")]":
                # Stray closing delimiter outside math: drop it.
                i += 2
                continue
            emit_text(segment[i:i + 2])
            i += 2
            continue

        if c == "$":
            preceded_by_slash = i > 0 and segment[i - 1] == "\\"
            if preceded_by_slash:
                emit_text(c)
                i += 1
                continue
            if segment.startswith("$$", i):
                j = segment.find("$$", i + 2)
                while j != -1 and j > 0 and segment[j - 1] == "\\":
                    j = segment.find("$$", j + 1)
                if j == -1:
                    # Unmatched "$$": drop the marker and keep scanning.
                    i += 2
                    continue
                body = segment[i + 2:j].strip()
                if body:
                    emit_display(body)
                i = j + 2
                continue
            # Single $: pairing must close on the same line, before any
            # other math opener (prevents "$5 ... \(x\)" swallowing text).
            j = i + 1
            found = -1
            while j < n:
                cj = segment[j]
                if cj == "\n":
                    break
                if cj == "$" and segment[j - 1] != "\\":
                    if segment.startswith("$$", j):
                        break
                    found = j
                    break
                if (cj == "\\" and j + 1 < n and segment[j + 1] in "(["
                        and segment[j - 1] != "\\"):
                    break
                j += 1
            if found != -1:
                raw_body = segment[i + 1:found]
                body = raw_body.strip()
                if body and _looks_like_inline_math(raw_body):
                    emit_inline(body)
                elif not body:
                    pass
                else:
                    # Not math (e.g. currency $5): escape and keep scanning.
                    emit_text("\\$")
                    i += 1
                    continue
                i = found + 1
            else:
                # Unmatched "$": escape it so Markdown shows a literal $.
                emit_text("\\$")
                i += 1
            continue

        emit_text(c)
        i += 1

    return "".join(out)


def normalize_math_delimiters(text: str) -> str:
    """Canonicalise LaTeX delimiters in Markdown while preserving code.

    ``\\(...\\)`` → ``$...$``, ``\\[...\\]`` → ``$$...$$``; malformed or
    unmatched delimiters are repaired or removed so the text never shows raw
    ``\\(`` / ``\\[`` punctuation.  Idempotent and code-block safe.
    """
    if not text:
        return text
    out: list[str] = []
    for is_code, segment in _split_protected_code(text):
        if is_code:
            out.append(segment)
            continue
        for is_inline_code, piece in _split_inline_code(segment):
            if is_inline_code:
                out.append(piece)
            else:
                out.append(_normalize_math_region(piece))
    return "".join(out)


# ── LLM proofreading pass ─────────────────────────────────────────────────

_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)
_HEADING_LINE_RE = re.compile(r"(?m)^#{1,6}[ \t]+\S")
_HEADING_SPLIT_RE = re.compile(r"(?m)(?=^#{1,6}[ \t]+\S)")
_BLANK_LINE_SPLIT_RE = re.compile(r"(\n[ \t]*\n+)")
_REFUSAL_PREFIXES = (
    "抱歉", "很抱歉", "对不起", "我无法", "无法完成", "作为一个AI",
    "As an AI", "I'm sorry", "I cannot",
    "以下是", "以下是校对", "校对后的", "校对后", "修正后的", "Here is",
    "Below is",
)


def build_proofread_prompt(kind: str, text: str) -> tuple[str, str]:
    """Return ``(system_prompt, user_prompt)`` for one proofreading chunk."""
    label = KIND_LABELS.get(kind, kind or "课程笔记")
    user_prompt = PROOFREAD_USER_TEMPLATE.format(
        kind_label=label, text=text,
    )
    return PROOFREAD_SYSTEM_PROMPT, user_prompt


def _strip_outer_fence(text: str) -> str:
    """Drop a whole-answer code fence; preserve surrounding whitespace."""
    raw = text or ""
    m = _FENCE_RE.match(raw.strip())
    if m:
        return m.group(1).strip()
    return raw


def _match_boundary_whitespace(original: str, corrected: str) -> str:
    """Keep a chunk's leading/trailing whitespace so chunks re-join exactly."""
    lead_match = re.match(r"\s*", original)
    lead = lead_match.group(0) if lead_match else ""
    corrected = corrected.lstrip()
    if lead:
        corrected = lead + corrected
    trail_match = re.search(r"\s*$", original)
    trail = trail_match.group(0) if trail_match else ""
    return corrected.rstrip() + trail


def _split_long_unit(unit: str, max_chars: int) -> list[str]:
    """Split an oversized section on blank lines, preserving separators."""
    pieces = _BLANK_LINE_SPLIT_RE.split(unit)
    # pieces alternate [text, separator, text, separator, ...]
    chunks: list[str] = []
    cur = ""
    for idx in range(0, len(pieces), 2):
        block = pieces[idx]
        sep = pieces[idx + 1] if idx + 1 < len(pieces) else ""
        if cur and len(cur) + len(block) + len(sep) > max_chars:
            chunks.append(cur)
            cur = ""
        if not cur and len(block) + len(sep) > max_chars:
            # A single huge paragraph/table: keep it as one chunk.
            chunks.append(block + sep)
            continue
        cur += block + sep
    if cur:
        chunks.append(cur)
    return chunks or [unit]


def split_proofread_chunks(text: str, max_chars: int) -> list[str]:
    """Split ``text`` into chunks of roughly ``max_chars`` preferring heading
    boundaries.  ``"".join(result) == text`` is guaranteed."""
    if not text:
        return []
    if max_chars <= 0 or len(text) <= max_chars:
        return [text]
    units: list[str] = []
    for section in _HEADING_SPLIT_RE.split(text):
        if not section:
            continue
        if len(section) <= max_chars:
            units.append(section)
        else:
            units.extend(_split_long_unit(section, max_chars))
    chunks: list[str] = []
    cur = ""
    for unit in units:
        if cur and len(cur) + len(unit) > max_chars:
            chunks.append(cur)
            cur = unit
        else:
            cur += unit
    if cur:
        chunks.append(cur)
    return chunks or [text]


def _acceptable_correction(original: str, corrected: str) -> bool:
    """Reject empty / truncated / heavily rewritten / refusal outputs."""
    if not corrected or not corrected.strip():
        return False
    orig_stripped = original.strip()
    corr_stripped = corrected.strip()
    a = len(orig_stripped)
    b = len(corr_stripped)
    if a >= 200:
        if not (0.55 * a <= b <= 1.7 * a):
            return False
        # Proofreading should be a light edit, never a rewrite.
        ratio = difflib.SequenceMatcher(
            None, orig_stripped, corr_stripped, autojunk=False,
        ).ratio()
        if ratio < 0.75:
            return False
    elif b > max(4 * a, a + 200):
        return False
    orig_headings = len(_HEADING_LINE_RE.findall(original))
    new_headings = len(_HEADING_LINE_RE.findall(corrected))
    if orig_headings >= 2 and new_headings < orig_headings - 1:
        return False
    if orig_headings == 1 and new_headings < 1:
        return False
    if (any(corr_stripped.startswith(p) for p in _REFUSAL_PREFIXES)
            and not any(orig_stripped.startswith(p)
                        for p in _REFUSAL_PREFIXES)):
        return False
    return True


class ContentProofreader:
    """Proofread generated Markdown; always fails open to the original."""

    def __init__(self, summarizer=None, *, enabled: bool | None = None,
                 timeout: int | None = None,
                 chunk_chars: int | None = None):
        self._summarizer = summarizer
        self.enabled = (
            bool(config.CONTENT_PROOFREAD_ENABLED)
            if enabled is None else bool(enabled)
        )
        self.timeout = timeout or config.CONTENT_PROOFREAD_TIMEOUT
        self.chunk_chars = max(
            200, chunk_chars or config.CONTENT_PROOFREAD_CHUNK_CHARS,
        )

    def _has_llm(self) -> bool:
        return (
            self.enabled
            and self._summarizer is not None
            and callable(getattr(self._summarizer, "proofread", None))
        )

    def _call_proofread(self, kind: str, chunk: str) -> str | None:
        try:
            result = self._summarizer.proofread(
                kind, chunk, timeout=self.timeout,
            )
        except Exception as e:  # never break generation
            print(f"[ContentFix] Proofread failed: {type(e).__name__}: {e}")
            return None
        if isinstance(result, tuple):
            result = result[0] if result else None
        if not isinstance(result, str):
            return None
        return _strip_outer_fence(result)

    def proofread(self, text: str, *, kind: str = "summary") -> str:
        """Return corrected Markdown (never raises, never returns empty)."""
        if not text or not text.strip():
            return text
        normalized = normalize_math_delimiters(text)
        if not self._has_llm():
            return normalized

        chunks = split_proofread_chunks(normalized, self.chunk_chars)
        corrected_chunks: list[str] = []
        changed = 0
        for chunk in chunks:
            correction = self._call_proofread(kind, chunk)
            if correction is not None:
                correction = _match_boundary_whitespace(chunk, correction)
                correction = normalize_math_delimiters(correction)
                if _acceptable_correction(chunk, correction):
                    if correction != chunk:
                        changed += 1
                    corrected_chunks.append(correction)
                    continue
                print(
                    f"[ContentFix] Rejected suspicious proofread output "
                    f"({len(chunk)} → {len(correction)} chars)"
                )
            corrected_chunks.append(chunk)
        result = "".join(corrected_chunks)
        if not result.strip():
            return normalized
        print(
            f"[ContentFix] Proofread {kind}: {len(chunks)} chunk(s), "
            f"{changed} changed, {len(normalized)} → {len(result)} chars"
        )
        return result


def finalize_generated_text(text: str, *, kind: str, summarizer=None,
                            enabled: bool | None = None,
                            timeout: int | None = None,
                            chunk_chars: int | None = None) -> str:
    """Apply the proofreading layer to freshly generated text.

    Deterministic delimiter normalisation always runs; the LLM proofreading
    pass only runs when enabled and the summarizer exposes ``proofread()``
    (real ``Summarizer`` instances do, lightweight test doubles need not).
    """
    if not text or not text.strip():
        return text
    if enabled is None:
        enabled = bool(config.CONTENT_PROOFREAD_ENABLED)
    has_llm = (
        enabled
        and summarizer is not None
        and callable(getattr(summarizer, "proofread", None))
    )
    if not has_llm:
        return normalize_math_delimiters(text)
    proofreader = ContentProofreader(
        summarizer, enabled=True, timeout=timeout, chunk_chars=chunk_chars,
    )
    return proofreader.proofread(text, kind=kind)
