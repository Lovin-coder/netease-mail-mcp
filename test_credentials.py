import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import credentials as store


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "private" / "account.bin"
        redirect = patch.object(store, "CREDENTIAL_PATH", self.path)
        redirect.start()
        self.addCleanup(redirect.stop)
        self.account = store.Credentials("test.account_1@163.com", "FAKEcode123456")

    def test_absent_and_roundtrip(self):
        self.assertIsNone(store.load_credentials())
        self.assertFalse(self.account.allow_send)
        store.save_credentials(self.account)
        self.assertEqual(store.load_credentials(), self.account)
        blob = self.path.read_bytes()
        for field in (self.account.email, self.account.code):
            self.assertFalse(field.encode() in blob)
            self.assertFalse(field in repr(self.account))
        new = store.Credentials("123456@163.COM", "anotherFAKE", True)
        store.save_credentials(new)
        self.assertEqual(store.load_credentials(), new)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_validate_fields(self):
        for address in (
            "", "a@126.com", "a@163.com.cn", "a.b@163.com\n", "a..b@163.com",
            "x@163.com\r\nBcc: y@163.com", "x@163.com, y@163.com", "x.@163.com",
            ".x@163.com", "x＠163.com", "x\x00@163.com", "x y@163.com", None,
        ):
            with self.assertRaises(ValueError):
                store.Credentials(address, self.account.code)
        for code in ("", " ", "x\ny", "x y", "z\x00", "x" * 257, None):
            with self.assertRaises(ValueError):
                store.Credentials(self.account.email, code)
        for flag in ("false", "true", 0, 1, None):
            with self.assertRaises(ValueError):
                store.Credentials(self.account.email, self.account.code, flag)

    def test_invalid_file_fails_closed(self):
        store.save_credentials(self.account)
        blob = self.path.read_bytes()
        bad_json_record = json.dumps({
            "email": self.account.email, "code": self.account.code, "allow_send": "false"
        }).encode()
        wrong_type = store.win32crypt.CryptProtectData(
            bad_json_record, store._DESCRIPTION, None, None, None, store._UI_FORBIDDEN
        )
        for broken in (b"", bad_json_record, blob[:-1], b"x" * 17000, wrong_type):
            self.path.write_bytes(broken)
            with self.assertRaises(store.CredentialError) as caught:
                store.load_credentials()
            self.assertFalse(self.account.code in str(caught.exception))
            self.assertFalse(self.account.email in str(caught.exception))

    def test_failed_update_preserves_previous_account(self):
        store.save_credentials(self.account)
        replacement = store.Credentials("another@163.com", "FAKEother", True)
        with patch.object(store.os, "replace", side_effect=PermissionError(replacement.code)):
            with self.assertRaises(store.CredentialError) as caught:
                store.save_credentials(replacement)
        self.assertFalse(replacement.code in str(caught.exception))
        self.assertEqual(store.load_credentials(), self.account)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
