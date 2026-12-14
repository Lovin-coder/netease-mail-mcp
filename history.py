"""Encrypted local drafts and a per-account SMTP reservation ledger."""
import datetime as dt
import hmac
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import pywintypes
import win32crypt

from credentials import Credentials
from mailbox163 import MailError


HISTORY_PATH = Path(os.environ["LOCALAPPDATA"]) / "CodexMail163" / "history.sqlite3"
_LEASE = 15 * 60
_UI_FORBIDDEN = 1
_LABEL = "CodexMail163.History"
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS secrets (id INTEGER PRIMARY KEY, key BLOB NOT NULL)",
    """CREATE TABLE IF NOT EXISTS drafts (
        id TEXT PRIMARY KEY, owner BLOB NOT NULL, created REAL NOT NULL, data BLOB NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS deliveries (
        id TEXT PRIMARY KEY, owner BLOB NOT NULL, draft_id TEXT NOT NULL,
        recipient BLOB NOT NULL, dedup BLOB NOT NULL, status TEXT NOT NULL,
        stamp REAL NOT NULL, data BLOB NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS recent ON deliveries(owner,stamp)",
    "CREATE INDEX IF NOT EXISTS by_draft ON deliveries(owner,draft_id)",
)


def _seal(data, entropy):
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return win32crypt.CryptProtectData(raw, _LABEL, entropy, None, None, _UI_FORBIDDEN)


def _open(blob, entropy):
    label, raw = win32crypt.CryptUnprotectData(blob, entropy, None, None, _UI_FORBIDDEN)
    if label != _LABEL:
        raise ValueError
    return json.loads(raw)


def _tag(key, text):
    return hmac.digest(key, text.strip().casefold().encode("utf-8"), "sha256")


def _iso(stamp):
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).astimezone().isoformat()


@contextmanager
def _transaction(account):
    try:
        HISTORY_PATH.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(HISTORY_PATH, timeout=8)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            for sql in _SCHEMA:
                db.execute(sql)
            # Keyed indexes avoid storing guessable mail addresses or subjects in SQLite.
            row = db.execute("SELECT key FROM secrets WHERE id=1").fetchone()
            if row:
                secret = bytes.fromhex(_open(row["key"], None))
            else:
                secret = os.urandom(32)
                db.execute("INSERT INTO secrets VALUES(1,?)", (_seal(secret.hex(), None),))
            key = _tag(secret, account.email)
            owner = _tag(key, "account")
            now = time.time()
            latest = db.execute(
                "SELECT MAX(stamp) FROM deliveries WHERE owner=?", (owner,)
            ).fetchone()[0]
            # A whole batch shares a lease, renewed on each transition. A crash
            # after starting SMTP must never make a message eligible for retry.
            if latest is not None and latest <= now - _LEASE:
                db.execute("""UPDATE deliveries SET status=
                    CASE status WHEN 'sending' THEN 'unknown' ELSE 'cancelled' END
                    WHERE owner=? AND status IN ('reserved','sending')""", (owner,))
            yield db, owner, key, now
    except (sqlite3.Error, pywintypes.error, OSError, ValueError, KeyError,
            TypeError, RecursionError, OverflowError, IndexError):
        raise MailError("本地草稿或发信记录读写失败，请检查 Windows 用户与目录权限。请先核对投递状态，勿自动重发。") from None


def save_draft(account: Credentials, items: list[dict]) -> str:
    if not isinstance(items, list) or not items:
        raise MailError("草稿不能为空。")
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"recipient", "subject", "body", "attachments"}
                or not all(isinstance(item[k], str) for k in ("recipient", "subject", "body"))
                or not isinstance(item["attachments"], list)):
            raise MailError("草稿格式无效。")
        for a in item["attachments"]:
            if (not isinstance(a, dict) or not isinstance(a.get("filename"), str)
                    or set(a) - {"path", "filename", "size_bytes", "sha256"}
                    or not all(isinstance(v, (int, str)) for v in a.values())):
                raise MailError("仅允许在草稿中存储附件元数据。")
    draft_id = uuid.uuid4().hex
    with _transaction(account) as (db, owner, _, now):
        db.execute("INSERT INTO drafts VALUES (?,?,?,?)",
                   (draft_id, owner, now, _seal(items, owner + draft_id.encode())))
    return draft_id


def _draft(db, owner, draft_id):
    row = db.execute("SELECT data FROM drafts WHERE owner=? AND id=?", (owner, draft_id)).fetchone()
    if not row:
        raise MailError("当前账户下未找到该草稿。")
    return _open(row["data"], owner + draft_id.encode())


def load_draft(account: Credentials, draft_id: str) -> list[dict]:
    with _transaction(account) as (db, owner, _, _):
        return _draft(db, owner, draft_id)


def list_drafts(account: Credentials, *, limit=20) -> list[dict]:
    if type(limit) is not int or limit < 1:
        raise MailError("请指定正整数条数。")
    with _transaction(account) as (db, owner, _, _):
        rows = db.execute("""SELECT id,created,data FROM drafts WHERE owner=?
                             ORDER BY created DESC,rowid DESC LIMIT ?""", (owner, limit))
        results = []
        for row in rows:
            items = _open(row["data"], owner + row["id"].encode())
            counts = dict(db.execute("""SELECT status,COUNT(*) FROM deliveries
                WHERE owner=? AND draft_id=? GROUP BY status""", (owner, row["id"])))
            results.append({"draft_id": row["id"], "created_at": _iso(row["created"]),
                            "recipients": [i["recipient"] for i in items],
                            "subjects": [i["subject"] for i in items],
                            "sent_count": counts.get("sent", 0),
                            "unknown_count": counts.get("unknown", 0)})
        return results


def reserve_batch(account: Credentials, draft_id: str, items: list[dict], *,
                  min_interval_seconds: int, max_per_hour: int, max_per_day: int,
                  dedup_days: int) -> list[str]:
    """Check all limits and reserve the entire draft in one SQLite transaction."""
    if not account.allow_send:
        raise MailError("发信已关闭。")
    if any(type(n) is not int or n < 0 for n in
           (min_interval_seconds, max_per_hour, max_per_day, dedup_days)):
        raise MailError("无效的发信限制。")
    with _transaction(account) as (db, owner, key, now):
        if _draft(db, owner, draft_id) != items:
            raise MailError("草稿内容发生变化，请重新预览并确认。")
        if db.execute("""SELECT 1 FROM deliveries WHERE owner=?
                         AND status IN ('reserved','sending')""", (owner,)).fetchone():
            raise MailError("该账户已有一批邮件正在处理，请稍后检查发信记录。")
        completed = "FROM deliveries WHERE owner=? AND status IN ('sent','unknown')"
        if db.execute("SELECT 1 " + completed + " AND draft_id=?", (owner, draft_id)).fetchone():
            raise MailError("该草稿已有已发送或状态不明的记录，禁止重复发送。")
        latest = db.execute("SELECT MAX(stamp) " + completed, (owner,)).fetchone()[0]
        if latest is not None and now - latest < min_interval_seconds:
            raise MailError("距上次发信时间过短，请稍后再试。")
        for seconds, cap in ((3600, max_per_hour), (86400, max_per_day)):
            count = db.execute("SELECT COUNT(*) " + completed + " AND stamp>?",
                               (owner, now - seconds)).fetchone()[0]
            if count + len(items) > cap:
                raise MailError(f"超过最近 {seconds // 3600} 小时的发信数量限制。")
        seen, ids = set(), []
        for item in items:
            recipient = _tag(key, item["recipient"])
            dedup = _tag(key, recipient.hex() + ":" + item["subject"].strip())
            if dedup in seen or (dedup_days and db.execute(
                "SELECT 1 " + completed + " AND dedup=? AND stamp>?",
                (owner, dedup, now - dedup_days * 86400)
            ).fetchone()):
                raise MailError("存在相同收件人和主题的重复邮件，整批未发送。")
            seen.add(dedup)
            record_id = uuid.uuid4().hex
            info = {"recipient": item["recipient"], "subject": item["subject"],
                    "message_id": "", "attachments": [Path(a["filename"]).name
                                                     for a in item["attachments"]]}
            db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,'reserved',?,?)",
                       (record_id, owner, draft_id, recipient, dedup, now,
                        _seal(info, owner + record_id.encode())))
            ids.append(record_id)
        return ids


def mark_started(account: Credentials, record_id: str, message_id: str) -> None:
    if not account.allow_send or not message_id:
        raise MailError("发信未启用或缺少 Message-ID。")
    with _transaction(account) as (db, owner, _, now):
        row = db.execute("""SELECT data FROM deliveries WHERE owner=? AND id=?
                          AND status='reserved'""", (owner, record_id)).fetchone()
        if not row or db.execute("SELECT 1 FROM deliveries WHERE owner=? AND status='sending'",
                                 (owner,)).fetchone():
            raise MailError("发信预占已失效或另有邮件正在投递。")
        entropy = owner + record_id.encode()
        info = _open(row["data"], entropy)
        info["message_id"] = str(message_id)
        db.execute("UPDATE deliveries SET stamp=?,status='sending',data=? WHERE owner=? AND id=?",
                   (now, _seal(info, entropy), owner, record_id))


def finish(account: Credentials, record_id: str, status: str) -> None:
    if status not in ("sent", "failed", "unknown", "cancelled"):
        raise MailError("无效的投递结果。")
    with _transaction(account) as (db, owner, _, now):
        result = db.execute("""UPDATE deliveries SET stamp=?,status=? WHERE owner=? AND id=?
                              AND (status='sending' OR (status='reserved' AND ?))""",
                            (now, status, owner, record_id, status in ("cancelled", "failed")))
        if result.rowcount != 1:
            raise MailError("投递记录状态异常，请核对发信结果，勿自动重发。")


def get_history(account: Credentials, *, recipient="", since="", limit=50, sent_only=False) -> list[dict]:
    if type(limit) is not int or limit < 1:
        raise MailError("请指定正整数条数。")
    try:
        start = dt.datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp() if since else 0
    except (ValueError, OSError, OverflowError):
        raise MailError("日期请用 YYYY-MM-DD 或 ISO 时间格式。") from None
    with _transaction(account) as (db, owner, key, _):
        query = "SELECT * FROM deliveries WHERE owner=? AND stamp>=?"
        args = [owner, start]
        if recipient:
            query += " AND recipient=?"
            args.append(_tag(key, recipient))
        if sent_only:
            query += " AND status='sent'"
        rows = db.execute(query + " ORDER BY stamp DESC,rowid DESC LIMIT ?", (*args, limit))
        return [{"id": row["id"], "draft_id": row["draft_id"], "status": row["status"],
                 "sent_at": _iso(row["stamp"]), **_open(row["data"], owner + row["id"].encode())}
                for row in rows]
