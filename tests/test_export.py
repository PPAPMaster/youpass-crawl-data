import json
import tempfile
import unittest
from pathlib import Path
from export_reading import export

class ExportTests(unittest.TestCase):
    def test_merges_vocabulary_and_questions(self):
        quiz = {"id": 14069, "title": "Example", "parts": [{"id": 1, "content": "<p>Passage</p>", "vocabs": [], "question_sets": [{"questions": [{"id": 1, "correct_answer": "A", "explain": "<p>Why A</p>"}]}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "captured"
            source.mkdir()
            for i, words in enumerate(([], [{"id": 2, "value": "word"}])):
                version = json.loads(json.dumps(quiz))
                version["parts"][0]["vocabs"] = words
                (source / f"{i}.json").write_text(json.dumps({"data": {"data": version}}), encoding="utf-8")
            self.assertEqual(export(source, root / "out"), 1)
            result = json.loads((root / "out" / "reading_14069.json").read_text(encoding="utf-8"))
            self.assertEqual(result["question_count"], 1)
            self.assertEqual(len(result["parts"][0]["vocabulary"]), 1)
            self.assertTrue(result["validation"]["answers_and_explanations_complete"])

if __name__ == "__main__":
    unittest.main()
