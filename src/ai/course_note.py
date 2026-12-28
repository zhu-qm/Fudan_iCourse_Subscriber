"""Course-wide final exam review note synthesized from per-lecture review outlines.

Each lecture gets its own compact review outline (~1/5 of the lecture summary)
via ``src.ai.review.ReviewGenerator``.  This module integrates all lecture
review outlines of a course into a single final exam review document,
organized by knowledge topic (or lecture order) with LaTeX formulas and
quick-reference tables.

Regeneration policy: rebuilt from scratch whenever the set of lecture
reviews changes.  Missing reviews for older lectures are backfilled from
their summaries before the hash is computed, so a course-wide note can always
be generated for existing courses.  ``source_hash`` (over
``PROMPT_VERSION`` + every ``sub_id``/review pair) lets the generator skip the
LLM call when nothing changed.  Large courses are handled with a map-reduce
pass under ``COURSE_NOTE_CHUNK_CHARS`` / ``COURSE_NOTE_FINAL_INPUT_CHARS``,
and every stage has an explicit output length budget so the final note never
exceeds the model's maximum output length.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime

from src.runtime import config
from src.ai.content_audit import audit_note_content
from src.ai.content_fix import finalize_generated_text
from src.ai.review import ReviewGenerator
from src.ai.summarizer import Summarizer

# Bump when the prompts/synthesis rules change so stored notes regenerate.
PROMPT_VERSION = "course-review-v4"

_DATE_RE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_PERIOD_RE = re.compile(r"第\s*(\d+)")
_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)

# ── Prompts ───────────────────────────────────────────────────────────────

COURSE_REVIEW_SYSTEM_PROMPT = r"""你是一名经验丰富的大学课程助教，正在为学生整理一份可直接用于期末复习和开卷考试的《课程期末复习笔记》。

你会收到同一门课程每一讲的「复习提纲」（按讲次时间顺序排列）。你的任务是把这些分散的复习提纲整合成一份系统、完整、结构清晰的期末复习资料。请严格遵守以下要求：

1. **直接输出**：不要包含“好的”“以下是”等客套话，不要用代码块包裹整篇回答，直接输出 Markdown 正文。
2. **按知识点专题或讲次顺序排布**：
   - 优先以课程的知识点、主题模块为主线重新组织，合并各讲提纲中重复或相互补充的表述，体现跨讲次的知识联系、前后发展和因果逻辑（例如某一理论或人物观点如何在后续讲次中被修正、对比或扩展）。
   - 如果按讲次顺序更清晰，也可以按讲次顺序排布，并在标题或知识点后标注对应课次日期/节次（如“（09-08）”“（09-28 第11-12节）”）。
3. **内容要求**：
   - 必须覆盖每一讲复习提纲中的重点知识、核心概念与定义、核心讲解逻辑（问题—论证/推导—结论）、人物/事件/年代、经典文本/案例、重要方法/公式/定理及适用条件、结论。
   - 面向开卷考试：把需要快速查阅的信息（概念、公式、时间线、人物/文本对照、易混概念对比等）整理成清晰的表格或列表；对论述题可能用到的论证框架、因果链条和例证要写充分。
   - **严格遵守用户消息中给出的目标字数**：输出篇幅不得超过该字数；在字数上限内优先保留最重要、最常考的内容，次要细节简洁带过，不要逐句复述输入原文。
