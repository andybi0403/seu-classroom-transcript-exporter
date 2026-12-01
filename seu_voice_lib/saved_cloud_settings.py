from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from tempfile import NamedTemporaryFile

from .cloud_transcription import Settings, settings_from_body


SETTINGS_PATH = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "SEUVoiceExporter" / "dashscope.dpapi"


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def protect(data: bytes, *, decrypt: bool = False) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.addressof(buffer))
    result = DataBlob()
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    blob_pointer = ctypes.POINTER(DataBlob)
    operation.argtypes = [blob_pointer, ctypes.c_void_p, blob_pointer, ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, blob_pointer]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    # No machine-wide flag: only the current Windows user can decrypt the settings.
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def load() -> Settings | None:
    try:
        data = SETTINGS_PATH.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("无法读取本机保存的百炼设置。") from None
    try:
        return settings_from_body(json.loads(protect(data, decrypt=True)))
    except (OSError, ValueError):
        raise ValueError("无法解密本机保存的百炼设置，请重新输入并保存 API Key。") from None


def save(settings: Settings) -> None:
    payload = {"engine": "dashscope", "apiKey": settings.key, "model": settings.model, "baseUrl": settings.base_url}
    data = protect(json.dumps(payload).encode("utf-8"))
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=SETTINGS_PATH.parent, delete=False) as temporary:
        pending = Path(temporary.name)
    try:
        pending.write_bytes(data)
        pending.replace(SETTINGS_PATH)
    finally:
        pending.unlink(missing_ok=True)


def clear() -> None:
    SETTINGS_PATH.unlink(missing_ok=True)
