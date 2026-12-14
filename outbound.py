"""Drafts and confirmed deliveries. No SMTP call until the local user approves."""
import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import time
from email import policy
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

import history
import mailbox163 as mail
from credentials import CREDENTIAL_PATH, load_credentials

SETTINGS_PATH = Path(__file__).with_name("settings.json")
MAX_BYTES = 15 * 1024 * 1024


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    draft_by_default: bool = True
    max_batch: int = Field(default=5, ge=1, le=10)
    min_interval_seconds: int = Field(default=15, ge=5, le=60)
    max_per_hour: int = Field(default=10, ge=1, le=30)
    max_per_day: int = Field(default=20, ge=1, le=60)
    dedup_days: int = Field(default=7, ge=1, le=365)
    confirmation_timeout_seconds: int = Field(default=120, ge=30, le=180)


def settings():
    try:
        return Settings.model_validate_json(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise mail.MailError("请检查本机 settings.json 配置。修复前不会发送邮件。") from None


class Outgoing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    to: str
    subject: str
    body: str
    attachments: list[str] = Field(default_factory=list, max_length=10)


def attachment(path, remaining):
    """Use only absolute local files. Never resolve UNC, devices or NTFS data streams."""
    if not re.fullmatch(r"[A-Za-z]:[\\/][^:\x00-\x1f]+", path):
        raise mail.MailError("附件必须是本机文件的完整绝对路径。")
    try:
        file = Path(path).resolve(strict=True)
        if (not re.fullmatch(r"[A-Za-z]:", file.drive) or not file.is_file()
                or file.is_relative_to(CREDENTIAL_PATH.parent)
                or any(p.casefold() in {".codex", ".ssh", ".git", ".aws", ".gnupg"} for p in file.parts)
                or file.name.lower().startswith(".env") or file.suffix.lower() in {".key", ".pem", ".pfx"}):
            raise mail.MailError("请选择普通本地文件，不能附加密钥、账户或程序配置目录中的文件。")
        mail.single_line(file.name, 255)
        if file.stat().st_size > remaining:
            raise mail.MailError("单封邮件的附件总大小不能超过 15 MiB。")
        with file.open("rb") as handle:
            data = handle.read(remaining + 1)
        if len(data) > remaining:
            raise mail.MailError("单封邮件的附件总大小不能超过 15 MiB。")
        return {"filename": file.name, "path": str(file), "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}, data
    except (OSError, RuntimeError):
        raise mail.MailError("附件不存在或无法读取，请检查本机路径。") from None


def prepare(account, rows, config):
    if not 1 <= len(rows) <= config.max_batch:
        raise mail.MailError(f"单批请提供 1 至 {config.max_batch} 封邮件。")
    items, recipients = [], set()
    for row in rows:
        body = row.body.replace("\r\n", "\n")
        mail.build_message(account, row.to, row.subject, body, draft=True)
        if row.to.casefold() in recipients:
            raise mail.MailError("名单中有重复的收件地址，请核对后重新创建草稿。")
        recipients.add(row.to.casefold())
        attachments, remaining = [], MAX_BYTES
        for path in row.attachments:
            meta, _ = attachment(path, remaining)
            if meta in attachments:
                raise mail.MailError("同一封邮件中存在重复附件。")
            attachments.append(meta)
            remaining -= meta["size_bytes"]
        items.append({"recipient": row.to, "subject": row.subject, "body": body,
                      "attachments": attachments})
    return items


def materialize(account, item, *, draft=False):
    msg = mail.build_message(account, item["recipient"], item["subject"], item["body"], draft=draft)
    remaining = MAX_BYTES
    for expected in item["attachments"]:
        meta, data = attachment(expected["path"], remaining)
        if expected != meta:
            raise mail.MailError("附件自建稿后已改变。请重新生成并核对草稿。")
        remaining -= meta["size_bytes"]
        mime = mimetypes.guess_type(meta["filename"])[0] or "application/octet-stream"
        major, minor = mime.split("/", 1)
        msg.add_attachment(data, maintype=major, subtype=minor, filename=meta["filename"])
    return msg


def confirm_locally(account, items, config, action="send"):
    payload = json.dumps({"sender": account.email, "items": items, "action": action,
                          "interval": config.min_interval_seconds,
                          "timeout": config.confirmation_timeout_seconds})
    try:
        result = subprocess.run(
            [sys.executable, "-E", "-s", "-X", "utf8", str(Path(__file__).with_name("confirm_send.py"))],
            input=payload.encode("ascii"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=config.confirmation_timeout_seconds + 5, creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        return result.returncode == 0 and result.stdout == b"APPROVED"
    except (OSError, subprocess.SubprocessError):
        return False


def upload_draft(account, item):
    msg = materialize(account, item, draft=True)
    with mail.imap_session(account) as client:
        folders = client.list_folders()
        target = next((name for flags, _, name in folders
                       if b"\\drafts" in [flag.lower() for flag in flags]), None)
        if not target:
            target = next((name for _, _, name in folders
                           if name.lower() in {"drafts", "草稿箱", "草稿"}), None)
        if not target:
            raise mail.MailError("未能识别网易草稿箱，草稿仍保存在本机。")
        try:
            client.append(target, msg.as_bytes(policy=policy.SMTP), flags=(b"\\Draft",))
        except Exception:
            raise mail.MailError("网易草稿箱写入未确认，请先在网页端核对，勿重复上传。") from None


def ensure_current(account, config):
    if load_credentials() != account or settings() != config:
        raise mail.MailError("账户或发送设置已变化，已停止后续操作。")


def dispatch(account, rows, draft_id="", confirm_send=None, *, batch=False, upload=False,
             interval_seconds=None, max_batch=None):
    baseline = settings()
    if upload and batch:
        raise mail.MailError("网易草稿箱仅支持单封保存。")
    if interval_seconds is not None and not baseline.min_interval_seconds <= interval_seconds <= 60:
        raise mail.MailError(f"单次间隔需在 {baseline.min_interval_seconds} 至 60 秒之间。")
    if max_batch is not None and not 1 <= max_batch <= baseline.max_batch:
        raise mail.MailError(f"本次上限只能设为 1 至 {baseline.max_batch} 封。")
    config = baseline.model_copy(update={
        "min_interval_seconds": interval_seconds or baseline.min_interval_seconds,
        "max_batch": max_batch or baseline.max_batch,
    })
    if draft_id:
        if rows:
            raise mail.MailError("使用 draft_id 时请留空其余邮件内容，避免发送与预览不符的版本。")
        items = history.load_draft(account, draft_id)
    else:
        items = prepare(account, rows, config)
        draft_id = history.save_draft(account, items)
    if not 1 <= len(items) <= config.max_batch or (not batch and len(items) != 1):
        raise mail.MailError("草稿邮件数量与工具或当前批次上限不符。")
    base = {"draft_id": draft_id, "count": len(items), "sent_count": 0}
    if batch:
        base.update(interval_seconds=config.min_interval_seconds, max_batch=config.max_batch)
    request_send = confirm_send if confirm_send is not None else not config.draft_by_default
    if not upload and not request_send:
        return {**base, "ok": True, "status": "draft", "storage": "local",
                "recipients": [m["recipient"] for m in items],
                "next": "已保存本地草稿。用户明确要求发送后，使用 draft_id 和 confirm_send=true 请求本机确认。"}
    if not upload and not account.allow_send:
        return {**base, "ok": False, "status": "draft", "error": "已保存本地草稿，发信开关关闭。"}
    try:
        if not confirm_locally(account, items, config, "upload_draft" if upload else "send"):
            return {**base, "ok": False, "status": "cancelled", "error": "未确认，草稿留在本机。"}
        ensure_current(account, baseline)
        if upload:
            upload_draft(account, items[0])
            return {**base, "ok": True, "status": "draft", "storage": "local_and_163"}
        ids = history.reserve_batch(account, draft_id, items,
                                    min_interval_seconds=config.min_interval_seconds,
                                    max_per_hour=config.max_per_hour, max_per_day=config.max_per_day,
                                    dedup_days=config.dedup_days)
    except mail.MailError as exc:
        return {**base, "ok": False, "status": "stopped", "error": str(exc)}
    return {**base, **deliver(account, items, ids, config, baseline)}


def deliver(account, items, ids, config, baseline):
    results = []
    for i, (item, record_id) in enumerate(zip(items, ids, strict=True)):
        entry = {"id": record_id, "recipient": item["recipient"]}
        try:
            if i:
                time.sleep(config.min_interval_seconds)
            ensure_current(account, baseline)
            msg = materialize(account, item)
            history.mark_started(account, record_id, str(msg["Message-ID"]))
            mail.send_confirmed(account, msg)
        except Exception as exc:
            status = "unknown" if isinstance(exc, mail.DeliveryUnknown) else "failed"
            history.finish(account, record_id, status)
            results.append({**entry, "status": status, "error": mail.explain_error(exc)})
            for remaining in ids[i+1:]:
                history.finish(account, remaining, "cancelled")
            break
        try:
            history.finish(account, record_id, "sent")
        except Exception:
            results.append({**entry, "status": "unknown", "error": "SMTP 已接受，记录未更新。禁止重发。"})
            break
        results.append({**entry, "status": "sent"})
    count = sum(row["status"] == "sent" for row in results)
    return {"ok": count == len(items), "status": "sent" if count == len(items) else "stopped",
            "sent_count": count, "skipped_count": len(items) - len(results), "results": results}
