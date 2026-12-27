"""Structural checks using a small synthetic exam, without copied test content."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ipt_full_tests import database, discover_catalog, validate_full_post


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


if __name__ == "__main__":
    unittest.main()
