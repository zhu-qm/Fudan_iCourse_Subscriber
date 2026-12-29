import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai.content_fix import (
    PROOFREAD_SYSTEM_PROMPT,
    ContentProofreader,
    build_proofread_prompt,
    finalize_generated_text,
    normalize_math_delimiters,
    split_proofread_chunks,
)
from src.ai.course_note import (
    COURSE_REVIEW_SYSTEM_PROMPT,
    CourseNoteGenerator,
)
from src.ai.review import REVIEW_SYSTEM_PROMPT, ReviewGenerator
from src.api.emailer import _md_to_html
from src.data.database import Database

ROOT = Path(__file__).resolve().parents[1]


class NormalizeMathDelimitersTests(unittest.TestCase):
    def test_converts_backslash_delimiters_to_dollar(self):
        self.assertEqual(
            normalize_math_delimiters(r"若 \(x^2\) 与 \[a+b\] 演示"),
            "若 $x^2$ 与 \n\n$$a+b$$\n\n 演示",
        )

    def test_repairs_dangling_inline_opener_before_display_formula(self):
        # The exact shape seen in a real course note.
        broken = (
            r"区间可加性：若 $f$ 在 $[a,b]$ 上可积，则在任意子区间上可积；"
            r"若 \(a\[\int_a^b f\,dx=\int_a^c f\,dx+\int_c^b f\,dx.\]"
        )
        fixed = normalize_math_delimiters(broken)
        self.assertNotIn(r"\(", fixed)
        self.assertNotIn(r"\[", fixed)
        self.assertNotIn(r"\]", fixed)
        self.assertIn("$$\\int_a^b f\\,dx=\\int_a^c f\\,dx+", fixed)
        self.assertTrue(fixed.endswith("$$"))

    def test_preserves_latex_line_breaks_and_code_blocks(self):
        text = (
            "$$\\begin{aligned} a &= b \\\\[4pt] c &= d \\end{aligned}$$\n"
            "代码 `\\(x\\)` 保持原样\n"
            "```\n\\(y\\[z\\]\n```\n"
            "结尾 \\(w\\)"
        )
        out = normalize_math_delimiters(text)
        self.assertIn(r"\\[4pt]", out)
        self.assertIn(r"`\(x\)`", out)
        self.assertIn("```\n\\(y\\[z\\]\n```", out)
        self.assertTrue(out.endswith("$w$"))

    def test_unmatched_dollar_is_escaped_but_currency_does_not_eat_math(self):
        self.assertEqual(
            normalize_math_delimiters(r"价格 $5 和 $x$ 以及 \(y\)"),
            r"价格 \$5 和 $x$ 以及 $y$",
        )
        self.assertEqual(
            normalize_math_delimiters(r"花费 $5 吧"),
            r"花费 \$5 吧",
        )

    def test_stray_closers_are_removed_and_idempotent(self):
        sources = [
            r"\(a\)\[b\]",
            r"若 \(x\) 与 \[y\]",
            r"$$\begin{aligned} a &= b \\[4pt] c &= d \end{aligned}$$",
            r"价格 $5 和 $x$ 以及 \(y\)",
            "行内 $ a + b $ 结束",
            "前面 \\( x\ny \\) 后面",
        ]
        for src in sources:
            once = normalize_math_delimiters(src)
            self.assertEqual(normalize_math_delimiters(once), once)

    def test_does_not_touch_balanced_canonical_math(self):
        text = "设 $x_i$ 为观测值。\n\n$$\\sum_{i=1}^n x_i$$\n"
        self.assertEqual(normalize_math_delimiters(text), text)


class SplitProofreadChunksTests(unittest.TestCase):
    def test_chunks_round_trip_and_respect_budget(self):
        text = "".join(
            f"### 专题{i}\n\n" + ("内容 $x^2$。\n\n" * 15) for i in range(1, 6)
        )
        chunks = split_proofread_chunks(text, 160)
        self.assertEqual("".join(chunks), text)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 160)
        self.assertTrue(any(c.startswith("### 专题") for c in chunks))

    def test_oversized_single_paragraph_is_kept_as_one_chunk(self):
        text = "### 专题\n\n" + ("长" * 500)
        chunks = split_proofread_chunks(text, 100)
        self.assertEqual("".join(chunks), text)
        self.assertIn("长" * 500, chunks)


