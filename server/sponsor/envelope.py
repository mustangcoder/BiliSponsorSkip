"""个人设备中转。只接受固定算法的 JWE 紧凑格式，不接受明文降级。"""

import base64
import json
import os
import threading
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def decode(data):
    return base64.b64decode(data + b"=" * (-len(data) % 4), altchars=b"-_", validate=True)


INBOUND = encode(b'{"alg":"RSA-OAEP-256","enc":"A256GCM"}')
OUTBOUND = encode(b'{"alg":"dir","enc":"A256GCM"}')


def install_edge(app, key_path, dispatch):
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    lock = threading.Lock()
    recent = {}

    def handle(raw):
        try:
            header, wrapped, iv, ciphertext, tag = raw.split(b".")
            if header != INBOUND or len(iv) != 16 or len(tag) != 22:
                raise ValueError
            secret = key.decrypt(
                decode(wrapped),
                padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
            )
            if len(secret) != 32:
                raise ValueError
            content = AESGCM(secret).decrypt(decode(iv), decode(ciphertext) + decode(tag), header)
            data = json.loads(content)
            reply_key = decode(data["reply"].encode("ascii"))
            if len(reply_key) != 32 or abs(time.time() - int(data["at"])) > 180:
                raise ValueError
        except (InvalidTag, ValueError, TypeError, AttributeError, KeyError, RecursionError, OverflowError):
            raise HTTPException(400) from None
        # 每次请求用新的回执密钥，拒绝重放。正常重试重新封装，由原队列按 BV 和 CID 去重。
        with lock:
            now = time.monotonic()
            while recent and next(iter(recent.values())) < now:
                del recent[next(iter(recent))]
            if reply_key in recent or len(recent) >= 4096:
                raise HTTPException(409)
            recent[reply_key] = now + 365
        try:
            result = dispatch(data)
            body = result.body.decode("utf-8")
            status = result.status_code
        except HTTPException as exc:
            status, body = exc.status_code, ""
        payload = json.dumps({"code": status, "body": body}, ensure_ascii=False).encode()
        nonce = os.urandom(12)
        encrypted = AESGCM(reply_key).encrypt(nonce, payload, OUTBOUND)
        return Response(
            b".".join((OUTBOUND, b"", encode(nonce), encode(encrypted[:-16]), encode(encrypted[-16:]))),
            media_type="application/jose",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.post("/v1/edge")
    async def edge(request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 16384:
                raise HTTPException(413)
            data.extend(chunk)
        return await run_in_threadpool(handle, bytes(data))
