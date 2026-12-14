"""Store the local 163 account using the current Windows user's DPAPI key."""

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pywintypes
import win32crypt


CREDENTIAL_PATH = Path(os.environ["LOCALAPPDATA"]) / "CodexMail163" / "account.bin"
_UI_FORBIDDEN = 0x01  # CRYPTPROTECT_UI_FORBIDDEN. No machine-wide key.
_DESCRIPTION = "CodexMail163"
_MAX_BLOB = 16 * 1024


class CredentialError(RuntimeError):
    """An error that can be shown without disclosing the account or code."""


@dataclass(frozen=True, repr=False)
class Credentials:
    email: str
    code: str
    allow_send: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.email, str)
            or not re.fullmatch(
                r"[a-z0-9][a-z0-9._-]{0,63}@163\.com", self.email, re.ASCII | re.I
            )
            or ".." in self.email
            or ".@" in self.email
        ):
            raise ValueError("请输入完整的个人邮箱地址，后缀须为 @163.com。")
        if not isinstance(self.code, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", self.code):
            raise ValueError("请输入客户端授权码，请检查是否为空或含空格、特殊字符。")
        if type(self.allow_send) is not bool:
            raise ValueError("发信开关必须是布尔值。")


def load_credentials() -> Credentials | None:
    try:
        with CREDENTIAL_PATH.open("rb") as handle:
            blob = handle.read(_MAX_BLOB + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise CredentialError("无法读取邮箱配置，请检查当前 Windows 用户的访问权限。") from None

    try:
        if not blob or len(blob) > _MAX_BLOB:
            raise ValueError
        description, data = win32crypt.CryptUnprotectData(blob, None, None, None, _UI_FORBIDDEN)
        if description != _DESCRIPTION:
            raise ValueError
        record = json.loads(data)
        if not isinstance(record, dict) or set(record) != {"email", "code", "allow_send"}:
            raise ValueError
        return Credentials(**record)
    except (pywintypes.error, OSError, ValueError, RecursionError):
        raise CredentialError("邮箱配置已损坏或无法解密，请使用原 Windows 账户或重新授权。") from None


def save_credentials(value: Credentials) -> None:
    if not isinstance(value, Credentials):
        raise ValueError("邮箱配置格式无效。")
    data = json.dumps(
        {"email": value.email, "code": value.code, "allow_send": value.allow_send}
    ).encode("utf-8")
    temp_path = None
    try:
        blob = win32crypt.CryptProtectData(data, _DESCRIPTION, None, None, None, _UI_FORBIDDEN)
        CREDENTIAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=CREDENTIAL_PATH.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, CREDENTIAL_PATH)
        temp_path = None
    except (pywintypes.error, OSError, ValueError):
        raise CredentialError("无法加密或保存邮箱配置，请检查 Windows 账户及本地目录写入权限。") from None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass  # Only ciphertext was written. Preserve the original error.
