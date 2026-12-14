"""Local, one-shot approval for exactly the messages supplied on stdin."""
import ctypes
import json
import math
import sys
import time
import tkinter as tk
from tkinter import ttk


FONT = "Microsoft YaHei UI"
INK = "#172f49"
MUTED = "#52687c"
ACCENT = "#075eae"


def _valid(payload):
    if not isinstance(payload, dict):
        return False
    for key, minimum in (("timeout", 1), ("interval", 0)):
        if type(payload.get(key)) is not int or payload[key] < minimum:
            return False
    if not isinstance(payload.get("sender"), str) or not payload["sender"].strip():
        return False
    if not isinstance(payload.get("items"), list) or not payload["items"]:
        return False
    action = payload.get("action", "send")
    if action not in ("send", "upload_draft") or (action == "upload_draft" and len(payload["items"]) != 1):
        return False
    for item in payload["items"]:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(k), str) for k in ("recipient", "subject", "body")
        ):
            return False
        if not item["recipient"].strip() or not isinstance(item.get("attachments"), list):
            return False
        for file in item["attachments"]:
            if not isinstance(file, dict) or not all(
                isinstance(file.get(k), str) and file[k] for k in ("path", "filename", "sha256")
            ):
                return False
            if type(file.get("size_bytes")) is not int or file["size_bytes"] < 0:
                return False
    return True


