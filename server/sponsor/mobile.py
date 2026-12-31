"""个人手机和电视入口，公开两条广告任务接口，内部使用专用双向 TLS 证书。"""

import hashlib
import os
import re
import secrets
import sqlite3
import ssl
import threading
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from sponsor.queue import GpuStart, VideoMetadata


class Video(VideoMetadata):
    videoId: str = Field(pattern=r"^BV[A-Za-z0-9]{10}$")
    cid: str = Field(pattern=r"^[1-9][0-9]{0,18}$")


class Attempt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    at: int = Field(ge=0, le=2**40)
    line: Literal["Altare", "ColoCrossing", "RackNerd"]
    action: Literal["submit", "poll"]
    result: Literal["ok", "connect_timeout", "read_timeout", "connect", "tls", "relay", "http", "task", "invalid"]
    elapsed: int = Field(ge=0, le=86_400_000)
    switched: bool


Attempts = Annotated[list[Attempt], Field(min_length=1, max_length=24)]
attempts_adapter = TypeAdapter(Attempts)


def create_mobile(upstream, binding, invite_hash, tv_invite_hash="", edge_key=None):
    guard = threading.Lock()
    if not re.fullmatch("[a-f0-9]{64}", invite_hash):
        raise ValueError("配对配置无效")

    if tv_invite_hash and (
        not re.fullmatch("[a-f0-9]{64}", tv_invite_hash) or tv_invite_hash == invite_hash
    ):
        raise ValueError("电视需要独立配对码")

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            upstream.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    def check(auth, device_type, invite=""):
        # 旧手机不发送设备类型，沿用已有绑定。电视不能占用手机名额。
        if device_type == "tv" and tv_invite_hash:
            path = binding.with_name(binding.name + "-tv")
            expected = tv_invite_hash
        elif device_type == "":
            path = binding
            expected = invite_hash
        else:
            raise HTTPException(403)
        if not re.fullmatch("Bearer [a-f0-9]{64}", auth):
            raise HTTPException(401)
        device = hashlib.sha256(auth[7:].encode()).hexdigest()
        with guard:
            if path.exists():
                if not secrets.compare_digest(path.read_text().strip(), device):
                    raise HTTPException(403)
                return
            if not invite or not secrets.compare_digest(
                hashlib.sha256(invite.encode()).hexdigest(), expected
            ):
                raise HTTPException(401)
            temp = path.with_suffix(".tmp")
            temp.write_text(device)
            temp.chmod(0o600)
            temp.replace(path)

    def forward(path, body=None, *, device=None):
        headers = {"X-BSS-Playback-Device": device} if device else {}
        try:
            resp = upstream.post(path, json=body, headers=headers) if body is not None else upstream.get(path)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            raise HTTPException(code if code in (403, 404, 422, 429, 503) else 502) from None
        except httpx.HTTPError:
            raise HTTPException(502) from None
        return Response(
            content=resp.content, media_type="application/json", headers={"Cache-Control": "no-store"}
        )

    @app.post("/v1/gpu/start")
    def start_batch(body: GpuStart):
        # 这个入口只允许凭限批次的随机票据取回匿名任务号。校验与领取由协调器原子完成。
        return forward("/internal/gpu/start", body.model_dump())

    @app.post("/v1/pair", status_code=204)
    def pair(
        authorization: str = Header(""), x_enrollment: str = Header(""), x_bss_device: str = Header("")
    ):
        check(authorization, x_bss_device, x_enrollment)
        return Response(status_code=204)

    @app.post("/v1/jobs")
    def submit(video: Video, authorization: str = Header(""), x_bss_device: str = Header("")):
        check(authorization, x_bss_device)
        # 仅使用通过绑定校验的设备类型，不转发外部传入的统计头。
        return forward("/v1/jobs", video.model_dump(exclude_none=True), device=x_bss_device or "phone")

    @app.get("/v1/jobs/{job}")
    def get_job(job: str, authorization: str = Header(""), x_bss_device: str = Header("")):
        check(authorization, x_bss_device)
        if not re.fullmatch("[0-9a-f]{32}", job):
            raise HTTPException(404)
        return forward("/v1/jobs/" + job)

    # 独立存储客户端尝试，避免重试、轮询和补报影响任务库的实时请求计数。
    store = binding.with_name("routes.sqlite3")
    with closing(sqlite3.connect(store)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS attempts (
                device TEXT NOT NULL, id TEXT NOT NULL, at INTEGER NOT NULL,
                line TEXT NOT NULL, action TEXT NOT NULL, result TEXT NOT NULL,
                elapsed INTEGER NOT NULL, switched INTEGER NOT NULL, received INTEGER NOT NULL,
                PRIMARY KEY(device,id)
            );
            CREATE INDEX IF NOT EXISTS route_attempt_time ON attempts(at);
        """)

    @app.post("/v1/metrics")
    def metrics(
        events: Attempts, authorization: str = Header(""), x_bss_device: str = Header("")
    ):
        check(authorization, x_bss_device)
        now = int(time.time())
        if any(row.at > now + 300 for row in events):
            raise HTTPException(422)
        with closing(sqlite3.connect(store, timeout=3)) as db, db:
            db.executemany(
                """INSERT INTO attempts(device,id,at,line,action,result,elapsed,switched,received)
                   VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(device,id) DO NOTHING""",
                [(x_bss_device or "phone", row.id, row.at, row.line, row.action, row.result,
                  row.elapsed, row.switched, now) for row in events if row.at >= now - 30*86400],
            )
            db.execute("DELETE FROM attempts WHERE at < ?", (now - 30*86400,))
        # 回执确认整批已处理，包括此前已入库但回执丢失的事件。
        return Response(
            content=f'{{"received":{len(events)}}}', media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    if edge_key:
        from sponsor.envelope import install_edge

        def dispatch(data):
            token, device = data.get("token"), data.get("device")
            if not isinstance(token, str) or device not in ("", "tv"):
                raise HTTPException(401)
            auth = "Bearer " + token
            if "metrics" in data:
                if "video" in data or "job" in data:
                    raise HTTPException(422)
                try:
                    events = attempts_adapter.validate_python(data["metrics"])
                except ValidationError:
                    raise HTTPException(422) from None
                return metrics(events, auth, device)
            if "job" in data:
                if not isinstance(data["job"], str) or "video" in data:
                    raise HTTPException(422)
                return get_job(data["job"], auth, device)
            try:
                video = Video.model_validate(data.get("video"))
            except ValidationError:
                raise HTTPException(422) from None
            return submit(video, auth, device)

        install_edge(app, edge_key, dispatch)

    return app


def create_app():
    ctx = ssl.create_default_context(cafile="ca.crt")
    ctx.load_cert_chain("mobile.crt", os.environ["MOBILE_CERT_KEY"])
    client = httpx.Client(
        base_url="https://127.0.0.1:18765",
        verify=ctx,
        trust_env=False,
        timeout=40,
        headers={"Authorization": "Bearer " + os.environ["CLIENT_TOKEN"]},
    )
    return create_mobile(
        client,
        Path(os.environ["STATE_DIRECTORY"]) / "device",
        os.environ["ENROLL_HASH"],
        os.environ.get("TV_ENROLL_HASH", ""),
        Path(os.environ["EDGE_PRIVATE_KEY"]) if os.environ.get("EDGE_PRIVATE_KEY") else None,
    )
