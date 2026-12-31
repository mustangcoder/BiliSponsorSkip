import hashlib
import json
import os
import threading
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from sponsor.edge_relay import RelayHandler, RelayServer
from sponsor.envelope import INBOUND, OUTBOUND, decode, encode
from sponsor.mobile import create_mobile


def seal(pub, fields):
    reply, secret, iv = os.urandom(32), os.urandom(32), os.urandom(12)
    data = {"at": int(time.time()), "reply": encode(reply).decode(), **fields}
    wrapped = pub.encrypt(
        secret, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    body = AESGCM(secret).encrypt(iv, json.dumps(data).encode(), INBOUND)
    return b".".join([INBOUND, encode(wrapped), encode(iv), encode(body[:-16]), encode(body[-16:])]), reply


def unseal(reply, response):
    h, wrapped, iv, body, tag = response.split(b".")
    assert h == OUTBOUND and wrapped == b""
    return json.loads(AESGCM(reply).decrypt(decode(iv), decode(body) + decode(tag), h))


@pytest.fixture
def key(tmp_path):
    private = rsa.generate_private_key(65537, 3072)
    path = tmp_path / "key"
    path.write_bytes(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    return path, private.public_key()


@pytest.mark.parametrize("device", ["", "tv"])
def test_private_submit_poll_and_replay(key, device, tmp_path):
    path, public = key
    token = "b" * 64
    binding = tmp_path / "device"
    (tmp_path / ("device-tv" if device else "device")).write_text(hashlib.sha256(token.encode()).hexdigest())
    job = "c" * 32
    calls = []

    def reply(req):
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            assert req.headers["x-bss-playback-device"] == (device or "phone")
        return httpx.Response(200, json={"jobId": job, "status": "ready"})

    with (
        httpx.Client(base_url="https://backend", transport=httpx.MockTransport(reply)) as backend,
        TestClient(create_mobile(backend, binding, "d" * 64, "e" * 64, path)) as client,
    ):
        fields = {"device": device, "token": token, "video": {"videoId": "BV1aaaaaaaaa", "cid": "7"}}
        for payload in (fields, {"device": device, "token": token, "job": job}):
            body, secret = seal(public, payload)
            assert token.encode() not in body and b"BV1aaaaaaaaa" not in body
            result = client.post("/v1/edge", content=body)
            assert result.status_code == 200 and job.encode() not in result.content
            assert json.loads(unseal(secret, result.content)["body"])["jobId"] == job
            assert client.post("/v1/edge", content=body).status_code == 409
        assert client.post("/v1/edge", content=body[:-3]).status_code == 400
        assert client.post("/v1/edge", content=seal(public, {**fields, "at": 1})[0]).status_code == 400
        assert client.post("/v1/edge", content=b"x"*17000).status_code == 413
        bad, secret = seal(public, {**fields, "token": "0"*64})
        assert unseal(secret, client.post("/v1/edge", content=bad).content)["code"] == 403
    assert calls == [("POST", "/v1/jobs"), ("GET", "/v1/jobs/" + job)]


def test_relay_only_passes_opaque_fixed_path():
    def backend(req):
        assert req.method == "POST" and req.url.path == "/v1/edge"
        assert req.content == b"a.b.c.d.e"
        assert "authorization" not in req.headers and "x-enrollment" not in req.headers
        return httpx.Response(200, content=b"x..y.z.a", headers={"Content-Type": "application/jose"})

    with (
        httpx.Client(base_url="https://backend", transport=httpx.MockTransport(backend)) as upstream,
        RelayServer(("127.0.0.1", 0), RelayHandler, upstream) as server,
        httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            assert client.post("/v1/pair").status_code == 404
            assert client.post("/v1/jobs").status_code == 404
            assert client.post("/v1/edge", json={}).status_code == 415
            headers = {"Content-Type": "application/jose", "Authorization": "test", "X-Enrollment": "test"}
            result = client.post("/v1/edge", content=b"a.b.c.d.e", headers=headers)
            assert result.content == b"x..y.z.a" and result.headers["cache-control"] == "no-store"
        finally:
            server.shutdown()


def test_encrypted_metrics_only_reach_the_device_store(key, tmp_path):
    path, public = key
    binding = tmp_path / "device"
    token = "b" * 64
    binding.write_text(hashlib.sha256(token.encode()).hexdigest())
    row = {"id": "c"*32, "at": int(time.time()), "line": "Altare", "action": "poll",
               "elapsed": 239, "result": "ok", "switched": True}
    def reject(req):
        raise AssertionError("上报数据不应进入任务队列")
    with (
        httpx.Client(transport=httpx.MockTransport(reject)) as backend,
        TestClient(create_mobile(backend, binding, "d" * 64, "e" * 64, path)) as client,
    ):
        for _ in range(2):
            body, secret = seal(public, {"device": "", "token": token, "metrics": [row]})
            result = client.post("/v1/edge", content=body)
            receipt = unseal(secret, result.content)
            assert receipt["code"] == 200 and json.loads(receipt["body"]) == {"received": 1}
        body, secret = seal(public, {"device": "tv", "token": token, "metrics": [row]})
        assert unseal(secret, client.post("/v1/edge", content=body).content)["code"] == 401
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "routes.sqlite3")) as db:
        assert db.execute("select device, count(*) from attempts group by device").fetchall() == [
            ("phone", 1)
        ]