class _ProofreadFake:
    """Stand-in exposing proofread() while complete() must not be used."""

    def __init__(self, transform=None, exc=None):
        self.calls = []
        self.transform = transform or (lambda kind, text: text)
        self.exc = exc

    def complete(self, *args, **kwargs):
        raise AssertionError("complete() should not be called")

    def proofread(self, kind, text, timeout=300):
        self.calls.append((kind, text))
        if self.exc is not None:
            raise self.exc
        return self.transform(kind, text), "fake/proofread"


class ContentProofreaderTests(unittest.TestCase):
    def test_applies_valid_correction_and_normalizes_delimiters(self):
        original = "### 定理\n\n若 \\(a\\[x^2+y^2=z^2.\\]\n" + "补充说明。" * 40

        def fix(kind, text):
            self.assertEqual(kind, "note")
            return text.replace("x^2+y^2", "x^2+y^2")

        fake = _ProofreadFake(fix)
        out = ContentProofreader(fake, enabled=True, chunk_chars=100000).proofread(
            original, kind="note",
        )
        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn(r"\(", out)
        self.assertIn("$x^2+y^2=z^2.$", out)

    def test_fixes_formula_slip_from_model(self):
        original = "### 勾股定理\n\n直角三角形满足 $a^2+b= c^2$。\n" + "说明文字。" * 40
        fake = _ProofreadFake(
            lambda kind, text: text.replace("$a^2+b= c^2$", "$a^2+b^2=c^2$")
        )
        out = ContentProofreader(fake, enabled=True).proofread(
            original, kind="review",
        )
        self.assertIn("$a^2+b^2=c^2$", out)

    def test_suspicious_outputs_fall_back_to_normalized_original(self):
        original = (
            "### 标题\n\n内容 $x^2$ 与 \\(y\\)。" + "说明文字。" * 60
        )
        bad_outputs = [
            "抱歉，我无法完成这个请求。",
            "### 标题\n\n太短了。",
            "",
            "### 标题\n\n" + "改写" * 2000,
        ]
        for bad in bad_outputs:
            fake = _ProofreadFake(lambda kind, text, bad=bad: bad)
            out = ContentProofreader(fake, enabled=True).proofread(
                original, kind="note",
            )
            self.assertIn("内容 $x^2$ 与 $y$。", out)
            self.assertNotIn("抱歉", out)

    def test_proofread_exception_falls_back(self):
        original = "### 标题\n\n正常内容 $x$。"
        fake = _ProofreadFake(exc=RuntimeError("all models failed"))
        out = ContentProofreader(fake, enabled=True).proofread(
            original, kind="summary",
        )
        self.assertEqual(out, original)

    def test_chunks_are_proofread_separately(self):
        text = "".join(
            f"### 专题{i}\n\n" + ("正文 $x^2$。\n\n" * 20) for i in range(1, 5)
        )
        fake = _ProofreadFake()
        out = ContentProofreader(
            fake, enabled=True, chunk_chars=200,
        ).proofread(text, kind="note")
        self.assertGreater(len(fake.calls), 1)
        self.assertEqual(out, text)
        for _, chunk in fake.calls:
            self.assertLessEqual(len(chunk), 200)

    def test_disabled_only_normalizes(self):
        fake = _ProofreadFake()
        out = ContentProofreader(fake, enabled=False).proofread(
            r"若 \(x\) 成立", kind="summary",
        )
        self.assertEqual(out, "若 $x$ 成立")
        self.assertEqual(fake.calls, [])

    def test_finalize_skips_llm_when_summarizer_lacks_proofread(self):
        class OnlyComplete:
            def complete(self, *args, **kwargs):
                raise AssertionError("must not be called")

        out = finalize_generated_text(
            r"若 \(x\) 成立", kind="summary", summarizer=OnlyComplete(),
        )
        self.assertEqual(out, "若 $x$ 成立")

    def test_prompt_mentions_formula_and_delimiter_requirements(self):
        system_prompt, user_prompt = build_proofread_prompt("review", "正文 $x$")
        self.assertEqual(system_prompt, PROOFREAD_SYSTEM_PROMPT)
        self.assertIn("单讲复习提纲", user_prompt)
        self.assertIn("漏写平方", system_prompt)
        self.assertIn("成对", system_prompt)


