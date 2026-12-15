import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from email import policy
from email.parser import Parser
from unittest.mock import patch

from src.ai.course_note import (
    COURSE_REVIEW_MERGE_SYSTEM_PROMPT,
    COURSE_REVIEW_MAP_SYSTEM_PROMPT,
    COURSE_REVIEW_SYSTEM_PROMPT,
    CourseNoteGenerator,
    _lecture_sort_key,
    _pack_parts,
    compute_source_hash,
    split_lecture_blocks,
)
from src.ai.review import (
    REVIEW_SYSTEM_PROMPT,
    ReviewGenerator,
    review_target_chars,
)
from src.api.emailer import Emailer
from src.data import crypto_box, sharder
from src.data.database import Database
from scripts import export_course
from scripts import merge_db as merge_db_mod


def _make_db(path):
    db = Database(path)
    db.upsert_course("101", "测试课程", "王老师")
    return db


def _add_lecture(db, sub_id, sub_title, date, summary):
    db.insert_lecture(str(sub_id), "101", sub_title, date)
    db.update_summary(str(sub_id), summary, "fake/model")


class _FakeSummarizer:
    """Minimal stand-in for Summarizer.complete()."""

    def __init__(self, final_text="### 总复习\n最终笔记内容",
                 part_len=1500):
        self.calls = []
        self.final_text = final_text
        self.part_len = part_len

    def complete(self, system_prompt, user_prompt, timeout=180,
                 temperature=None):
        self.calls.append((system_prompt, user_prompt))
        if system_prompt == REVIEW_SYSTEM_PROMPT:
            summary = user_prompt.split("\n\n", 1)[-1].strip()
            return "- 复习要点：" + summary, "fake/review"
        if system_prompt == COURSE_REVIEW_SYSTEM_PROMPT:
            return "```markdown\n" + self.final_text + "\n```", "fake/final"
        if system_prompt == COURSE_REVIEW_MAP_SYSTEM_PROMPT.replace(
                "{course_title}", "测试课程"):
            return "批次要点\n" + "甲" * self.part_len, "fake/map"
        if system_prompt == COURSE_REVIEW_MERGE_SYSTEM_PROMPT.replace(
                "{course_title}", "测试课程"):
            return "合并要点\n" + "乙" * self.part_len, "fake/merge"
        raise AssertionError("unexpected system prompt: " + system_prompt[:80])


class CourseNoteHelperTests(unittest.TestCase):
    def test_source_hash_is_stable_and_changes_with_content(self):
        lectures = [
            {"sub_id": "1", "review": "第一讲复习"},
            {"sub_id": "2", "review": "第二讲复习"},
        ]
        h1 = compute_source_hash(lectures)
        h2 = compute_source_hash(list(lectures))
        self.assertEqual(h1, h2)
        changed = [
            {"sub_id": "1", "review": "第一讲复习"},
            {"sub_id": "2", "review": "第二讲复习（修订）"},
        ]
        self.assertNotEqual(h1, compute_source_hash(changed))
        reordered = list(reversed(lectures))
        self.assertNotEqual(h1, compute_source_hash(reordered))

    def test_lecture_sort_is_chronological_with_period_tiebreak(self):
        lectures = [
            {"sub_id": "9", "sub_title": "2026-09-29第4-5节", "date": ""},
            {"sub_id": "3", "sub_title": "2026-09-08第11-12节", "date": ""},
            {"sub_id": "2", "sub_title": "2026-09-08第4-5节", "date": ""},
            {"sub_id": "7", "sub_title": "无日期", "date": ""},
        ]
        ordered = [l["sub_id"] for l in sorted(lectures, key=_lecture_sort_key)]
        self.assertEqual(ordered, ["2", "3", "9", "7"])

    def test_split_lecture_blocks_respects_budget_and_keeps_order(self):
        blocks = ["a" * 120, "b" * 120, "c" * 50, "d" * 500]
        chunks = split_lecture_blocks(blocks, 260)
        self.assertEqual(chunks, [["a" * 120, "b" * 120], ["c" * 50], ["d" * 500]])
        self.assertEqual([x for c in chunks for x in c], blocks)

    def test_pack_parts_always_makes_progress(self):
        parts = ["a" * 1500, "b" * 1500, "c" * 1500]
        batches = _pack_parts(parts, 2000)
        self.assertLess(len(batches), len(parts))
        self.assertEqual(sum(batches, []), parts)


class CourseNoteGeneratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "icourse.db")
        self.db = _make_db(self.db_path)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_single_shot_generation_persists_and_skips_when_unchanged(self):
        _add_lecture(self.db, "1", "2026-09-08第4-5节", "2026-09-08", "第一讲摘要")
        _add_lecture(self.db, "2", "2026-09-15第4-5节", "2026-09-15", "第二讲摘要")
        fake = _FakeSummarizer(final_text="### 课程知识全景\n总笔记正文")
        gen = CourseNoteGenerator(fake, chunk_chars=4000,
                                  final_input_chars=4000, timeout=30)

        outcome = gen.generate(self.db, "101")
        self.assertEqual(outcome.status, "generated")
        # 2 review-outline calls (backfilled from summaries) + 1 final call.
        self.assertEqual(len(fake.calls), 3)
        review_calls = [c for c in fake.calls if c[0] == REVIEW_SYSTEM_PROMPT]
        self.assertEqual(len(review_calls), 2)
        for _, user_prompt in review_calls:
            self.assertIn("字的考前复习提纲", user_prompt)
        self.assertEqual(self.db.get_lecture("1")["review"],
                         "- 复习要点：第一讲摘要")
        self.assertEqual(self.db.get_lecture("1")["review_model"], "fake/review")

        final_calls = [c for c in fake.calls
                       if c[0] == COURSE_REVIEW_SYSTEM_PROMPT]
        self.assertEqual(len(final_calls), 1)
        system_prompt, user_prompt = final_calls[0]
        self.assertEqual(system_prompt, COURSE_REVIEW_SYSTEM_PROMPT)
        self.assertIn("第一讲摘要", user_prompt)
        self.assertIn("第二讲摘要", user_prompt)
        self.assertIn("输出篇幅严格控制在约", user_prompt)
        note = self.db.get_course_note("101")
        self.assertEqual(note["content"], "### 课程知识全景\n总笔记正文")  # fence stripped
        self.assertEqual(note["lecture_count"], 2)
        self.assertEqual(note["model"], "fake/final")
        self.assertIsNone(note["emailed_at"])

        # Unchanged reviews -> no LLM call.
        outcome2 = gen.generate(self.db, "101")
        self.assertEqual(outcome2.status, "unchanged")
        self.assertEqual(len(fake.calls), 3)

        # Changed summary clears its review -> one review call + final call.
        self.db.update_summary("2", "第二讲摘要（修订）", "fake/model")
        self.assertIsNone(self.db.get_lecture("2")["review"])
        outcome3 = gen.generate(self.db, "101")
        self.assertEqual(outcome3.status, "generated")
        self.assertEqual(len(fake.calls), 5)
        self.assertIn("第二讲摘要（修订）", fake.calls[-1][1])

        # Force regenerates even when unchanged (final call only).
        outcome4 = gen.generate(self.db, "101", force=True)
        self.assertEqual(outcome4.status, "generated")
        self.assertEqual(len(fake.calls), 6)

    def test_no_summaries_returns_empty(self):
        gen = CourseNoteGenerator(_FakeSummarizer(), chunk_chars=4000,
                                  final_input_chars=4000)
        self.assertEqual(gen.generate(self.db, "101").status, "empty")
        self.assertIsNone(self.db.get_course_note("101"))

    def test_chunked_map_reduce_runs_map_merge_and_final(self):
        for i in range(1, 5):
            _add_lecture(self.db, str(i), f"2026-09-0{i}第4-5节",
                         f"2026-09-0{i}", ("讲" * 2400) + str(i))
        fake = _FakeSummarizer(part_len=1500)
        gen = CourseNoteGenerator(fake, chunk_chars=4000,
                                  final_input_chars=4000, timeout=30)
        outcome = gen.generate(self.db, "101")
        self.assertEqual(outcome.status, "generated")

        map_prompt = COURSE_REVIEW_MAP_SYSTEM_PROMPT.replace(
            "{course_title}", "测试课程")
        merge_prompt = COURSE_REVIEW_MERGE_SYSTEM_PROMPT.replace(
            "{course_title}", "测试课程")
        prompts = [s for s, _ in fake.calls]
        # 4 review backfill calls + 4 map calls + 2 merge calls + 1 final call.
        self.assertEqual(prompts.count(REVIEW_SYSTEM_PROMPT), 4)
        self.assertEqual(prompts.count(map_prompt), 4)
        self.assertEqual(prompts.count(merge_prompt), 2)
        self.assertEqual(prompts.count(COURSE_REVIEW_SYSTEM_PROMPT), 1)
        self.assertEqual(len(fake.calls), 11)
        for system_prompt, user_prompt in fake.calls:
            if system_prompt != REVIEW_SYSTEM_PROMPT:
                self.assertIn("输出篇幅", user_prompt)
        note = self.db.get_course_note("101")
        self.assertEqual(note["lecture_count"], 4)
        self.assertIn("fake/final", note["model"])

    def test_truncated_response_is_retried_with_tighter_length_prompt(self):
        _add_lecture(self.db, "1", "2026-09-08第4-5节", "2026-09-08", "第一讲摘要")
        self.db.update_review("1", "### 复习\n第一讲要点", "fake/review")

        class TruncatingSummarizer:
            def __init__(self):
                self.calls = []
                self.failed_once = False

            def complete(self, system_prompt, user_prompt, timeout=180,
                         temperature=None):
                self.calls.append(system_prompt)
                if not self.failed_once:
                    self.failed_once = True
                    raise RuntimeError(
                        "All LLM models failed:\n"
                        "deepseek/test-model: API response was truncated "
                        "(finish_reason=length)"
                    )
                return "### 总复习\n缩短后的总笔记", "fake/model"

        fake = TruncatingSummarizer()
        gen = CourseNoteGenerator(fake, chunk_chars=4000,
                                  final_input_chars=4000, timeout=30)
        outcome = gen.generate(self.db, "101")
        self.assertEqual(outcome.status, "generated")
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("上一次输出因超过模型最大长度被截断", fake.calls[1])
        self.assertIn("缩短后的总笔记",
                      self.db.get_course_note("101")["content"])

    def test_unsent_notes_flow_and_delete(self):
        _add_lecture(self.db, "1", "2026-09-08第4-5节", "2026-09-08", "摘要")
        gen = CourseNoteGenerator(_FakeSummarizer(), chunk_chars=4000,
                                  final_input_chars=4000)
        gen.generate(self.db, "101")
        unsent = self.db.get_unsent_course_notes()
        self.assertEqual(len(unsent), 1)
        self.assertEqual(unsent[0]["course_title"], "测试课程")
        self.db.mark_course_notes_emailed(["101"])
        self.assertEqual(self.db.get_unsent_course_notes(), [])
        self.db.delete_course_note("101")
        self.assertIsNone(self.db.get_course_note("101"))


