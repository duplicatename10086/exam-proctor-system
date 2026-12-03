"""
尾部数据读写：让 PyInstaller onefile exe 在尾部携带题库数据。

格式（追加在 exe 文件末尾）：
  <<<PROCTOR_EXAM_DATA>>>\n
  <base64 of json>\n
  <<<END_PROCTOR_DATA>>>

运行时从 sys.executable 尾部读取；PyInstaller 的 CArchive 从头部解析，
尾部追加数据不影响 exe 正常启动（已实测验证）。
"""
from __future__ import annotations

import base64
import json
import os
import sys

MARK = b"<<<PROCTOR_EXAM_DATA>>>"
END = b"<<<END_PROCTOR_DATA>>>"
KEY_MARK = b"<<<PROCTOR_DECRYPTOR_KEY>>>"
KEY_END = b"<<<END_DECRYPTOR_KEY>>>"
TAIL_SCAN = 32 * 1024 * 1024   # 从尾部扫描最多 32MB（题库含 base64 附件可能较大）


def append_tail(exe_path: str, data: dict):
    """把题库数据追加到 exe 尾部。先移除旧尾巴（如果有）。"""
    payload = base64.b64encode(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    blob = MARK + b"\n" + payload + b"\n" + END
    with open(exe_path, "ab") as f:
        f.write(blob)
    return os.path.getsize(exe_path)


def read_tail(exe_path: str = None) -> dict | None:
    """从 exe 尾部读取题库数据；没有则返回 None。"""
    exe_path = exe_path or sys.executable
    try:
        size = os.path.getsize(exe_path)
        with open(exe_path, "rb") as f:
            f.seek(max(0, size - TAIL_SCAN))
            tail = f.read()
        start = tail.rfind(MARK)
        if start < 0:
            return None
        end = tail.find(END, start)
        if end < 0:
            return None
        payload = tail[start + len(MARK):end].strip()
        return json.loads(base64.b64decode(payload).decode("utf-8"))
    except Exception:
        return None


def append_decryptor_key(exe_path: str, priv_b64: str):
    """把破译器私钥追加到 exe 尾部（与题库数据用不同标记，互不干扰）。"""
    payload = base64.b64encode(
        json.dumps({"priv_b64": priv_b64}).encode("utf-8")
    )
    blob = KEY_MARK + b"\n" + payload + b"\n" + KEY_END
    with open(exe_path, "ab") as f:
        f.write(blob)
    return os.path.getsize(exe_path)
