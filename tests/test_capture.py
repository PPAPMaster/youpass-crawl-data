import unittest
from capture import allowed_response, sanitize


class CaptureTests(unittest.TestCase):
    def test_allowed(self):
        self.assertTrue(allowed_response("https://api.youpass.vn/v1/quizzes/14065", "application/json", 200))
        self.assertFalse(allowed_response("https://evil-youpass.vn/v1/quizzes/14065", "application/json", 200))
        self.assertFalse(allowed_response("https://api.youpass.vn/v1/quizzes/14065", "application/json", 403))
        self.assertFalse(allowed_response("https://api.youpass.vn/v1/quizzes/14065", "text/html", 200))

    def test_sanitize(self):
        self.assertEqual(sanitize({"token": "abc", "quiz": {"email": "x", "title": "Sloths"}}),
                         {"quiz": {"title": "Sloths"}})


if __name__ == "__main__":
    unittest.main()