class ConfirmationDialog:
    def __init__(self, root, payload):
        self.root = root
        self.items = payload["items"]
        self.sender = payload["sender"]
        self.deadline = time.monotonic() + payload["timeout"]
        self.approved = False
        self.reviewed = tk.BooleanVar(root, False)
        count = len(self.items)
        batch = count > 1
        draft = payload.get("action") == "upload_draft"

        operation = "保存到网易草稿箱" if draft else "确认发信"
        root.title(f"{operation}  ·  163 邮箱  ·  Codex")
        root.option_add("*Font", (FONT, 10))
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        root.bind("<Escape>", lambda _: self.cancel())
        scale = root.winfo_fpixels("1i") / 96
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        width = min(int((990 if batch else 750) * scale), int(sw * .94))
        height = min(int(695 * scale), int(sh * .84))
        root.geometry(f"{width}x{height}+{(sw - width) // 2}+{(sh - height) // 2}")
        root.minsize(min(width, int(700 * scale)), min(height, int(480 * scale)))
        panel = ttk.Frame(root, padding=(20, 16))
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)

        header = ttk.Frame(panel)
        header.grid(row=0, column=0, sticky="ew")
        title = "核对待发邮件"
        note = "确认后将立即发送。关闭窗口或按 Esc 可取消。"
        if draft:
            title = operation
            note = "将把邮件内容和附件上传到网易草稿箱，不会发给收件人。关闭窗口或按 Esc 可取消。"
        elif batch:
            title = f"核对 {count} 封独立邮件"
            note = f"选择名单中的地址可逐封预览。确认后按名单顺序单独发送，间隔 {payload['interval']} 秒。"
        ttk.Label(header, text=title, foreground=INK, font=(FONT, 15, "bold")).pack(side="left")
        self.timer = ttk.Label(header, foreground=MUTED)
        self.timer.pack(side="right")
        ttk.Label(panel, text=note, foreground=MUTED, wraplength=width - 50).grid(
            row=1, column=0, sticky="w", pady=(5, 12))

        content = ttk.Frame(panel)
        content.grid(row=2, column=0, sticky="nsew")
        content.rowconfigure(1, weight=1)
        if batch:
            content.columnconfigure(0, weight=1, uniform="panels")
            ttk.Label(content, text="全部收件人", foreground=INK,
                      font=(FONT, 10, "bold")).grid(row=0, column=0, sticky="w", pady=(0, 6))
            self._build_list(content)
        content.columnconfigure(1, weight=2, uniform="panels")
        self.counter = ttk.Label(content, foreground=INK, font=(FONT, 10, "bold"))
        self.counter.grid(row=0, column=1, sticky="w", pady=(0, 6))
        preview_frame = ttk.Frame(content)
        preview_frame.grid(row=1, column=1, sticky="nsew")
        self.preview = tk.Text(preview_frame, width=1, height=1, padx=14, pady=10, wrap="char",
                               spacing2=3, spacing3=3, bg="white", fg=INK, relief="flat",
                               highlightthickness=1, highlightbackground="#cbd6df", font=(FONT, 10))
        scrollbar = ttk.Scrollbar(preview_frame, command=self.preview.yview)
        self.preview.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.preview.pack(fill="both", expand=True)
        self.preview.tag_configure("key", foreground=MUTED, font=(FONT, 9, "bold"), spacing1=6)
        self.preview.tag_configure("recipient", foreground=ACCENT, font=(FONT, 11, "bold"))
        self.preview.tag_configure("subject", font=(FONT, 12, "bold"))
        self.preview.tag_configure("path", foreground=MUTED, font=(FONT, 9))
        self._preview(0)

        self.check = ttk.Checkbutton(panel, text="我已核对全部收件人、主题、正文和附件",
                                     variable=self.reviewed, command=self._toggle)
        self.check.grid(row=3, column=0, sticky="w", pady=(13, 10))
        actions = ttk.Frame(panel)
        actions.grid(row=4, column=0, sticky="ew")
        label = f"确认发送全部 {count} 封" if batch else "确认发送"
        if draft:
            label = operation
        self.send = ttk.Button(actions, text=label, state="disabled", command=self.approve)
        self.send.pack(side="right", ipady=4, ipadx=9)
        cancel = ttk.Button(actions, text="取消", command=self.cancel)
        cancel.pack(side="right", padx=10, ipady=4)
        cancel.focus_set()
        if batch:
            ttk.Label(actions, text="关闭窗口或按 Esc 将取消整批发送", foreground=MUTED).pack(side="left")
        root.attributes("-topmost", True)
        root.after(800, lambda: root.attributes("-topmost", False))
        self._tick()

    def _build_list(self, parent):
        frame = ttk.Frame(parent)
        frame.grid(row=1, column=0, sticky="nsew", padx=(0, 14))
        self.recipients = tk.Listbox(frame, width=1, height=1, font=(FONT, 10), fg=INK,
                                     selectbackground=ACCENT, selectforeground="white",
                                     relief="flat", highlightthickness=1, highlightbackground="#cbd6df",
                                     activestyle="none", exportselection=False, selectmode="browse")
        vertical = ttk.Scrollbar(frame, command=self.recipients.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.recipients.xview)
        self.recipients.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        self.recipients.pack(fill="both", expand=True)
        for item in self.items:
            self.recipients.insert("end", item["recipient"])
        self.recipients.selection_set(0)
        self.recipients.bind("<<ListboxSelect>>", self._select)

    def _select(self, _event):
        selection = self.recipients.curselection()
        if selection:
            self._preview(selection[0])

    def _preview(self, index):
        item = self.items[index]
        attachments = item["attachments"]
        self.counter.configure(text=f"邮件预览    {index + 1} / {len(self.items)}    ·    附件 {len(attachments)} 个")
        view = self.preview
        view.configure(state="normal")
        view.delete("1.0", "end")
        view.insert("end", "发件人　", "key", self.sender + "\n", "")
        view.insert("end", "收件人　", "key", item["recipient"] + "\n", "recipient")
        view.insert("end", "主题\n", "key", item["subject"] + "\n", "subject")
        if attachments:
            view.insert("end", "附件与本机路径\n", "key")
            for file in attachments:
                view.insert("end", f"{file['filename']}   ·   {file['size_bytes']:,} 字节\n")
                view.insert("end", file["path"] + "\n", "path")
        view.insert("end", "正文\n", "key", item["body"], "")
        view.configure(state="disabled")
        view.yview_moveto(0)

    def _toggle(self):
        self.send.configure(state="normal" if self.reviewed.get() else "disabled")

    def _tick(self):
        remaining = math.ceil(self.deadline - time.monotonic())
        if remaining <= 0:
            self.cancel()
            return
        self.timer.configure(text=f"{remaining} 秒后自动取消", foreground="#ad321e" if remaining <= 10 else MUTED)
        self.root.after(250, self._tick)

    def approve(self):
        if self.reviewed.get() and time.monotonic() < self.deadline:
            self.approved = True
        self.root.destroy()

    def cancel(self):
        self.root.destroy()


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not _valid(payload):
            return 2
        if sys.platform == "win32":
            ctypes.windll.user32.SetProcessDPIAware()
        root = tk.Tk()
        dialog = ConfirmationDialog(root, payload)
        root.mainloop()
    except (OSError, tk.TclError, ValueError, OverflowError):
        return 2
    if not dialog.approved:
        return 2
    sys.stdout.write("APPROVED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
