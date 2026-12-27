import tempfile
import unittest
from pathlib import Path
from batch_v6 import canonical, database, add, mark, counts, next_item

class BatchV6Tests(unittest.TestCase):
    def test_canonical_rejects_external(self):
        self.assertIsNone(canonical("https://example.com/reading/123"))
        self.assertIsNone(canonical("http://youpass.vn/reading/123"))
        self.assertEqual(canonical("https://e-learning.youpass.vn/reading/123#answer"),
                         "https://e-learning.youpass.vn/reading/123")

    def test_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database(Path(tmp) / "progress.sqlite3")
            add(db, "https://e-learning.youpass.vn/reading/123", "exercise")
            self.assertIsNotNone(next_item(db, "exercise", 3))
            mark(db, "https://e-learning.youpass.vn/reading/123", "done")
            self.assertIsNone(next_item(db, "exercise", 3))
            self.assertEqual(counts(db)["exercise:done"], 1)
            db.close()

if __name__ == "__main__":
    unittest.main()
