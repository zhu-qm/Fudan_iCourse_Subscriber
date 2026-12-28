"""Per-lecture exam review outline (~1/5 the length of the lecture summary).

The review outline is a compact, exam-oriented distillation of one lecture's
full summary: key knowledge points, core explanation logic, important methods
/ formulas / conclusions.  It powers the "复习" view on the lecture detail
page and is also the source material for the course-wide final review note.

Generation happens right after a lecture summary is saved (LectureRunner),
and missing outlines for older lectures are backfilled by
``CourseNoteGenerator`` before a course review note is built.
"""

from __future__ import annotations

import re

from src.runtime import config
from src.ai.content_fix import finalize_generated_text

# Bump when the prompt/rules change (stored outlines are not auto-invalidated
# by this constant today, but it is kept for future migrations).
REVIEW_PROMPT_VERSION = "lecture-review-v1"

_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)

REVIEW_SYSTEM_PROMPT = r"""你是一名大学课程助教，需要为学生准备一份用于考前快速复习的「复习提纲」。

输入是一节课的完整课堂笔记摘要。请提炼出一份约 1/5 长度的复习提纲（目标字数见用户消息），严格遵守以下要求：

1. **只保留重点**：重点知识、核心概念与结论、核心讲解逻辑（这一讲要解决什么问题、老师如何一步步论证或推导、各部分之间的关系）、重要方法/公式/定理及适用条件、典型例子。删除背景铺垫、口语化表达、重复内容和次要细节。
2. **提纲式呈现**：直接输出 Markdown 正文，不要客套话，不要用代码块包裹整篇回答；标题只允许使用三级及以下标题（`###`、`####`、`#####`），禁止使用 `#` 和 `##`；以短段落和要点列表为主，必要时使用对比表格。
3. **严格控制在目标字数以内**，不要超过用户消息给出的字数，不要逐句复述原文。
4. 数学公式、变量和科学符号必须使用规范的 LaTeX：行内 `$...$`，行间 `$$...$$`，独立公式前后各空一行，公式中不要出现中文字符。
5. **严格忠于摘要**，不得编造摘要中没有出现的事实、文献或结论；摘要中明显的语音识别同音字、专有名词错误请结合上下文修正。
6. 不要保留原始摘要中的时间戳标签（如 `[页 N @ mm:ss]`），不要提及“摘要”等字眼，直接以课程知识的口吻呈现。"""


def review_target_chars(summary: str) -> int:
    """Target length for a lecture review outline: ~1/5 of its summary."""
    n = len((summary or "").strip())
    if n <= 0:
        return 0
    return max(300, int(round(n / 5)))


def _strip_code_fence(text: str) -> str:
    text = (text or "").strip()
    m = _FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
    return text


class ReviewGenerator:
    """Generate a concise review outline for one lecture summary."""

    def __init__(self, summarizer=None, *, timeout: int | None = None):
        if summarizer is None:
            from src.ai.summarizer import Summarizer
            summarizer = Summarizer()
        self._summarizer = summarizer
        self.timeout = timeout or config.REVIEW_TIMEOUT

    def _complete(self, system_prompt: str,
                  user_prompt: str) -> tuple[str, str]:
        try:
            text, model = self._summarizer.complete(
                system_prompt, user_prompt, timeout=self.timeout,
            )
        except RuntimeError as e:
            message = str(e)
            if "truncated" not in message and "finish_reason=length" not in message:
                raise
            tighter = (
                system_prompt
                + "\n\n【重要补充】上一次输出因超过模型最大长度被截断。"
                  "本次请进一步压缩：只保留最核心的考点，输出篇幅不超过"
                  "目标字数的 70%，确保全文完整结束。"
            )
            text, model = self._summarizer.complete(
                tighter, user_prompt, timeout=self.timeout,
            )
        return _strip_code_fence(text), model

    def generate(self, summary: str) -> tuple[str, str]:
        """Return ``(review_markdown, model_used)`` for ``summary``."""
        summary = (summary or "").strip()
        if not summary:
            raise ValueError("cannot generate a review outline from an empty summary")
        target = review_target_chars(summary)
        user_prompt = (
            f"以下是一节课的课堂笔记摘要（共 {len(summary)} 字）。"
            f"请提炼一份约 {target} 字的考前复习提纲（不要超过 {target} 字）：\n\n"
            + summary
        )
        text, model = self._complete(REVIEW_SYSTEM_PROMPT, user_prompt)
        text = finalize_generated_text(
            text, kind="review", summarizer=self._summarizer,
        )
        text = text.strip()
        if not text:
            raise RuntimeError("LLM returned an empty review outline")
        return text, model
