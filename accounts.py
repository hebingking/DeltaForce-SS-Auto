from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import re
from pathlib import Path

from ocr_backend import normalize
from reader import BASE_DIR


def _infer_platform(item: dict, matches: list[str]) -> str:
    raw = str(item.get("platform") or "").strip().lower()
    if raw in ("qq",):
        return "qq"
    if raw in ("wechat", "wx", "weixin", "微信"):
        return "wechat"
    text = " ".join(
        [
            str(item.get("key") or ""),
            str(item.get("label") or ""),
            *matches,
        ]
    ).lower()
    if "微信" in text or "wechat" in text or "weixin" in text:
        return "wechat"
    return "qq"


def _normalize_switch(item: dict, platform: str, wegame_account: str) -> str:
    raw = str(item.get("switch") or "").strip().lower()
    if raw in ("game", "wegame", "auto"):
        return raw
    if wegame_account:
        return "auto"
    return "game"


def normalize_account_item(item: dict) -> dict:
    data = dict(item)
    matches = data.get("matches") or [
        data.get("match", ""),
        data.get("label", ""),
    ]
    matches = [str(m).strip() for m in matches if str(m).strip()]
    platform = _infer_platform(data, matches)
    wegame_account = re.sub(
        r"\D", "", str(data.get("wegame_account") or "")
    )
    switch = _normalize_switch(data, platform, wegame_account)
    data["matches"] = matches
    data["platform"] = platform
    data["wegame_account"] = wegame_account
    data["switch"] = switch
    data["game_name"] = str(data.get("game_name") or "").strip()
    data["down_key"] = str(data.get("down_key") or "").strip().lower()
    data.setdefault("enabled", True)
    data.setdefault("uid", "")
    return data


def get_accounts(config: dict) -> list[dict]:
    accounts_config = config.get("accounts", {})
    result: list[dict] = []
    for raw in accounts_config.get("items", []):
        if not isinstance(raw, dict) or not raw.get("enabled", True):
            continue
        item = normalize_account_item(raw)
        matches = item["matches"]
        if not matches:
            continue
        result.append(
            {
                "key": str(item.get("key") or item.get("label") or matches[0]),
                "label": str(item.get("label") or matches[0]),
                "matches": matches,
                "uid": str(item.get("uid") or "").strip(),
                "enabled": True,
                "platform": item["platform"],
                "wegame_account": item["wegame_account"],
                "switch": item["switch"],
                "game_name": item.get("game_name", ""),
                "down_key": item.get("down_key", ""),
            }
        )
    return result


def parse_uid(lines) -> str | None:
    text = "".join(normalize(line.text) for line in lines)
    match = re.search(r"UID[:：]?(\d{10,})", text, re.IGNORECASE)
    if match:
        return match.group(1)
    return None


class AccountStore:
    def __init__(self, base_dir=None):
        self.base_dir = Path(base_dir) if base_dir else BASE_DIR
        self.path = self.base_dir / "accounts_state.json"

    def load_uids(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
        return {}

    def save_uids(self, uids: dict[str, str]) -> None:
        try:
            temp = self.path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(uids, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.path)
        except OSError:
            pass

    def remove_uid(self, key: str) -> None:
        uids = self.load_uids()
        if key in uids:
            del uids[key]
            self.save_uids(uids)


class SecretStoreError(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


_DPAPI_ENTROPY = b"orc-sjz-v1"
_CRYPT32 = getattr(ctypes.windll, "crypt32", None) if hasattr(ctypes, "windll") else None
_KERNEL32 = getattr(ctypes.windll, "kernel32", None) if hasattr(ctypes, "windll") else None

if _CRYPT32 is not None:
    _CRYPT32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wt.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _CRYPT32.CryptProtectData.restype = ctypes.c_int
    _CRYPT32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wt.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _CRYPT32.CryptUnprotectData.restype = ctypes.c_int
if _KERNEL32 is not None:
    _KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
    _KERNEL32.LocalFree.restype = ctypes.c_void_p


def _make_blob(data: bytes):
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(
        len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
    )
    return blob, buffer


def _dpapi_protect(text: str) -> bytes:
    if _CRYPT32 is None or _KERNEL32 is None:
        raise SecretStoreError("当前系统不支持 DPAPI")
    data = text.encode("utf-8")
    in_blob, in_buffer = _make_blob(data)
    entropy_blob, entropy_buffer = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = _CRYPT32.CryptProtectData(
        ctypes.byref(in_blob),
        "orc-sjz",
        ctypes.byref(entropy_blob),
        None,
        None,
        0,
        ctypes.byref(out_blob),
    )
    _ = (in_buffer, entropy_buffer)
    if not ok:
        raise SecretStoreError(str(ctypes.WinError()))
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _KERNEL32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(data: bytes) -> str:
    if _CRYPT32 is None or _KERNEL32 is None:
        raise SecretStoreError("当前系统不支持 DPAPI")
    in_blob, in_buffer = _make_blob(data)
    entropy_blob, entropy_buffer = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = _CRYPT32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        0,
        ctypes.byref(out_blob),
    )
    _ = (in_buffer, entropy_buffer)
    if not ok:
        raise SecretStoreError(str(ctypes.WinError()))
    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return raw.decode("utf-8")
    finally:
        _KERNEL32.LocalFree(out_blob.pbData)


class SecretStore:
    def __init__(self, base_dir=None):
        self.base_dir = Path(base_dir) if base_dir else BASE_DIR
        self.path = self.base_dir / "accounts_secret.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except Exception as exc:
            raise SecretStoreError(f"读取账号密码文件失败: {exc}") from exc
        if not isinstance(data, dict):
            data = {}
        accounts = data.get("accounts")
        if not isinstance(accounts, dict):
            accounts = {}
            data["accounts"] = accounts
        data.setdefault("version", 1)
        return data

    def _save(self, data: dict) -> None:
        try:
            temp = self.path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.path)
        except OSError as exc:
            raise SecretStoreError(f"保存账号密码失败: {exc}") from exc

    def has_password(self, key: str) -> bool:
        try:
            return bool(self._load().get("accounts", {}).get(key))
        except SecretStoreError:
            return False

    def get_password(self, key: str) -> str | None:
        entry = self._load().get("accounts", {}).get(key)
        if not entry:
            return None
        try:
            return _dpapi_unprotect(base64.b64decode(entry))
        except Exception as exc:
            raise SecretStoreError(
                f"账号 {key} 的本地密码无法解密（可能换过 Windows 用户）: {exc}"
            ) from exc

    def set_password(self, key: str, password: str) -> None:
        if not key:
            raise SecretStoreError("账号 key 不能为空")
        data = self._load()
        data["accounts"][key] = base64.b64encode(
            _dpapi_protect(password)
        ).decode("ascii")
        self._save(data)

    def delete_password(self, key: str) -> None:
        data = self._load()
        if key in data["accounts"]:
            del data["accounts"][key]
            self._save(data)
