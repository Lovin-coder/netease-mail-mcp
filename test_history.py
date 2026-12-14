"""All tests redirect SQLite to a temporary folder. No SMTP or real credentials."""
import datetime as dt
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import history as h
from credentials import Credentials
from mailbox163 import MailError


def item(recipient="test@example.org", subject="模拟测试主题"):
    return dict(recipient=recipient, subject=subject, body="模拟正文123",
                attachments=[dict(path=r"C:\private\example.pdf", filename="example.pdf",
                                  size_bytes=42, sha256="f" * 64)])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store" / "ledger.db"
        redirect = patch.object(h, "HISTORY_PATH", self.path)
        redirect.start()
        self.addCleanup(redirect.stop)
        self.now = 1800000000
        clock = patch.object(h.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.account = Credentials("synthetic@163.com", "FAKE123code", True)
        self.other = Credentials("other@163.com", "FAKEcode", True)
        self.items = [item()]
        self.draft = h.save_draft(self.account, self.items)
        self.options = dict(min_interval_seconds=0, max_per_hour=5, max_per_day=10, dedup_days=7)

    def reserve(self, items=None, **overrides):
        draft = self.draft if items is None else h.save_draft(self.account, items)
        return h.reserve_batch(self.account, draft, self.items if items is None else items,
                               **(self.options | overrides))

    def deliver(self):
        rid = self.reserve()[0]
        h.mark_started(self.account, rid, "<unique@163.com>")
        h.finish(self.account, rid, "sent")
        return rid

    def test_protection_and_metadata(self):
        self.assertEqual(h.load_draft(self.account, self.draft), self.items)
        rotated = Credentials(self.account.email.upper(), "rotated", True)
        self.assertEqual(h.load_draft(rotated, self.draft), self.items)
        rid = self.deliver()
        row = h.get_history(self.account, recipient="Test@example.org", sent_only=True)[0]
        self.assertEqual(row["id"], rid)
        self.assertEqual(row["message_id"], "<unique@163.com>")
        self.assertEqual(row["attachments"], ["example.pdf"])
        self.assertNotIn("body", row)
        self.assertIsNotNone(dt.datetime.fromisoformat(row["sent_at"]).tzinfo)
        self.assertEqual(h.get_history(self.account, since=row["sent_at"]), [row])
        self.assertEqual(h.get_history(self.account, since="2035-01-01"), [])
        self.assertFalse(h.get_history(self.account, recipient="other@example.org"))
        with self.assertRaises(MailError):
            h.get_history(self.account, since="bad")
        summary = h.list_drafts(self.account)[0]
        self.assertEqual(summary["sent_count"], 1)
        self.assertNotIn("body", summary)
        self.assertEqual(summary["subjects"], [item()["subject"]])
        raw = self.path.read_bytes()
        for text in [self.account.email, self.account.code, item()["recipient"], item()["body"],
                     item()["subject"], row["message_id"], "example.pdf"]:
            self.assertFalse(text.encode() in raw)
        with self.assertRaises(MailError):
            h.save_draft(self.account, [{**item(), "attachments": [{"filename": "f", "data": "x"}]}])

    def test_account_isolation_and_preview_match(self):
        with self.assertRaises(MailError):
            h.load_draft(self.other, self.draft)
        with self.assertRaises(MailError):
            h.reserve_batch(self.account, self.draft, [item(subject="不同")], **self.options)
        rid = self.reserve()[0]
        self.assertFalse(h.list_drafts(self.other))
        self.assertFalse(h.get_history(self.other))
        with self.assertRaises(MailError):
            h.mark_started(self.other, rid, "<wrong>")
        with self.assertRaises(MailError):
            h.finish(self.other, rid, "cancelled")
        with self.assertRaises(MailError):
            h.finish(self.account, rid, "sent")
        h.finish(self.account, rid, "cancelled")
        self.assertEqual(h.get_history(self.account)[0]["status"], "cancelled")

    def test_atomic_dedup(self):
        with self.assertRaises(MailError):
            self.reserve([item(), item("TEST@example.org")])
        self.assertFalse(h.get_history(self.account))
        self.deliver()
        with self.assertRaises(MailError):
            self.reserve([item("another@example.org"), item(subject="  模拟测试主题 ")])
        self.assertEqual(len(h.get_history(self.account)), 1)
        self.now += 7 * 86400
        with self.assertRaises(MailError):
            self.reserve()
        self.assertEqual(len(self.reserve([item()])), 1)

    def test_rollover_and_throttle(self):
        self.deliver()
        fresh = [item("another@example.org")]
        with self.assertRaises(MailError):
            self.reserve(fresh, min_interval_seconds=15)
        self.now += 15
        with self.assertRaises(MailError):
            self.reserve(fresh, max_per_hour=1)
        self.now += 3600
        with self.assertRaises(MailError):
            self.reserve(fresh, max_per_hour=1, max_per_day=1)
        self.now += 86400
        self.assertTrue(self.reserve(fresh, max_per_hour=1, max_per_day=1))

    def test_reservation_race(self):
        def attempt(_):
            try:
                return self.reserve()
            except MailError:
                return None
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(attempt, range(4)))
        self.assertEqual(sum(bool(x) for x in results), 1)
        self.assertEqual(len(h.get_history(self.account)), 1)

    def test_crash_during_batch(self):
        first, second = self.reserve([item(), item("b@example.org")])
        self.now += h._LEASE - 1
        h.mark_started(self.account, first, "<example>")
        self.now += 5
        with self.assertRaises(MailError):
            self.reserve([item("c@example.org")])
        self.now += h._LEASE
        rows = {row["id"]: row for row in h.get_history(self.account)}
        self.assertEqual(rows[first]["status"], "unknown")
        self.assertEqual(rows[second]["status"], "cancelled")
        self.assertFalse(h.get_history(self.account, sent_only=True))
        with self.assertRaises(MailError):
            h.mark_started(self.account, second, "<stale>")
        with self.assertRaises(MailError):
            self.reserve()
        self.assertTrue(self.reserve([item("b@example.org")]))


if __name__ == "__main__":
    unittest.main()
