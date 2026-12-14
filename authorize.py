"""Interactive local setup, separate from the MCP transport."""
import ctypes
import queue
import threading
import tkinter as tk
from tkinter import ttk

from credentials import Credentials, CredentialError, load_credentials, save_credentials
from mailbox163 import check_login, explain_error


def main():
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    root.title("163 邮箱授权  ·  Codex")
    root.resizable(False, False)
    root.option_add("*Font", ("Microsoft YaHei UI", 10))
    panel = ttk.Frame(root, padding=(26, 20))
    panel.pack()
    ttk.Label(panel, text="连接个人 163 邮箱", font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
    ttk.Label(panel, text="请在网易「设置 → POP3/SMTP/IMAP」中获取客户端授权码。\n"
              "凭据由当前 Windows 用户加密保存，无需发到聊天中。").pack(anchor="w", pady=(6, 12))
    try:
        old = load_credentials()
    except CredentialError:
        old = None
    ttk.Label(panel, text="邮箱地址（完整的 @163.com 地址）").pack(anchor="w")
    address = ttk.Entry(panel, width=49)
    address.pack(fill="x", pady=(4, 12), ipady=4)
    if old:
        address.insert(0, old.email)
    label = "客户端授权码（同一账户留空可沿用）" if old else "客户端授权码（请勿填登录密码）"
    ttk.Label(panel, text=label).pack(anchor="w")
    secret = ttk.Entry(panel, show="●", exportselection=False)
    secret.pack(fill="x", pady=(4, 14), ipady=4)
    send = tk.BooleanVar(value=bool(old and old.allow_send))
    toggle = ttk.Checkbutton(panel, text="允许发信，单封或整批均需我在本机确认", variable=send)
    toggle.pack(anchor="w")
    info = ttk.Label(panel, text="验证只检查登录和收件箱访问权限，不会发邮件。",
                     foreground="#46556a", wraplength=390)
    info.pack(anchor="w", pady=(10, 15))
    result = queue.Queue()

    def verify(account):
        try:
            check_login(account)
            save_credentials(account)
        except CredentialError as exc:
            result.put(str(exc))
        except Exception as exc:
            result.put(explain_error(exc))
        else:
            result.put(None)

    def finish():
        try:
            error = result.get_nowait()
        except queue.Empty:
            root.after(100, finish)
            return
        if error:
            info.config(text=error, foreground="#a52715")
            for widget in (address, secret, toggle, button):
                widget.configure(state="normal")
            return
        secret.configure(state="normal")
        secret.delete(0, "end")
        secret.configure(state="disabled")
        info.config(text="验证成功，已加密保存。可以关闭此窗口。", foreground="#08734a")
        button.configure(text="完成", command=root.destroy, state="normal")

    def submit():
        email = address.get().strip()
        code = secret.get().strip()
        if not code and old and old.email == email:
            code = old.code
        try:
            account = Credentials(email, code, send.get())
        except ValueError as exc:
            info.config(text=str(exc), foreground="#a52715")
            return
        for widget in (address, secret, toggle, button):
            widget.configure(state="disabled")
        info.config(text="正在通过加密连接验证，请稍等…", foreground="#245a93")
        threading.Thread(target=verify, args=(account,), daemon=True).start()
        root.after(100, finish)

    button = ttk.Button(panel, text="验证并保存", command=submit)
    button.pack(fill="x", ipady=6)
    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_width()) // 2
    y = (root.winfo_screenheight() - root.winfo_height()) // 2
    root.geometry(f"+{max(x, 0)}+{max(y, 0)}")
    root.attributes("-topmost", True)
    root.after(600, lambda: root.attributes("-topmost", False))
    (secret if old else address).focus_set()
    root.mainloop()


if __name__ == "__main__":
    main()