class ReviewGeneratorTests(unittest.TestCase):
    def test_target_is_one_fifth_of_summary_with_minimum(self):
        self.assertEqual(review_target_chars(""), 0)
        self.assertEqual(review_target_chars("字" * 500), 300)
        self.assertEqual(review_target_chars("字" * 5000), 1000)
        self.assertEqual(review_target_chars("字" * 8000), 1600)

    def test_generate_uses_target_and_strips_code_fence(self):
        class Fake:
            def __init__(self):
                self.calls = []

            def complete(self, system_prompt, user_prompt, timeout=180,
                         temperature=None):
                self.calls.append((system_prompt, user_prompt))
                return "```markdown\n### 复习\n- 要点\n```", "fake/model"

        fake = Fake()
        gen = ReviewGenerator(fake, timeout=30)
        review, model = gen.generate("字" * 5000)
        self.assertEqual(review, "### 复习\n- 要点")
        self.assertEqual(model, "fake/model")
        system_prompt, user_prompt = fake.calls[0]
        self.assertEqual(system_prompt, REVIEW_SYSTEM_PROMPT)
        self.assertIn("约 1000 字的考前复习提纲", user_prompt)
        self.assertIn("不要超过 1000 字", user_prompt)

    def test_empty_summary_raises(self):
        gen = ReviewGenerator(_FakeSummarizer(), timeout=30)
        with self.assertRaises(ValueError):
            gen.generate("   ")


class CourseNoteStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "src.db")
        self.db = _make_db(self.db_path)
        _add_lecture(self.db, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        self.db.update_review("1", "### 复习提纲\n重点内容", "fake/review")
        self.db.upsert_course_note(
            "101", "### 总笔记\n内容", "fake/model",
            "2026-10-01T12:00:00", 1, "hash-1",
        )
        self.db.conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_shard_roundtrip_preserves_course_notes(self):
        out_dir = os.path.join(self.tmp.name, "sharded")
        password = "test-password"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUBSCRIBED_COURSE_IDS", None)
            index = sharder.shard_database(self.db_path, out_dir, password)

        reassembled = os.path.join(self.tmp.name, "reassembled.db")
        loaded = sharder.load_index(
            os.path.join(out_dir, sharder.INDEX_FILENAME), password,
        )
        sharder.reassemble_database(loaded, os.path.join(out_dir, "shards"),
                                    reassembled, password)
        conn = sqlite3.connect(reassembled)
        row = conn.execute(
            "SELECT content, model, lecture_count, source_hash "
            "FROM course_notes WHERE course_id = '101'"
        ).fetchone()
        lecture_row = conn.execute(
            "SELECT review, review_model, review_at FROM lectures "
            "WHERE sub_id = '1'"
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("### 总笔记\n内容", "fake/model", 1, "hash-1"))
        self.assertEqual(lecture_row[0], "### 复习提纲\n重点内容")
        self.assertEqual(lecture_row[1], "fake/review")
        self.assertIsNotNone(lecture_row[2])
        self.assertGreaterEqual(len(index["shards"]), 2)

    def test_reassemble_tolerates_old_shards_without_course_notes_table(self):
        out_dir = os.path.join(self.tmp.name, "sharded2")
        password = "test-password"
        os.environ.pop("SUBSCRIBED_COURSE_IDS", None)
        sharder.shard_database(self.db_path, out_dir, password)
        shards_dir = os.path.join(out_dir, "shards")
        meta_path = os.path.join(shards_dir, sharder.META_SHARD_NAME)

        # Simulate a pre-feature meta shard: decrypt, drop the new table.
        with open(meta_path, "rb") as f:
            blob = f.read()
        raw = gzip.decompress(crypto_box.decrypt(blob, password))
        tmp_db = os.path.join(self.tmp.name, "meta_old.db")
        with open(tmp_db, "wb") as f:
            f.write(raw)
        conn = sqlite3.connect(tmp_db)
        conn.execute("DROP TABLE course_notes")
        conn.commit()
        conn.close()
        with open(tmp_db, "rb") as f:
            raw = f.read()
        enc = crypto_box.encrypt(
            gzip.compress(raw, compresslevel=9, mtime=0), password,
            deterministic=True,
        )
        with open(meta_path, "wb") as f:
            f.write(enc)

        reassembled = os.path.join(self.tmp.name, "reassembled2.db")
        loaded = sharder.load_index(
            os.path.join(out_dir, sharder.INDEX_FILENAME), password,
        )
        sharder.reassemble_database(loaded, shards_dir, reassembled, password)
        conn = sqlite3.connect(reassembled)
        row = conn.execute(
            "SELECT content FROM course_notes WHERE course_id = '101'"
        ).fetchone()
        conn.close()
        self.assertEqual(row[0], "### 总笔记\n内容")

    def test_merge_db_takes_newer_note_and_its_emailed_state(self):
        remote = os.path.join(self.tmp.name, "remote.db")
        local = os.path.join(self.tmp.name, "local.db")

        rdb = _make_db(remote)
        _add_lecture(rdb, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        rdb.upsert_course_note(
            "101", "旧笔记", "m", "2026-01-01T00:00:00", 1, "hash-old",
        )
        rdb.mark_course_notes_emailed(["101"])
        rdb.conn.close()

        ldb = _make_db(local)
        _add_lecture(ldb, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        ldb.upsert_course_note(
            "101", "新笔记", "m", "2026-02-01T00:00:00", 1, "hash-new",
        )
        ldb.conn.close()

        merge_db_mod.merge(local, remote)
        conn = sqlite3.connect(remote)
        row = conn.execute(
            "SELECT content, source_hash, emailed_at FROM course_notes "
            "WHERE course_id = '101'"
        ).fetchone()
        conn.close()
        self.assertEqual(row[0], "新笔记")
        self.assertEqual(row[1], "hash-new")
        self.assertIsNone(row[2])

        # An older local note must not overwrite a newer remote note.
        older = os.path.join(self.tmp.name, "older.db")
        odb = _make_db(older)
        _add_lecture(odb, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        odb.upsert_course_note(
            "101", "更旧笔记", "m", "2026-01-15T00:00:00", 1, "hash-older",
        )
        odb.conn.close()
        merge_db_mod.merge(older, remote)
        conn = sqlite3.connect(remote)
        row = conn.execute(
            "SELECT content FROM course_notes WHERE course_id = '101'"
        ).fetchone()
        conn.close()
        self.assertEqual(row[0], "新笔记")

    def test_merge_db_merges_lecture_review_columns(self):
        remote = os.path.join(self.tmp.name, "remote_review.db")
        local = os.path.join(self.tmp.name, "local_review.db")
        rdb = _make_db(remote)
        _add_lecture(rdb, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        rdb.conn.close()
        ldb = _make_db(local)
        _add_lecture(ldb, "1", "2026-09-08第4-5节", "2026-09-08", "摘要内容")
        ldb.update_review("1", "### 复习提纲\n合并测试", "fake/review")
        ldb.conn.close()
        merge_db_mod.merge(local, remote)
        conn = sqlite3.connect(remote)
        row = conn.execute(
            "SELECT review, review_model FROM lectures WHERE sub_id = '1'"
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("### 复习提纲\n合并测试", "fake/review"))


class CourseNoteEmailAndExportTests(unittest.TestCase):
    def test_emailer_renders_course_note_section(self):
        note = {
            "course_id": "101",
            "course_title": "测试课程",
            "content": "### 核心考点\n\n课程总笔记测试内容 $x^2$",
            "model": "fake/model",
            "generated_at": "2026-10-01T12:00:00",
            "lecture_count": 3,
        }
        # Avoid requiring the Node MathJax renderer in this test.
        with patch("src.api.emailer._render_latex_images",
                   return_value={}), \
             patch("src.api.emailer.smtplib.SMTP_SSL") as smtp:
            emailer = Emailer()
            emailer.sender = "sender@example.invalid"
            emailer.receiver = "recipient@example.invalid"
            sent = emailer.send([], course_notes=[note])
            self.assertTrue(sent)
            raw = smtp.return_value.__enter__.return_value.sendmail.call_args.args[2]

        message = Parser(policy=policy.default).parsestr(raw)
        self.assertIn("含期末复习笔记", message["Subject"])
        html = message.get_body(preferencelist=("html",)).get_content()
        plain = message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("课程总笔记测试内容", html)
        self.assertIn("课程期末复习笔记", html)
        self.assertIn("基于 3 次课整理", html)
        self.assertIn("课程总笔记测试内容", plain)
        self.assertIn("核心考点", html)

    def test_export_helpers_include_note_in_html_and_plain(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "db.sqlite")
        db = _make_db(db_path)
        _add_lecture(db, "1", "2026-09-08第4-5节", "2026-09-08", "单次课摘要")
        db.upsert_course_note(
            "101", "### 总复习要点\n课程总笔记导出内容", "fake/model",
            "2026-10-01T12:00:00", 1, "hash-1",
        )
        result = export_course._query_course_note(db, "101")
        self.assertIsNotNone(result)
        title, teacher, note = result
        self.assertEqual(title, "测试课程")

        loaded = export_course._load_export(
            db, "101", None, note_only=True, include_note=False,
        )
        self.assertEqual(loaded[2], [])
        html = export_course._build_html(
            loaded[0], loaded[1], loaded[2], note=loaded[3],
        )
        plain = export_course._build_plain(
            loaded[0], loaded[1], loaded[2], note=loaded[3],
        )
        self.assertIn("课程总笔记导出内容", html)
        self.assertIn("课程期末复习笔记", html)
        self.assertNotIn("单次课摘要", html)
        self.assertIn("课程总笔记导出内容", plain)
        self.assertNotIn("单次课摘要", plain)
        db.conn.close()

    def test_export_helpers_support_review_only_mode(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "db.sqlite")
        db = _make_db(db_path)
        _add_lecture(db, "1", "2026-09-08第4-5节", "2026-09-08", "完整课堂摘要")
        _add_lecture(db, "2", "2026-09-15第4-5节", "2026-09-15", "另一讲完整摘要")
        db.update_review("1", "### 复习\n第一讲重点提纲", "fake/review")
        db.update_review("2", "### 复习\n第二讲重点提纲", "fake/review")

        loaded = export_course._load_export(
            db, "101", ["1"], note_only=False, include_note=False,
            review_only=True,
        )
        self.assertIsNotNone(loaded)
        title, teacher, lectures, note = loaded
        self.assertEqual(len(lectures), 1)
        self.assertEqual(lectures[0]["summary"], "### 复习\n第一讲重点提纲")
        html = export_course._build_html(title, teacher, lectures, note=note)
        plain = export_course._build_plain(title, teacher, lectures, note=note)
        self.assertIn("第一讲重点提纲", html)
        self.assertNotIn("完整课堂摘要", html)
        self.assertNotIn("第二讲重点提纲", html)
        self.assertIn("第一讲重点提纲", plain)
        db.conn.close()


class CourseNoteMainFlowTests(unittest.TestCase):
    @staticmethod
    def _import_main_with_stubs():
        import importlib
        import sys
        import types
        stubs = {}
        if "src.pipeline.lecture_runner" not in sys.modules:
            mod = types.ModuleType("src.pipeline.lecture_runner")
            mod.LectureRunner = type("LectureRunner", (), {})
            stubs["src.pipeline.lecture_runner"] = mod
        if "src.ai.transcriber" not in sys.modules:
            mod = types.ModuleType("src.ai.transcriber")
            mod.Transcriber = type("Transcriber", (), {})
            mod.IncompleteAudioError = type("IncompleteAudioError", (RuntimeError,), {})
            mod.NoAudioStreamError = type("NoAudioStreamError", (RuntimeError,), {})
            stubs["src.ai.transcriber"] = mod
        with patch.dict(sys.modules, stubs):
            return importlib.import_module("main")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "icourse.db")
        self.db = _make_db(self.db_path)
        _add_lecture(self.db, "1", "2026-09-08第4-5节", "2026-09-08", "第一讲摘要")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_generate_and_send_email_marks_note_emailed(self):
        main_mod = self._import_main_with_stubs()
        reporter = main_mod.Reporter()
        fake = _FakeSummarizer(final_text="### 总复习\n主流程总笔记")
        notes = main_mod._generate_course_notes(
            self.db, fake, reporter, ["101"],
        )
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["course_title"], "测试课程")
        self.assertEqual(notes[0]["course_id"], "101")

        sent = {}

        class FakeEmailer:
            def send(self, items, course_notes=None):
                sent["items"] = items
                sent["notes"] = course_notes
                return True

        main_mod._send_email(FakeEmailer(), self.db, reporter, [], notes)
        self.assertEqual(len(sent["notes"]), 1)
        self.assertIn("主流程总笔记", sent["notes"][0]["content"])
        self.assertEqual(self.db.get_unsent_course_notes(), [])
        note = self.db.get_course_note("101")
        self.assertIsNotNone(note["emailed_at"])

    def test_unsent_note_is_recovered_on_next_email(self):
        main_mod = self._import_main_with_stubs()
        reporter = main_mod.Reporter()
        self.db.upsert_course_note(
            "101", "### 总复习\n未发送的总笔记", "m",
            "2026-10-01T12:00:00", 1, "hash-1",
        )
        sent = {}

        class FakeEmailer:
            def send(self, items, course_notes=None):
                sent["items"] = items
                sent["notes"] = course_notes
                return True

        main_mod._send_email(FakeEmailer(), self.db, reporter, [], [])
        self.assertEqual(len(sent["notes"]), 1)
        self.assertEqual(sent["notes"][0]["course_id"], "101")
        self.assertEqual(len(self.db.get_unsent_course_notes()), 0)


if __name__ == "__main__":
    unittest.main()
