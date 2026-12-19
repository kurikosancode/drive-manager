import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.auth import FULL_SCOPE, READONLY_SCOPE, granted_scopes, needs_new_flow


class TestAuthScopes(unittest.TestCase):
    def test_readonly_token_does_not_cover_full(self):
        # Regression: has_scopes() on a Credentials object built with the
        # requested scopes reports them present even if only readonly
        # was granted in token.json.
        granted = {READONLY_SCOPE}
        self.assertTrue(needs_new_flow([FULL_SCOPE], granted, valid=True))
        self.assertFalse(needs_new_flow([READONLY_SCOPE], granted, valid=True))

    def test_full_token_covers_both(self):
        granted = {READONLY_SCOPE, FULL_SCOPE}
        self.assertFalse(needs_new_flow([FULL_SCOPE], granted, valid=True))

    def test_full_scope_satisfies_readonly_request(self):
        self.assertFalse(needs_new_flow([READONLY_SCOPE], {FULL_SCOPE}, valid=True))

    def test_invalid_token_needs_flow(self):
        self.assertTrue(needs_new_flow([READONLY_SCOPE], {READONLY_SCOPE}, valid=False))

    def test_granted_scopes_reads_token_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "token.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"scopes": [READONLY_SCOPE], "token": "secret-not-printed"}, f)
            self.assertEqual(granted_scopes(path), {READONLY_SCOPE})
            self.assertEqual(granted_scopes(os.path.join(td, "missing.json")), set())


if __name__ == "__main__":
    unittest.main()
