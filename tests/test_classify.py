import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.classify import classify_file, load_rules

ROOT = os.path.join(os.path.dirname(__file__), "..")
CATEGORIES = load_rules(os.path.join(ROOT, "rules.yaml"))


def f(name, mime):
    return {"name": name, "mimeType": mime}


class TestClassify(unittest.TestCase):
    def test_photo_by_mime(self):
        self.assertEqual(classify_file(f("a.jpg", "image/jpeg"), CATEGORIES), "01_Photos_Images")

    def test_google_doc_native(self):
        self.assertEqual(
            classify_file(f("CV", "application/vnd.google-apps.document"), CATEGORIES),
            "Google_Docs",
        )

    def test_csv_is_spreadsheet_not_document(self):
        self.assertEqual(classify_file(f("data.csv", "text/csv"), CATEGORIES), "05_Spreadsheets")

    def test_python_code(self):
        self.assertEqual(classify_file(f("script.py", "text/x-python"), CATEGORIES), "08_Code_Data")

    def test_pdf_document(self):
        self.assertEqual(classify_file(f("report.pdf", "application/pdf"), CATEGORIES), "04_Documents_PDFs")

    def test_folder(self):
        self.assertEqual(
            classify_file(f("Photos", "application/vnd.google-apps.folder"), CATEGORIES), "Folder"
        )

    def test_unknown_fallback(self):
        self.assertEqual(
            classify_file(f("mystery.xyz", "application/octet-stream"), CATEGORIES),
            "10_Other_Unsorted",
        )


if __name__ == "__main__":
    unittest.main()
