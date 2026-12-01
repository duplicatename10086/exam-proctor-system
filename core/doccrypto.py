# -*- coding: utf-8 -*-
"""
报告文档加密 / 破译（乱码文档方案）。

设计：
  - 生成子体时产生一对 RSA 密钥。
  - 子体内嵌【公钥】→ 只能把报告加密成乱码，自己无法解密。
  - 文档破译器内嵌【私钥】→ 只有它能把乱码报告还原成明文。
  - 加密采用 RSA-OAEP-SHA256 包裹随机 AES-256-GCM 密钥（混合加密），
    报告再大也能加密，且每次报告密钥都不同。

乱码文档格式（二进制）：
    b"JMB1" + <2字节大端> + <RSA加密后的AES密钥> + <12字节nonce> + <AES-GCM密文>
用记事本打开看到的就是乱码，只有文档破译器能读。
"""
from __future__ import annotations

import json
import os
import struct

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import security as SEC

MAGIC = b"JMB1"
ALGO = "RSA-OAEP-SHA256+AES-256-GCM"
EXT = ".jmb"


def _oaep():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                        algorithm=hashes.SHA256(), label=None)


def gen_keypair() -> tuple[str, str]:
    """返回 (私钥base64, 公钥base64)。私钥只进文档破译器，公钥只进子体。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode("ascii")
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    return SEC.b64e(priv.encode("ascii")), SEC.b64e(pub.encode("ascii"))


def _load_pub(b64pem: str):
    return serialization.load_pem_public_key(SEC.b64d(b64pem).decode("ascii").encode("ascii"))


def _load_priv(b64pem: str):
    return serialization.load_pem_private_key(SEC.b64d(b64pem), password=None)


def encrypt_report(signed_wrapper: dict, pub_b64: str) -> bytes:
    """把「已签名报告」封装成乱码文档的二进制内容。"""
    body = SEC.canonical_json(signed_wrapper)
    aes = os.urandom(32)
    nonce = os.urandom(12)
    ct = AESGCM(aes).encrypt(nonce, body, None)
    enc_key = _load_pub(pub_b64).encrypt(aes, _oaep())
    return MAGIC + struct.pack(">H", len(enc_key)) + enc_key + nonce + ct


def write_doc(path: str, signed_wrapper: dict, pub_b64: str) -> str:
    with open(path, "wb") as f:
        f.write(encrypt_report(signed_wrapper, pub_b64))
    return path


def read_doc(path: str) -> dict:
    """读取乱码文档，返回待解密的中间结构。"""
    with open(path, "rb") as f:
        raw = f.read()
    if len(raw) < 6 or not raw.startswith(MAGIC):
        raise ValueError("不是有效的监考乱码文档（JMB）")
    klen = struct.unpack(">H", raw[4:6])[0]
    enc_key = raw[6:6 + klen]
    nonce = raw[6 + klen:6 + klen + 12]
    ct = raw[6 + klen + 12:]
    if not enc_key or not ct:
        raise ValueError("文档内容损坏")
    return {"algo": ALGO, "key": SEC.b64e(enc_key),
            "nonce": SEC.b64e(nonce), "data": SEC.b64e(ct)}


def decrypt_doc(wrapper: dict, priv_b64: str) -> dict:
    """用破译器私钥解密，返回原始「已签名报告」字典。"""
    aes = _load_priv(priv_b64).decrypt(SEC.b64d(wrapper["key"]), _oaep())
    body = AESGCM(aes).decrypt(SEC.b64d(wrapper["nonce"]),
                               SEC.b64d(wrapper["data"]), None)
    return json.loads(body.decode("utf-8"))
