"""Structural checks using a small synthetic exam, without copied test content."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ipt_full_tests import (assess_completion, audit_saved, database, discover_catalog,
                            ffmpeg_executable, validate_full_post, verify_local_mp3)


def fake_post(skill="reading"):
    lengths = [13, 13, 14] if skill == "reading" else [10] * 4
    offset = 1
    passages = []
    for count in lengths:
        groups = []
        for num in range(offset, offset + count):
            groups.append({"title": f"Question {num}", "list_of_questions":
                           [{"question": "Example?", "correct": "A"}]})
        passages.append({"passage_content": "Placeholder " * 15, "questions": groups})
        offset += count
    return {"slug": "sample-test", "hasAccess": True,
            "quizFields": {"skill": [skill], "passages": passages,
                           "audio": {"node": {"mediaItemUrl":
                           "https://media.ieltspredictiontest.com/sample.mp3"}}}}


class FullTests(unittest.TestCase):
    def test_reading_and_listening(self):
        for skill, expected_parts in (("reading", 3), ("listening", 4)):
            with self.subTest(skill=skill):
                result = validate_full_post(fake_post(skill), skill, "sample-test")
                self.assertEqual(result["validation"]["parts"], expected_parts)
                self.assertEqual(result["validation"]["groups_with_missing_answers"], [])
                self.assertEqual(len(result["audio_urls"]), skill == "listening")

    def test_missing_answers_are_visible(self):
        post = fake_post()
        group = post["quizFields"]["passages"][0]["questions"][0]
        group.pop("list_of_questions")
        group["matchingQuestion"] = {"answerOptions": [{"optionText": "A"}],
                                     "matchingItems": []}
        output = validate_full_post(post, "reading", "sample-test")
        self.assertEqual(output["validation"]["groups_with_missing_answers"], [[1, 1]])

    def test_invalid_coverage(self):
        post = fake_post()
        post["quizFields"]["passages"][0]["questions"].pop()
        with self.assertRaisesRegex(ValueError, "cover 1"):
            validate_full_post(post, "reading", "sample-test")

    def test_discover_resume_without_replacing_done(self):
        with tempfile.TemporaryDirectory() as root:
            db = database(Path(root) / "queue.sqlite3")
            catalog = {"data": {"reading": [{"title": "Q3", "exams": [
                {"slug": "sample-test", "title": "Sample", "quizFields":
                 {"passages": [{}, {}, {}]}}]}]}}
            self.assertEqual(discover_catalog(db, catalog)["reading"], 1)
            db.execute("UPDATE tests SET state='done' WHERE slug='sample-test'")
            self.assertEqual(discover_catalog(db, catalog)["reading"], 0)
            self.assertEqual(db.execute("SELECT state FROM tests").fetchone()[0], "done")
            db.close()

    def test_reference_is_not_a_completed_listening_exam(self):
        with tempfile.TemporaryDirectory() as folder:
            result = validate_full_post(fake_post("listening"), "listening", "sample-test")
            self.assertEqual(assess_completion(result, Path(folder)), "partial")
            self.assertEqual(result["validation"]["audio_status"], "reference_only")
            self.assertIn("audio_reference_only", result["validation"]["completion_blockers"])

    def test_html_explanation_does_not_prove_correct_answer(self):
        post = fake_post()
        group = post["quizFields"]["passages"][0]["questions"][0]
        group.pop("list_of_questions")
        group["question"] = "Fill the blank"
        group["explanations"] = [{"content": "Explanation"}]
        result = validate_full_post(post, "reading", "sample-test")
        self.assertEqual(result["validation"]["groups_with_missing_answers"], [[1, 1]])
        self.assertEqual(result["validation"]["answer_values_in_explanations"], [[1, 1]])

    def test_audit_reclassifies_existing_done_without_recapture(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = database(root / "queue.sqlite3")
            output = root / "listening" / "sample-test.json"
            output.parent.mkdir()
            data = validate_full_post(fake_post("listening"), "listening", "sample-test")
            data["custom_field"] = "keep me"
            output.write_text(json.dumps(data))
            catalog = {"data": {"listening": [{"title": "Q3", "exams": [
                {"slug": "sample-test", "quizFields": {"passages": [{}]*4}}]}]}}
            discover_catalog(db, catalog)
            db.execute("UPDATE tests SET state='done' WHERE slug='sample-test'")
            audit_saved(db, root)
            saved = json.loads(output.read_text())
            self.assertEqual(saved["custom_field"], "keep me")
            self.assertEqual(saved["post"], data["post"])
            self.assertEqual(db.execute("SELECT state FROM tests").fetchone()[0], "partial")
            self.assertEqual(db.execute("SELECT count(*) FROM tests WHERE state IN ('done','partial')").fetchone()[0], 1)
            db.close()

    @unittest.skipUnless(ffmpeg_executable(), "ffmpeg is not installed")
    def test_local_mp3_decode_and_duration(self):
        # Silent synthetic MP3s; no third-party recordings are used.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = root / "audio"
            audio.mkdir()
            file = audio / "sample-test.mp3"
            file.write_bytes(b"This is not an MP3")
            self.assertEqual(verify_local_mp3(file, [])["status"], "invalid")
            for duration, expected in ((1, "too_short"), (1201, "local_verified")):
                subprocess.run([ffmpeg_executable(), "-nostdin", "-v", "error", "-y",
                                "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", str(duration),
                                "-c:a", "libmp3lame", "-b:a", "8k", str(file)],
                               check=True, capture_output=True, timeout=60)
                self.assertEqual(verify_local_mp3(file, [])["status"], expected)
            post = fake_post("listening")
            for n, part in enumerate(post["quizFields"]["passages"]):
                part.update(transcript="Synthetic transcript", audio_start=n*300, audio_end=(n+1)*300)
                for group in part["questions"]:
                    group["explanations"] = [{"content": "Synthetic explanation"}]
            record = validate_full_post(post, "listening", "sample-test")
            self.assertEqual(assess_completion(record, root), "done")
            file.unlink()
            self.assertEqual(assess_completion(record, root), "partial")


if __name__ == "__main__":
    unittest.main()
