# -*- coding: utf-8 -*-
"""
监考系统 · 文档破译器（独立 exe）

把乱码报告 .jmb 还原成明文 JSON，并校验 Ed25519 签名。

安全设计：
  - 私钥不写死在源码里。母体生成子体时把本程序预编译成 exe，
    再把该场考试专属的私钥追加到 exe 尾部；运行时从自身尾部读取。
  - 因此交付给出题人的是「二进制 exe」，看不到 Python 源码，也看不到私钥明文。
  - 验签公钥从 exe 同目录（或当前目录）的 pem 文件读取。

用法：
  1) 双击运行，按提示输入/拖入 .jmb 文件路径
  2) 命令行：文档破译器.exe "考试失败_张三_20260101_120000.jmb"
"""
import sys
import os
import json
import base64
import struct

# Windows 控制台默认 GBK，遇到 ✓/✗ 等字符会崩；强制 UTF-8 输出
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

MAGIC = b"JMB1"
KEY_MARK = b"<<<PROCTOR_DECRYPTOR_KEY>>>"
KEY_END = b"<<<END_DECRYPTOR_KEY>>>"


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _canonical_json(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def load_priv() -> str:
    """从 exe 尾部读取私钥（base64 PEM）。开发态回退到同目录私钥备份 txt。"""
    data = {}
    try:
        exe = sys.executable
        size = os.path.getsize(exe)
        with open(exe, "rb") as f:
            f.seek(max(0, size - 1024 * 1024))
            tail = f.read()
        s = tail.rfind(KEY_MARK)
        if s >= 0:
            e = tail.find(KEY_END, s)
            if e > s:
                payload = tail[s + len(KEY_MARK):e].strip()
                data = json.loads(base64.b64decode(payload).decode("utf-8"))
    except Exception:
        pass
    if data.get("priv_b64"):
        return data["priv_b64"]
    # 开发态回退：源码同目录的私钥备份（内容即 base64 PEM）
    backup = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "文档破译器私钥_请妥善保管.txt")
    if os.path.exists(backup):
        return open(backup, encoding="utf-8").read().strip()
    raise RuntimeError("未找到内置私钥（exe 尾部数据缺失，且同目录无私钥备份）")


def decode(raw: bytes, priv_b64: str) -> dict:
    if not raw.startswith(MAGIC):
        raise ValueError("不是有效的监考乱码文档（.jmb）")
    klen = struct.unpack(">H", raw[4:6])[0]
    enc_key = raw[6:6 + klen]
    nonce = raw[6 + klen:6 + klen + 12]
    ct = raw[6 + klen + 12:]
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    priv_pem = _b64d(priv_b64)
    key = serialization.load_pem_private_key(priv_pem, password=None)
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                        algorithm=hashes.SHA256(), label=None)
    aes = key.decrypt(enc_key, oaep)
    body = AESGCM(aes).decrypt(nonce, ct, None)
    return json.loads(body.decode("utf-8"))


def verify(wrapper: dict, pub_pem: str):
    if wrapper.get("algo") == "Ed25519" and pub_pem:
        from cryptography.hazmat.primitives import serialization
        try:
            pub = serialization.load_pem_public_key(pub_pem.encode("ascii"))
            pub.verify(_b64d(wrapper["signature"]),
                       _canonical_json(wrapper["payload"]))
            return True
        except Exception:
            return False
    return None


def find_pub() -> str:
    name = "出题人验签公钥_请妥善保管.pem"
    here = os.path.dirname(os.path.abspath(sys.executable))
    for p in (os.path.join(here, name),
              os.path.join(os.getcwd(), name),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), name)):
        if os.path.exists(p):
            return open(p, encoding="utf-8").read()
    return ""


def main():
    priv = load_priv()
    p = sys.argv[1] if len(sys.argv) > 1 else \
        input("请输入乱码文档路径（可直接把 .jmb 文件拖进来）: ")
    p = str(p).strip().strip('"').strip("'")
    if not os.path.exists(p):
        raise FileNotFoundError("找不到文件：" + p)
    with open(p, "rb") as f:
        raw = f.read()
    wrapper = decode(raw, priv)
    payload = wrapper.get("payload", wrapper)
    out = os.path.join(os.path.dirname(os.path.abspath(p)),
                       "明文报告_" + os.path.basename(p).replace(".jmb", "") + ".json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("破译成功！明文报告已保存到：", out)
    cand = payload.get("candidate", {}) or {}
    print("考生：", cand.get("name", "?"),
          " 总成绩：", payload.get("total_score"),
          " 是否失败：", payload.get("failed", False))
    ok = verify(wrapper, find_pub())
    print("签名校验：", "有效 [OK]" if ok else
          ("无效 [FAIL]" if ok is False else "未找到公钥，跳过（HMAC 模式）"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("破译失败：", e)
        sys.exit(1)
