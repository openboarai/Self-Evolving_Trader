"""Optional encrypted export. Only the browser retains the ciphertext."""
import base64
import hashlib
import json
import os

from fastapi import HTTPException


def vault(password, keys=None, token=None):
    try:
        from Cryptodome.Cipher import AES
    except ImportError:
        raise HTTPException(503, "请先安装 pycryptodomex 才能保存或解锁") from None
    if len(password) < 12:
        raise HTTPException(400, "请设置至少 12 位独立解锁口令")
    try:
        raw = base64.b64decode(token, validate=True) if token else os.urandom(32)
        key = hashlib.scrypt(password.encode(), salt=raw[:16], n=32768, r=8, p=1, dklen=32, maxmem=67108864)
        cipher = AES.new(key, AES.MODE_GCM, nonce=raw[16:32])
        if keys:
            data, tag = cipher.encrypt_and_digest(json.dumps(keys).encode())
            return base64.b64encode(raw + tag + data).decode()
        return tuple(json.loads(cipher.decrypt_and_verify(raw[48:], raw[32:48])))
    except (ValueError, TypeError):
        raise HTTPException(400, "解锁失败，请检查口令或重新输入密钥") from None
