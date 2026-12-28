import json
import os
import tempfile
import unittest

from src.ai.content_audit import (
    AUDIT_PROMPT_VERSION,
    AUDIT_SYSTEM_PROMPT,
    audit_note_content,
    build_audit_prompt,
    parse_audit_issues,
    render_audit_section,
)
from src.ai.course_note import (
    COURSE_REVIEW_SYSTEM_PROMPT,
    CourseNoteGenerator,
)
from src.data.database import Database

NOTE = (
    "### 专题一 极限\n\n"
    "函数 $f(x)=x^2$ 在 $x=1$ 处的导数为 $f'(1)=2$。\n\n"
    "### 专题二 积分\n\n"
    "由定义可直接得到 $f'(1)=3$。\n"
)


class BuildPromptTests(unittest.TestCase):
    def test_prompt_requires_json_verbatim_quotes_and_high_confidence(self):
        system_prompt, user_prompt = build_audit_prompt(NOTE, max_issues=3)
        self.assertIn('"issues"', system_prompt)
        self.assertIn("逐字", system_prompt)
        self.assertIn('"high"', system_prompt)
        self.assertIn("最多报告 3 条", system_prompt)
        self.assertIn(NOTE, user_prompt)


class ParseAuditTests(unittest.TestCase):
    def test_valid_json_issue_is_kept(self):
        raw = json.dumps({"issues": [{
            "location": "专题一 极限",
            "quote": "在 $x=1$ 处的导数为 $f'(1)=2$",
            "issue": "与专题二给出的导数结论矛盾",
            "evidence": "专题二写 $f'(1)=3$",
            "confidence": "high",
        }]}, ensure_ascii=False)
        issues = parse_audit_issues(raw, NOTE)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["location"], "专题一 极限")
        self.assertIn("导数", issues[0]["issue"])

    def test_fenced_json_and_chinese_keys_are_parsed(self):
        raw = (
            "```json\n"
            + json.dumps({"issues": [{
                "位置": "专题二",
                "原文": "f'(1)=3",
                "问题": "与专题一结论矛盾",
                "依据": "专题一给的是 2",
                "置信度": "高",
            }]}, ensure_ascii=False)
            + "\n```"
        )
        issues = parse_audit_issues(raw, NOTE)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["quote"], "f'(1)=3")

    def test_quote_not_in_note_is_dropped(self):
        raw = json.dumps({"issues": [{
            "quote": "笔记中根本不存在的句子",
            "issue": "编造的矛盾",
            "confidence": "high",
        }]}, ensure_ascii=False)
        self.assertEqual(parse_audit_issues(raw, NOTE), [])

    def test_low_confidence_and_malformed_output_are_dropped(self):
        low = json.dumps({"issues": [{
            "quote": "f'(1)=3",
            "issue": "也许有矛盾",
            "confidence": "medium",
        }]}, ensure_ascii=False)
        self.assertEqual(parse_audit_issues(low, NOTE), [])
        for raw in ("", "抱歉，我无法审核", "{bad json", "{\"issues\": 3}"):
            self.assertEqual(parse_audit_issues(raw, NOTE), [])

    def test_duplicates_are_removed_and_count_is_capped(self):
        items = [{
            "quote": "f'(1)=3",
            "issue": "矛盾",
            "confidence": "high",
        }] * 6 + [{
            "quote": "f'(1)=2",
            "issue": "另一个矛盾",
            "confidence": "high",
        }]
        issues = parse_audit_issues(
            json.dumps({"issues": items}, ensure_ascii=False),
            NOTE, max_issues=2,
        )
        self.assertEqual(len(issues), 2)
        self.assertEqual(issues[0]["quote"], "f'(1)=3")
        self.assertEqual(issues[1]["quote"], "f'(1)=2")