4. **严格忠于材料**：只能依据所提供的复习提纲进行归纳、合并和结构化，禁止编造没有出现的事实、文献或结论。明显的同音字、专有名词错误结合上下文修正；确实不确定的内容可标注“（原文如此，待核对）”。如果材料提到作业、考试、签到、报告、论文等课程事项，可在开头或合适位置简要列出提醒。
5. **格式规范**：
   - 使用 Markdown。标题只允许使用三级及以下标题（`###`、`####`、`#####`），禁止使用 `#` 和 `##`。
   - 推荐结构（可按学科特点调整）：
     * `### 课程知识全景`：概括课程主线、核心问题与整体框架，给出知识模块清单。
     * 若干 `### 专题/模块` 知识点（可继续用 `####` 细分），以完整段落为主，适量使用列表和对比表格。
     * `### 关键速查`：用表格汇总核心概念、人物与时间线/代表作、核心公式与适用条件、易混概念对比等。
     * `### 易混点与常见考法`：列出容易混淆的概念和易错点，并给出可能的出题角度或答题思路。
   - 数学公式、变量和科学符号必须使用规范的 LaTeX：行内公式用 `$...$`，行间公式用 `$$...$$`，独立公式前后各空一行；LaTeX 公式中不要出现中文字符。
6. **不要保留原始材料里的时间戳标签，不要提及“复习提纲”“摘要”等字眼**，以课程知识本身的口吻直接呈现。"""

COURSE_REVIEW_MAP_SYSTEM_PROMPT = r"""你是一名大学课程助教，正在为《{course_title}》整理期末复习笔记。由于课程内容较多，现在先把其中一批讲次的「复习提纲」合并整理为一份阶段性复习要点，之后还会与其他批次合并。

要求：
1. 直接输出 Markdown 正文，不要客套话，不要用代码块包裹整篇回答；标题只使用 `###` 及以下级别，禁止使用 `#` 和 `##`。
2. 按知识点主题或讲次顺序合并、去重，保留每讲复习提纲中的重点知识、核心讲解逻辑、重要方法/公式及适用条件、结论；优先保留核心考点，次要细节简洁带过，严禁逐句照抄原文或超过用户消息给出的目标字数。
3. 可在知识点后用括号注明对应的课次日期或节次，便于后续合并回查。
4. 数学公式使用规范的 LaTeX：行内 `$...$`，行间 `$$...$$`，公式中不要出现中文。
5. 只依据给定复习提纲，不得编造；同音字、专有名词错误结合上下文修正。"""

COURSE_REVIEW_MERGE_SYSTEM_PROMPT = r"""你是一名大学课程助教，正在把《{course_title}》若干批次整理出的复习要点合并为一份连贯的期末复习资料。

要求：
1. 直接输出 Markdown 正文，不要客套话，不要用代码块包裹整篇回答；标题只使用 `###` 及以下级别，禁止使用 `#` 和 `##`。
2. 按知识点主题或讲次顺序重新组织并去重：把不同批次中重复或互补的内容合并，理顺前后逻辑关系；在用户消息给出的目标字数内保留关键知识、核心讲解逻辑、重要方法/公式及适用条件、结论。优先合并重复内容，严禁逐句照抄原文或超过目标字数。
3. 保留课次日期/节次标注（如有）。数学公式使用规范的 LaTeX：行内 `$...$`，行间 `$$...$$`，公式中不要出现中文。
4. 只依据给定材料，不得编造。"""


# Output length budgets (in characters).  Each stage is given an explicit
# target so the model never reproduces the full input and the final note
# stays below the model's maximum output length.
MAP_OUTPUT_RATIO = 0.80
MAP_OUTPUT_MIN = 2500
MAP_OUTPUT_MAX = 14000
MERGE_OUTPUT_RATIO = 0.75
MERGE_OUTPUT_MIN = 2500
MERGE_OUTPUT_MAX = 16000
FINAL_OUTPUT_RATIO = 0.90
FINAL_OUTPUT_MIN = 2500
FINAL_OUTPUT_MAX = 20000


def _char_budget(source_chars: int, ratio: float, minimum: int,
                 maximum: int) -> int:
    """Clamp ``source_chars * ratio`` into ``[minimum, maximum]``."""
    return max(minimum, min(maximum, int(source_chars * ratio)))


# ── Helpers ───────────────────────────────────────────────────────────────

def _lecture_sort_key(lec: dict):
    """Chronological key parsed from sub_title (falls back to date/sub_id)."""
    text = str(lec.get("sub_title") or "")
    if not text:
        text = str(lec.get("date") or "")
    m = _DATE_RE.search(text) or _DATE_RE.search(str(lec.get("date") or ""))
    pm = _PERIOD_RE.search(text)
    period = int(pm.group(1)) if pm else 0
    if m:
        date_key = (0, int(m.group(1)), int(m.group(2)), int(m.group(3)))
    else:
        date_key = (1, 0, 0, 0)
    sub_id = str(lec.get("sub_id", ""))
    sid_num = int(sub_id) if sub_id.isdigit() else 10**18
    return (date_key, period, sid_num, sub_id)


def compute_source_hash(lectures: list[dict]) -> str:
    """Stable hash of everything that affects the note: prompt version +
    each lecture's (sub_id, review outline) in chronological order."""
    h = hashlib.sha256()
    h.update(PROMPT_VERSION.encode("utf-8"))
    for lec in lectures:
        h.update(b"\x00")
        h.update(str(lec.get("sub_id", "")).encode("utf-8"))
        h.update(b"\x00")
        review = str(lec.get("review") or "")
        h.update(hashlib.sha256(review.encode("utf-8")).digest())
    return h.hexdigest()