class GeneratorIntegrationTests(unittest.TestCase):
    def test_review_generator_applies_proofread_layer(self):
        class Fake:
            def __init__(self):
                self.prompts = []

            def complete(self, system_prompt, user_prompt, timeout=180,
                         temperature=None):
                self.prompts.append(system_prompt)
                return "### 复习\n- 结论 $x$。", "fake/review"

            def proofread(self, kind, text, timeout=300):
                self.prompts.append("PROOFREAD:" + kind)
                return text.replace("$x$", "$x^2$"), "fake/proofread"

        fake = Fake()
        review, model = ReviewGenerator(fake, timeout=30).generate("字" * 5000)
        self.assertEqual(model, "fake/review")
        self.assertEqual(review, "### 复习\n- 结论 $x^2$。")
        self.assertEqual(fake.prompts, [REVIEW_SYSTEM_PROMPT, "PROOFREAD:review"])

    def test_course_note_generator_proofreads_final_note(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Database(os.path.join(tmp.name, "icourse.db"))
        self.addCleanup(db.conn.close)
        db.upsert_course("101", "测试课程", "王老师")
        db.insert_lecture("1", "101", "2026-09-08第4-5节", "2026-09-08")
        db.update_summary("1", "摘要", "fake/model")
        db.update_review("1", "### 复习\n要点", "fake/review")

        class Fake:
            def __init__(self):
                self.proofread_kinds = []

            def complete(self, system_prompt, user_prompt, timeout=180,
                         temperature=None):
                if system_prompt != COURSE_REVIEW_SYSTEM_PROMPT:
                    raise AssertionError(system_prompt[:80])
                return "### 总复习\n公式 $a^2+b=c^2$ 与 \\(y\\)。", "fake/final"

            def proofread(self, kind, text, timeout=300):
                self.proofread_kinds.append(kind)
                return text.replace("$a^2+b=c^2$", "$a^2+b^2=c^2$"), "fake/p"

        fake = Fake()
        gen = CourseNoteGenerator(fake, chunk_chars=4000,
                                  final_input_chars=4000, timeout=30)
        outcome = gen.generate(db, "101")
        self.assertEqual(outcome.status, "generated")
        self.assertEqual(fake.proofread_kinds, ["note"])
        content = db.get_course_note("101")["content"]
        self.assertIn("$a^2+b^2=c^2$", content)
        self.assertIn("$y$", content)


class RenderTimeNormalizationTests(unittest.TestCase):
    def test_email_html_repairs_broken_delimiters(self):
        broken = (
            r"区间可加性：若 $f$ 在 $[a,b]$ 上可积；"
            r"若 \(a\[\int_a^b f\,dx=\int_a^c f\,dx+\int_c^b f\,dx.\]"
        )
        with patch("src.api.emailer._render_latex_images", return_value={}):
            html = _md_to_html(broken)
        self.assertNotIn(r"\(", html)
        self.assertNotIn(r"\[", html)
        self.assertIn("int_a^b f", html)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_frontend_normalizer_matches_python_on_key_cases(self):
        script = (
            "global.window = {};"
            f"require({json.dumps(str(ROOT / 'frontend/js/mathfix.js'))});"
            "const fs = require('fs');"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));"
            "process.stdout.write(JSON.stringify("
            "cases.map(c => window.ICS.mathfix.normalize(c))));"
        )
        cases = [
            r"区间可加性：若 \(a\[\int_a^b f\,dx=\int_a^c f\,dx+\int_c^b f\,dx.\]",
            r"价格 $5 和 $x$ 以及 \(y\)",
            "```\n\\(y\\[z\\]\n```\n结尾 \\(w\\)",
            r"\(a\)\[b\]",
            r"$$x$$$$y$$",
        ]
        proc = subprocess.run(
            ["node", "-e", script], input=json.dumps(cases), text=True,
            capture_output=True, check=True, timeout=30,
        )
        js_results = json.loads(proc.stdout)
        py_results = [normalize_math_delimiters(c) for c in cases]
        self.assertEqual(js_results, py_results)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_frontend_render_escapes_lt_inside_inline_math(self):
        # Regression: "$a<b$" became "\(a<b\)" in HTML and the browser
        # parsed "<b..." as a tag, swallowing the following text.
        script = (
            "global.window = {};"
            f"require({json.dumps(str(ROOT / 'frontend/js/mathfix.js'))});"
            "global.marked = { parse: function (s) { return s; } };"
            "global.DOMPurify = { sanitize: function (s) { return s; } };"
            f"require({json.dumps(str(ROOT / 'frontend/js/render.js'))});"
            "const md = '若 $f\\\\in C[a,b]$、$a<b$，则存在 $\\\\lambda$，使';"
            "process.stdout.write(window.ICS.render.renderMarkdown(md));"
        )
        proc = subprocess.run(
            ["node", "-e", script], text=True, capture_output=True,
            check=True, timeout=30,
        )
        html = proc.stdout
        self.assertIn("a&lt;b", html)
        self.assertNotIn("a<b", html)
        self.assertIn("则存在", html)


if __name__ == "__main__":
    unittest.main()