class RenderAndApplyTests(unittest.TestCase):
    def test_section_format(self):
        section = render_audit_section([{
            "location": "专题一",
            "quote": "f'(1)=2",
            "issue": "与后文矛盾",
            "evidence": "后文写 3",
        }])
        self.assertTrue(section.startswith("### 待核对"))
        self.assertIn("原文未作改动", section)
        self.assertIn("- **位置**：专题一", section)
        self.assertIn("原文：“f'(1)=2”", section)
        self.assertIn("疑点：与后文矛盾", section)
        self.assertIn("依据：后文写 3", section)

    def test_audit_appends_section_without_editing_body(self):
        class Fake:
            def __init__(self, payload):
                self.payload = payload
                self.calls = []

            def audit_note(self, text, timeout=300):
                self.calls.append(text)
                return self.payload, "fake/audit"

        payload = json.dumps({"issues": [{
            "location": "专题一",
            "quote": "f'(1)=2",
            "issue": "与专题二矛盾",
            "evidence": "专题二写 f'(1)=3",
            "confidence": "high",
        }]}, ensure_ascii=False)
        fake = Fake(payload)
        out = audit_note_content(NOTE, summarizer=fake, enabled=True)
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(out.startswith(NOTE.rstrip()))
        self.assertIn("### 待核对", out)
        self.assertIn("f'(1)=2", out)

    def test_no_issues_leaves_note_unchanged(self):
        class Fake:
            def audit_note(self, text, timeout=300):
                return '{"issues": []}', "fake/audit"

        self.assertEqual(
            audit_note_content(NOTE, summarizer=Fake(), enabled=True), NOTE,
        )

    def test_failures_disable_and_missing_method_leave_note_unchanged(self):
        class Boom:
            def audit_note(self, text, timeout=300):
                raise RuntimeError("all models failed")

        class OnlyComplete:
            def complete(self, *args, **kwargs):
                raise AssertionError("must not be called")

        class NeverCalled:
            def audit_note(self, text, timeout=300):
                raise AssertionError("must not be called")

        self.assertEqual(
            audit_note_content(NOTE, summarizer=Boom(), enabled=True), NOTE,
        )
        self.assertEqual(
            audit_note_content(NOTE, summarizer=OnlyComplete(), enabled=True),
            NOTE,
        )
        self.assertEqual(
            audit_note_content(NOTE, summarizer=NeverCalled(), enabled=False),
            NOTE,
        )

    def test_max_issues_is_respected(self):
        class Fake:
            def audit_note(self, text, timeout=300):
                return json.dumps({"issues": [{
                    "quote": "f'(1)=2",
                    "issue": "矛盾一",
                    "confidence": "high",
                }, {
                    "quote": "f'(1)=3",
                    "issue": "矛盾二",
                    "confidence": "high",
                }]}, ensure_ascii=False), "fake/audit"

        out = audit_note_content(
            NOTE, summarizer=Fake(), enabled=True, max_issues=1,
        )
        section = out.split("### 待核对", 1)[1]
        self.assertEqual(section.count("- **位置**"), 1)
        self.assertIn("矛盾一", section)
        self.assertNotIn("矛盾二", section)


class CourseNoteAuditIntegrationTests(unittest.TestCase):
    def test_course_note_generation_appends_audit_section(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Database(os.path.join(tmp.name, "icourse.db"))
        self.addCleanup(db.conn.close)
        db.upsert_course("101", "测试课程", "王老师")
        db.insert_lecture("1", "101", "2026-09-08第4-5节", "2026-09-08")
        db.update_summary("1", "摘要", "fake/model")
        db.update_review("1", "### 复习\n要点", "fake/review")

        body = "### 总复习\n极限 $x^2$ 的导数是 $2x$，后文又写导数是 $3x$。"

        class Fake:
            def __init__(self):
                self.audit_calls = 0

            def complete(self, system_prompt, user_prompt, timeout=180,
                         temperature=None):
                if system_prompt != COURSE_REVIEW_SYSTEM_PROMPT:
                    raise AssertionError(system_prompt[:80])
                return body, "fake/final"

            def audit_note(self, text, timeout=300):
                self.audit_calls += 1
                return json.dumps({"issues": [{
                    "location": "总复习",
                    "quote": "后文又写导数是 $3x$",
                    "issue": "同一函数导数前后不一致",
                    "evidence": "$x^2$ 的导数应为 $2x$",
                    "confidence": "high",
                }]}, ensure_ascii=False), "fake/audit"

        fake = Fake()
        gen = CourseNoteGenerator(fake, chunk_chars=4000,
                                  final_input_chars=4000, timeout=30)
        outcome = gen.generate(db, "101")
        self.assertEqual(outcome.status, "generated")
        self.assertEqual(fake.audit_calls, 1)
        content = db.get_course_note("101")["content"]
        self.assertTrue(content.startswith(body))
        self.assertIn("### 待核对", content)
        self.assertIn("同一函数导数前后不一致", content)


if __name__ == "__main__":
    unittest.main()
