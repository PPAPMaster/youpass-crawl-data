"""Offline checks for the observed four-group, ten-question Listening shape."""
import tempfile
import unittest
from pathlib import Path

from ipt_listening import atomic_bytes, open_database, quiz_from_props


def sample():
    return {"masterData": {"viewer": {"email": "private@example.test"}},
            "testResult": {"answers": "private attempt"},
            "post": {"slug": "sample-listening", "hasAccess": True,
                     "title": "Sample", "quizFields": {
                         "skill": ["listening"], "audio": {"node": {
                             "mediaItemUrl": "https://qaezioqosgthhqxzqjyd.supabase.co/storage/v1/object/public/listening-audio/sample.mp3"}},
                         "passages": [{"title": "PART 3", "questions": [
                             {"title": "Questions 21–24", "list_of_questions": [
                                 {"correct": i, "question": str(i)} for i in range(4)],
                              "explanations": [{"content": "Speaker: ..."}]},
                             *[{"title": f"Questions {a}–{b}",
                                "list_of_options": [{"correct": True}, {"correct": False}]}
                               for a, b in [(25, 26), (27, 28), (29, 30)]]]}]}}}


class ShapeTests(unittest.TestCase):
    def test_verified_data_excludes_viewer_and_attempt(self):
        data = quiz_from_props(sample(), "sample-listening")
        self.assertEqual(data["validation"]["question_count"], 10)
        self.assertEqual(len(data["validation"]["groups_without_explanations"]), 3)
        self.assertNotIn("private@example.test", str(data))
        self.assertNotIn("private attempt", str(data))

    def test_mismatched_slug_or_invalid_audio_rejected(self):
        with self.assertRaises(ValueError):
            quiz_from_props(sample(), "different")
        altered = sample()
        altered["post"]["quizFields"]["audio"]["node"]["mediaItemUrl"] = "http://example.test/a.mp3"
        with self.assertRaises(ValueError):
            quiz_from_props(altered, "sample-listening")

    def test_queue_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            db = open_database(directory / "progress.sqlite3")
            db.execute("INSERT INTO exercises(slug,detail_url,title,listing_page) VALUES('s','/s','S',1)")
            db.commit()
            db.close()
            db = open_database(directory / "progress.sqlite3")
            self.assertEqual(db.execute("SELECT state FROM exercises WHERE slug='s'").fetchone()[0], "pending")
            db.close()
            target = directory / "nested" / "sample.json"
            atomic_bytes(target, b'{"ok":true}')
            self.assertEqual(target.read_bytes(), b'{"ok":true}')
            self.assertFalse(target.with_name("sample.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