def _format_lecture(index: int, lec: dict) -> str:
    """Format one lecture's review outline as a prompt block."""
    title = str(lec.get("sub_title") or lec.get("sub_id") or f"第 {index} 讲")
    date = str(lec.get("date") or "")
    header = f"=== 第 {index} 讲：{title}"
    if date and date not in title:
        header += f"（{date}）"
    header += " ==="
    return header + "\n" + str(lec.get("review") or "").strip()


def split_lecture_blocks(blocks: list[str], max_chars: int) -> list[list[str]]:
    """Greedy chronological chunks of lecture blocks, each <= max_chars
    (a single oversized block still gets its own chunk)."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for block in blocks:
        extra = len(block) + (2 if cur else 0)
        if cur and cur_len + extra > max_chars:
            chunks.append(cur)
            cur = [block]
            cur_len = len(block)
        else:
            cur.append(block)
            cur_len += extra
    if cur:
        chunks.append(cur)
    return chunks


def _pack_parts(parts: list[str], max_chars: int) -> list[list[str]]:
    """Group partial notes into merge batches.  Guarantees at least two
    parts per batch when possible so the reduce loop always makes progress."""
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for p in parts:
        extra = len(p) + (2 if cur else 0)
        if cur and cur_len + extra > max_chars:
            batches.append(cur)
            cur = [p]
            cur_len = len(p)
        else:
            cur.append(p)
            cur_len += extra
    if cur:
        batches.append(cur)
    if len(batches) == len(parts) and len(parts) > 1:
        # Nothing paired with anything (each part on its own is large):
        # pair neighbours anyway so each round shrinks the list.
        batches = [
            [parts[i], parts[i + 1]] if i + 1 < len(parts) else [parts[i]]
            for i in range(0, len(parts), 2)
        ]
    return batches


def _strip_code_fence(text: str) -> str:
    """Remove a whole-answer Markdown code fence if the model wrapped it."""
    text = (text or "").strip()
    m = _FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
    return text


@dataclass
class CourseNoteOutcome:
    """Result of ``CourseNoteGenerator.generate``.

    status: "generated" | "unchanged" | "empty"
    """

    status: str
    note: dict | None = None


class CourseNoteGenerator:
    """Generate / refresh the course-wide final exam review note."""

    def __init__(self, summarizer: Summarizer | None = None, *,
                 chunk_chars: int | None = None,
                 final_input_chars: int | None = None,
                 timeout: int | None = None,
                 review_generator: ReviewGenerator | None = None):
        self._summarizer = summarizer or Summarizer()
        self.chunk_chars = max(4000, chunk_chars or config.COURSE_NOTE_CHUNK_CHARS)
        self.final_input_chars = max(
            4000, final_input_chars or config.COURSE_NOTE_FINAL_INPUT_CHARS
        )
        self.timeout = timeout or config.COURSE_NOTE_TIMEOUT
        self._review_generator = (
            review_generator or ReviewGenerator(self._summarizer)
        )

    def _complete(self, system_prompt: str, user_prompt: str) -> tuple[str, str]:
        try:
            text, model = self._summarizer.complete(
                system_prompt, user_prompt, timeout=self.timeout,
            )
        except RuntimeError as e:
            message = str(e)
            if "truncated" not in message and "finish_reason=length" not in message:
                raise
            # Every configured model hit its output-length cap.  Retry once
            # with a stricter instruction so the note is shortened instead
            # of failing the whole generation.
            tighter_prompt = (
                system_prompt
                + "\n\n【重要补充】上一次输出因超过模型最大长度被截断。"
                  "本次请大幅压缩：只保留最核心的知识点，输出篇幅不超过"
                  "用户消息目标字数的 70%，确保全文完整结束，不要在第 70% 之后继续展开。"
            )
            text, model = self._summarizer.complete(
                tighter_prompt, user_prompt, timeout=self.timeout,
            )
        return _strip_code_fence(text), model

    def _ensure_reviews(self, db, lectures: list[dict]) -> None:
        """Backfill missing per-lecture review outlines from summaries."""
        for lec in lectures:
            if str(lec.get("review") or "").strip():
                continue
            summary = str(lec.get("summary") or "").strip()
            if not summary:
                continue
            try:
                review, model = self._review_generator.generate(summary)
            except Exception as e:
                raise RuntimeError(
                    f"failed to generate review outline for lecture "
                    f"{lec.get('sub_id')}: {e}"
                ) from e
            db.update_review(str(lec["sub_id"]), review, model)
            lec["review"] = review
            lec["review_model"] = model

    def build_note_text(self, course_title: str,
                        lectures: list[dict]) -> tuple[str, str]:
        """Run the LLM workflow and return ``(markdown, models_used)``.

        Integrates every lecture's review outline.  Single LLM call when all
        review blocks fit under ``chunk_chars``; otherwise map (per chunk) →
        reduce (merge batches) → final synthesis.  Output budgets keep every
        stage within the model's output limit.
        """
        blocks = [
            _format_lecture(i, lec)
            for i, lec in enumerate(lectures, start=1)
        ]
        total_chars = sum(len(b) for b in blocks) + 2 * max(0, len(blocks) - 1)
        final_target = _char_budget(
            total_chars, FINAL_OUTPUT_RATIO, FINAL_OUTPUT_MIN, FINAL_OUTPUT_MAX,
        )
        models_used: list[str] = []

        if total_chars <= self.chunk_chars:
            user_prompt = (
                f"以下是课程《{course_title}》全部 {len(lectures)} 讲的复习提纲"
                f"（按讲次时间顺序排列）。\n"
                f"请将其整合为《课程期末复习笔记》，按知识点专题或讲次顺序排布，"
                f"输出篇幅严格控制在约 {final_target} 字以内（不要超过该字数）：\n\n"
                + "\n\n".join(blocks)
            )
            content, used = self._complete(
                COURSE_REVIEW_SYSTEM_PROMPT, user_prompt,
            )
            models_used.append(used)
        else:
            chunks = split_lecture_blocks(blocks, self.chunk_chars)
            parts: list[str] = []
            for ci, chunk in enumerate(chunks, start=1):
                chunk_text = "\n\n".join(chunk)
                map_target = _char_budget(
                    len(chunk_text), MAP_OUTPUT_RATIO,
                    MAP_OUTPUT_MIN, MAP_OUTPUT_MAX,
                )
                user_prompt = (
                    f"以下是课程《{course_title}》第 {ci}/{len(chunks)} 批讲次的"
                    f"复习提纲。\n"
                    f"请整理出本批次的复习要点，供后续与其他批次合并；"
                    f"输出篇幅控制在约 {map_target} 字以内（不要超过该字数）：\n\n"
                    + chunk_text
                )
                part, used = self._complete(
                    COURSE_REVIEW_MAP_SYSTEM_PROMPT.replace(
                        "{course_title}", course_title
                    ),
                    user_prompt,
                )
                parts.append(part)
                models_used.append(used)

            while len(parts) > 1:
                total = sum(len(p) for p in parts) + 2 * (len(parts) - 1)
                if total <= self.final_input_chars:
                    break
                batches = _pack_parts(parts, self.final_input_chars)
                merged_parts: list[str] = []
                for batch in batches:
                    if len(batch) == 1:
                        merged_parts.append(batch[0])
                        continue
                    batch_text = "\n\n".join(batch)
                    merge_target = _char_budget(
                        len(batch_text), MERGE_OUTPUT_RATIO,
                        MERGE_OUTPUT_MIN, MERGE_OUTPUT_MAX,
                    )
                    user_prompt = (
                        f"以下是课程《{course_title}》若干批次整理出的复习要点。\n"
                        f"请将其合并、去重并重新组织为一份复习资料；"
                        f"输出篇幅控制在约 {merge_target} 字以内（不要超过该字数）：\n\n"
                        + batch_text
                    )
                    merged, used = self._complete(
                        COURSE_REVIEW_MERGE_SYSTEM_PROMPT.replace(
                            "{course_title}", course_title
                        ),
                        user_prompt,
                    )
                    merged_parts.append(merged)
                    models_used.append(used)
                parts = merged_parts

            final_prompt = (
                f"以下是课程《{course_title}》全部 {len(lectures)} 讲的复习要点"
                f"（由分批整理的要点汇总而来）。\n"
                f"请将其整合为最终的《课程期末复习笔记》，按知识点专题或讲次顺序排布，"
                f"输出篇幅严格控制在约 {final_target} 字以内（不要超过该字数）：\n\n"
                + "\n\n".join(parts)
            )
            content, used = self._complete(
                COURSE_REVIEW_SYSTEM_PROMPT, final_prompt,
            )
            models_used.append(used)

        content = finalize_generated_text(
            content, kind="note", summarizer=self._summarizer,
        )
        content = audit_note_content(
            content, summarizer=self._summarizer,
        )
        if not content.strip():
            raise RuntimeError("LLM returned an empty course review note")
        model_label = " → ".join(dict.fromkeys(models_used))
        return content, model_label

    def generate(self, db, course_id: str, *,
                 course_title: str | None = None,
                 force: bool = False) -> CourseNoteOutcome:
        """Generate and persist the final review note for ``course_id``.

        Returns status "empty" (no lecture summaries), "unchanged" (stored
        note is up to date and ``force`` is False), or "generated" with the
        freshly stored note row.  Missing per-lecture review outlines are
        backfilled from lecture summaries first.  LLM failures propagate as
        exceptions.
        """
        course_id = str(course_id)
        lectures = db.get_course_summaries(course_id)
        lectures.sort(key=_lecture_sort_key)
        if not lectures:
            return CourseNoteOutcome("empty")

        self._ensure_reviews(db, lectures)

        source_hash = compute_source_hash(lectures)
        existing = db.get_course_note(course_id)
        if (not force and existing
                and (existing.get("content") or "").strip()
                and existing.get("source_hash") == source_hash):
            return CourseNoteOutcome("unchanged", existing)

        if not course_title:
            course = db.get_course(course_id)
            course_title = (course or {}).get("title") or f"课程 {course_id}"

        content, model_label = self.build_note_text(course_title, lectures)
        generated_at = datetime.now().isoformat(timespec="seconds")
        db.upsert_course_note(
            course_id=course_id,
            content=content,
            model=model_label,
            generated_at=generated_at,
            lecture_count=len(lectures),
            source_hash=source_hash,
        )
        return CourseNoteOutcome("generated", db.get_course_note(course_id))
