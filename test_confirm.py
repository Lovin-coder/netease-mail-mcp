"""Offline tests with synthetic mail and withdrawn Tk windows only."""
import io
import json
import unittest
from unittest.mock import patch

import confirm_send as ui


def sample():
    return {
        "sender": "demo@example.org", "timeout": 120, "interval": 3,
        "items": [
            {"recipient": "a@example.org", "subject": "通知 A", "body": "第一封",
             "attachments": []},
            {"recipient": "b@example.org", "subject": "通知 B", "body": "第二封\n" * 300 + "完",
             "attachments": [{"filename": "资料.pdf", "path": r"D:\测试\资料.pdf",
                              "size_bytes": 12345, "sha256": "a" * 64}]},
        ]
    }


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.payload = sample()

    def make_dialog(self):
        root = ui.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        return ui.ConfirmationDialog(root, self.payload)

    def test_recipient_selection_switches_read_only_preview(self):
        dialog = self.make_dialog()
        self.assertEqual(dialog.recipients.get(0, "end"), ("a@example.org", "b@example.org"))
        self.assertIn("第一封", dialog.preview.get("1.0", "end"))
        # Tk needs a native listbox handle for events in a withdrawn window.
        dialog.recipients.winfo_id()
        dialog.recipients.selection_clear(0, "end")
        dialog.recipients.selection_set(1)
        dialog.recipients.event_generate("<<ListboxSelect>>")
        self.assertEqual(str(dialog.preview.cget("state")), "disabled")
        preview = dialog.preview.get("1.0", "end-1c")
        for expected in ("demo@example.org", "b@example.org", "通知 B", r"D:\测试\资料.pdf", "12,345 字节"):
            self.assertIn(expected, preview)
        self.assertNotIn("第一封", preview)
        self.assertTrue(preview.endswith(self.payload["items"][1]["body"]))
        self.assertIn("2 / 2", dialog.counter.cget("text"))
        self.assertIn("2 封", dialog.send.cget("text"))
        self.assertIn("自动取消", dialog.timer.cget("text"))

    def test_draft_is_clearly_distinct(self):
        self.payload.update(action="upload_draft", items=self.payload["items"][:1])
        dialog = self.make_dialog()
        self.assertIn("保存到网易草稿箱", dialog.root.title())
        self.assertEqual(dialog.send.cget("text"), "保存到网易草稿箱")
        self.assertFalse(hasattr(dialog, "recipients"))
        self.assertTrue(dialog.send.instate(["disabled"]))
        dialog.check.invoke()
        self.assertFalse(dialog.send.instate(["disabled"]))
        dialog.check.invoke()
        self.assertTrue(dialog.send.instate(["disabled"]))

    def run_dialog(self, interact):
        init = ui.ConfirmationDialog.__init__
        actions = []

        def hidden(dialog, root, payload):
            root.withdraw()
            init(dialog, root, payload)
            root.after(500, root.destroy)

            def simulate():
                interact(dialog)
                actions.append("ok")

            root.after(1, simulate)

        out = io.StringIO()
        with patch.object(ui.ConfirmationDialog, "__init__", hidden), \
                patch.object(ui.sys, "stdin", io.StringIO(json.dumps(self.payload))), \
                patch.object(ui.sys, "stdout", out):
            code = ui.main()
        self.assertEqual(actions, ["ok"])
        return code, out.getvalue()

    def test_single_and_batch_approval(self):
        def approve(dialog):
            dialog.check.invoke()
            dialog.send.invoke()

        self.assertEqual(self.run_dialog(approve), (0, "APPROVED"))
        self.payload["items"].pop()
        self.assertEqual(self.run_dialog(approve), (0, "APPROVED"))

    def test_unchecked_close_and_expiry_produce_no_output(self):
        def expired(dialog):
            dialog.check.invoke()
            dialog.deadline = 0
            dialog.send.invoke()

        def tick(dialog):
            dialog.deadline = 0
            dialog._tick()

        for interaction in (lambda d: d.approve(), lambda d: d.cancel(), expired, tick):
            self.assertEqual(self.run_dialog(interaction), (2, ""))

    def test_reject_invalid_before_opening_a_window(self):
        for override in ({"items": []}, {"timeout": 0}, {"interval": -1},
                         {"action": "upload_draft"}, {"action": "unrecognized"}):
            out = io.StringIO()
            data = json.dumps(self.payload | override)
            with patch.object(ui.sys, "stdin", io.StringIO(data)), \
                    patch.object(ui.sys, "stdout", out), patch.object(ui.tk, "Tk") as tk:
                self.assertEqual(ui.main(), 2)
                self.assertEqual(out.getvalue(), "")
                tk.assert_not_called()


if __name__ == "__main__":
    unittest.main()
