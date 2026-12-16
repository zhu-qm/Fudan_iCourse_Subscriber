import tempfile
import unittest

from src.data.database import Database
from src.runtime.error_policy import is_transient_error


class ErrorPolicyTests(unittest.TestCase):
    def test_http_gateway_and_ffmpeg_errors_are_transient(self):
        msg = (
            "ffmpeg exited (rc=8) before writing audio file "
            "data/audio/656353.raw.\nstderr:\n"
            "HTTP error 504 Gateway Timeout\n"
            "Error opening input files: Server returned 5XX Server Error reply"
        )
        self.assertTrue(is_transient_error("transcribe", msg))
        self.assertTrue(is_transient_error(
            "transcribe", "Only received 120s of 3600s audio (3%). "
                          "Connection may have dropped.",
        ))
        self.assertTrue(is_transient_error(
            "transcribe", "Transcription timed out after 7200s",
        ))

    def test_no_audio_stream_is_permanent(self):
        self.assertFalse(is_transient_error(
            "transcribe",
            "ffmpeg found no audio stream (video-only file).\n"
            "Output #0 does not contain any stream",
        ))

    def test_no_video_stage_is_not_transient(self):
        self.assertFalse(is_transient_error(
            "no_video", "no playable video URL",
        ))


class TransientRetryDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.db = Database(self.path)
        self.db.upsert_course("101", "测试课程", "老师")
        self.db.insert_lecture("656353", "101", "2026-09-09第3-5节", "2026-09-09")

    def tearDown(self):
        self.db.conn.close()

    def test_transient_error_does_not_consume_retry_budget(self):
        for _ in range(10):
            self.db.update_error(
                "656353", "transcribe",
                "ffmpeg exited (rc=8) before writing audio file ... "
                "HTTP error 504 Gateway Timeout",
            )
        row = self.db.get_lecture("656353")
        self.assertEqual(row["error_count"], 0)
        self.assertEqual(row["error_stage"], "transcribe")
        ids = [r["sub_id"] for r in self.db.get_unprocessed_lectures("101")]
        self.assertIn("656353", ids)

    def test_legacy_exhausted_transient_row_still_retried(self):
        self.db.update_error(
            "656353", "transcribe",
            "ffmpeg exited (rc=8) before writing audio file ... "
            "HTTP error 504 Gateway Timeout",
        )
        # Simulate a row abandoned by the old code after 3 transient failures.
        self.db.conn.execute(
            "UPDATE lectures SET error_count = 3 WHERE sub_id = '656353'"
        )
        self.db.conn.commit()
        ids = [r["sub_id"] for r in self.db.get_unprocessed_lectures("101")]
        self.assertIn("656353", ids)

    def test_permanent_failures_still_capped(self):
        for _ in range(3):
            self.db.update_error(
                "656353", "transcribe",
                "ffmpeg found no audio stream (video-only file).",
            )
        self.assertEqual(self.db.get_lecture("656353")["error_count"], 3)
        self.assertEqual(self.db.get_unprocessed_lectures("101"), [])


if __name__ == "__main__":
    unittest.main()
