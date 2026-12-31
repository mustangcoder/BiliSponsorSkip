"""协调服务只启动一个进程。下载、转录、模型请求都不在播放器请求中等待。"""

import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from itertools import chain
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import Field

from .detection import (
    ANALYSIS_CONCURRENCY,
    Adaption,
    InferaftCooldown,
    QiniuCooldown,
    Utterance,
    detect,
)
from .gpu import run_gpu
from .media import SourceError, VideoUnavailable, prepare, resolve
from .queue import GpuStart, Queue, VideoMetadata
from .watch import ScanError, community, run_watcher

log = logging.getLogger("uvicorn.error")


class RequestVideo(VideoMetadata):
    videoId: str = Field(pattern=r"^(BV[a-zA-Z0-9]{10}|av[1-9][0-9]{0,18})$")
    cid: str | None = Field(None, pattern=r"^[1-9][0-9]{0,18}$")
    page: int | None = Field(None, ge=1, le=10000)


def analyze(state, job, lines, end, done, realtime=False):
    # 重看最近五分钟，以覆盖上次窗口尾部还没结束的广告。只发布已经结束的区间。
    watermark = job["processed"] - 300000
    old = json.loads(job["segments"])
    window = [line for line in lines if line.end > watermark]
    scope = "完整分 P" if done and watermark <= 0 else "长视频局部，含回看上下文"
    fresh = detect(
        state.http,
        window,
        state.key,
        state.model,
        scope,
        getattr(state, "inferaft_key", ""),
        getattr(state, "qiniu_key", ""),
        getattr(state, "qiniu_cooldown", None),
        getattr(state, "inferaft_cooldown", None),
        realtime,
        getattr(state, "adaption", None),
    )
    for ad in fresh:
        if not done and ad["endMs"] >= end - 2000:
            continue
        if not any(a["startMs"] < ad["endMs"] and ad["startMs"] < a["endMs"] for a in old):
            old.append(ad)
    # 合并去重后以整个分 P 的时长为分母。过长时宁可保留正片，也不能裁到阈值伪造边界。
    covered = sum(item["endMs"] - item["startMs"] for item in old)
    if 2 * covered > job["duration"]:
        log.warning("暂不自动跳过 job=%s covered_ms=%d duration_ms=%d", job["id"], covered, job["duration"])
        return []
    return sorted(old, key=lambda a: a["startMs"])


def tick(state, *, stage="any"):
    with state.queue.reserve(stage=stage, asr_only=getattr(state, "asr_only", False)) as job:
        if job is None:
            return False
        process_job(state, job)
        return True


def process_job(state, job):
    q = state.queue
    jid = job["id"]
    stage = "media" if job["status"] == "queued" else "analysis"
    try:
        if stage == "media":
            chunks = iter(prepare(state.http, job["video"], job["cid"], job["duration"] // 1000))
            # 在开启数据库写事务前完成网络下载和解码。
            first = next(chunks)
            q.publish(jid, chain([first], chunks))
            log.info("分片准备完成 job=%s", jid)
            return
        if job["status"] == "transcribing" and time.time() - job["updated"] > 300:
            q.fail(jid, "worker_timeout")
            log.error("超过五分钟未收到转录 job=%s", jid)
            return
        end, lines, done = q.prefix(jid)
        if end == 0:
            return
        if done and not lines:
            q.fail(jid, "no_speech")
            return
        if getattr(state, "asr_only", False):
            q.update(jid, end, [], done, keep_text=True)
            log.info("只转录 job=%s end_ms=%d done=%s", jid, end, done)
            return
        # 批量任务被播放端复用时也走短超时，保留原始来源供看板统计。
        realtime = bool(job["is_foreground"] or job["reused"] or job["status"] == "transcribing")
        log.info("开始分析 job=%s end_ms=%d engine=%s realtime=%s", jid, end, job["engine"], realtime)
        segments = analyze(state, job, lines, end, done, realtime)
        q.update(jid, end, segments, done)
        log.info("分析结果 job=%s end_ms=%d segments=%d done=%s", jid, end, len(segments), done)
    except (
        httpx.HTTPError,
        SourceError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
        subprocess.SubprocessError,
        StopIteration,
        sqlite3.Error,
    ) as exc:
        # 异常对象可能含带签名的音轨 URL 或模型返回内容，日志只记类型和状态码。
        status = getattr(getattr(exc, "response", None), "status_code", None)
        log.error("任务失败 job=%s stage=%s type=%s http=%s", jid, stage, type(exc).__name__, status)
        # 只保留异常类型和 HTTP 状态，原始异常可能包含带签名 URL。
        detail = type(exc).__name__ + (f" · HTTP {status}" if status else "")
        if isinstance(exc, VideoUnavailable):
            detail = exc.detail
        q.fail(jid, str(exc) if isinstance(exc, SourceError) else stage + "_failed", detail=detail)


def create_app(*, schedule=True):
    app_key = os.environ["CLIENT_TOKEN"]
    worker_key = os.environ["WORKER_TOKEN"]
    asr_only = os.environ.get("ASR_ONLY") == "1"
    key = "" if asr_only else os.environ["DEEPSEEK_API_KEY"].strip()
    adaption_key = "" if asr_only else os.environ.get("ADAPTION_API_KEY", "").strip()
    inferaft_key = "" if asr_only else os.environ.get("INFERAFT_API_KEY", "").strip()
    qiniu_key = "" if asr_only else os.environ.get("QINIU_API_KEY", "").strip()
    credentials = {app_key, worker_key, key}
    for name, token in (("Inferaft", inferaft_key), ("七牛云", qiniu_key), ("Adaption", adaption_key)):
        if token and (token in credentials or not re.fullmatch(r"[!-~]+", token)):
            raise ValueError(f"{name} 密钥格式无效或与其他凭证重复")
        credentials.add(token)
    if (
        (not asr_only and not key)
        or not all(
            24 <= len(t) <= 256 and t.isascii() and t.isprintable() and " " not in t
            for t in (app_key, worker_key)
        )
        or len({app_key, worker_key, key}) != 3
    ):
        raise ValueError("需配置三个不同的凭证，客户端和转录节点令牌至少 24 位")

    check_community = os.environ.get("COMMUNITY_FIRST") == "1" and not asr_only
    watch = os.environ.get("WATCH_ENABLED") == "1" and not asr_only
    if watch:
        if os.environ.get("GPU_DISPATCH_URL") and not os.environ["GPU_DISPATCH_URL"].startswith("https://"):
            raise ValueError("GPU 领取端点必须使用 HTTPS")
        uid = os.environ["WATCH_UID"]
        session_file = os.environ["WATCH_SESSION_FILE"]
        owner = os.environ["WATCH_KAGGLE_OWNER"]
        if not uid.isdecimal() or not re.fullmatch("[a-z0-9_-]+", owner) or not session_file:
            raise ValueError("关注扫描配置无效")

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()

        def loop(stage):
            expire_at = 0
            while not stop.is_set():
                try:
                    if stage != "analysis" and time.monotonic() >= expire_at:
                        app.state.queue.expire()
                        expire_at = time.monotonic() + 3600
                    if not tick(app.state, stage=stage):
                        stop.wait(0.5)
                except Exception as exc:
                    error_name = getattr(exc, "sqlite_errorname", None)
                    log.exception("调度失败 stage=%s sqlite=%s", stage, error_name)
                    stop.wait(3)

        # 短连接全部关闭时 SQLite 会清理 WAL，其他账户的只读采集可能抢先重建辅助文件。
        # 保持一个空闲连接，读一次库头后立即结束语句，不跨线程共享连接或持有读事务。
        with app.state.queue.db() as keeper:
            keeper.execute("PRAGMA schema_version").fetchone()
            if schedule:
                # 每个分析线程只在空闲时领取一个任务，不把后续批量任务预先排到播放请求前面。
                stages = ["any"] if asr_only else ["media"] + ["analysis"] * ANALYSIS_CONCURRENCY
                threads = [
                    threading.Thread(target=loop, args=(stage,), name=f"bss-{stage}-{i}", daemon=True)
                    for i, stage in enumerate(stages)
                ]
                for thread in threads:
                    thread.start()
                log.info("协调调度启动 analysis_workers=%d", stages.count("analysis"))
                if watch:
                    scanning = threading.Event()
                    scanning.set()
                    watcher = threading.Thread(
                        target=run_watcher, args=(app.state.queue, stop, uid, session_file, scanning), daemon=True
                    )
                    dispatcher = threading.Thread(
                        target=run_gpu, args=(app.state.queue, stop, owner, scanning), daemon=True
                    )
                    watcher.start()
                    dispatcher.start()
            try:
                yield
            finally:
                stop.set()
                if schedule:
                    # 停止领取新任务，等在途分析写回后再关闭共享 HTTP 客户端。
                    for thread in threads:
                        await asyncio.to_thread(thread.join)
                    if watch:
                        watcher.join(timeout=3)
                        dispatcher.join(timeout=3)
                app.state.http.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    state = app.state
    state.http = httpx.Client(
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        }
    )
    state.asr_only = asr_only
    state.key = key
    state.inferaft_key = inferaft_key
    state.qiniu_key = qiniu_key
    state.model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    # 两种模式不共享缓存，防止只转录任务被误判为无广告。
    db_path = os.environ.get("DB_PATH", "jobs.sqlite3")
    state.adaption = Adaption(adaption_key, Path(db_path + ".adaption.limit")) if adaption_key else None
    state.inferaft_cooldown = InferaftCooldown(Path(db_path + ".inferaft.cooldown")) if inferaft_key else None
    state.qiniu_cooldown = QiniuCooldown(Path(db_path + ".qiniu.cooldown")) if qiniu_key else None
    state.queue = Queue(db_path + ".asr.sqlite3" if asr_only else db_path)

    def auth(token):
        def check(authorization: str = Header("")):
            if not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
                raise HTTPException(401, "unauthorized")

        return [Depends(check)]

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/internal/gpu/start", dependencies=auth(app_key))
    def start_gpu(body: GpuStart):
        jobs = state.queue.claim_gpu(body.batch, body.ticket)
        if jobs is None:
            raise HTTPException(403, "invalid_dispatch")
        log.info("GPU 领取批次 jobs=%d", len(jobs))
        return {"jobs": jobs}

    @app.post("/v1/jobs", dependencies=auth(app_key))
    def submit(req: RequestVideo, x_bss_playback_device: str = Header("")):
        if asr_only:
            return resolve_job(req)[0]
        # 每个通过鉴权和参数校验的 POST 只计一次。GET 轮询和批量扫描不经过此处。
        at = int(time.time())
        device = x_bss_playback_device if x_bss_playback_device in ("phone", "tv") else "unknown"
        event = {
            "device": device, "video": req.videoId, "cid": req.cid, "page": req.page,
            "job": None, "outcome": "error", "code": 500,
        }
        try:
            result, created = resolve_job(req, event)
            event.update(code=200, cid=result["cid"])
            if result.get("source") == "community":
                event["outcome"] = "community"
            else:
                event["job"] = result["jobId"]
                if created:
                    event["outcome"] = "created"
                elif result["status"] == "ready":
                    event["outcome"] = "hit"
                else:
                    event["outcome"] = "failed" if result["status"] == "failed" else "reused"
            return result
        except HTTPException as exc:
            event["code"] = exc.status_code
            if exc.detail in (
                "video_unavailable", "bilibili_error", "page_not_found", "page_required",
                "unsupported_duration", "resolve_failed", "queue_full",
            ):
                event["reason"] = exc.detail
            raise
        finally:
            try:
                state.queue.record_playback(at, event["outcome"] == "hit", event=event, info=req)
            except sqlite3.Error:
                log.exception("记录实时请求统计失败")

    def resolve_job(req: RequestVideo, event=None):
        if req.cid and req.page is None:
            cached = state.queue.cached(req.videoId, req.cid, playback=not asr_only)
            if cached:
                return cached, False
        if state.queue.unavailable(req.videoId, req.cid):
            raise HTTPException(422, "video_unavailable")
        try:
            cid, duration = resolve(state.http, req.videoId, req.cid, req.page)
            if event is not None:
                event["cid"] = cid
            if not req.cid and state.queue.unavailable(req.videoId, cid):
                raise HTTPException(422, "video_unavailable")
            if check_community and req.videoId.startswith("BV"):
                cached = state.queue.cached(req.videoId, cid, playback=not asr_only)
                if cached:
                    return cached, False
                attempts = []
                try:
                    hits = community(state.http, req.videoId, {cid: duration}, attempts).get(cid, [])
                except ScanError:
                    # 仅实时播放允许降级，仍走原有事务入队和跨来源去重。
                    hits = []
                    event["community"] = "fallback"
                    log.warning("实时社区查询失败，转 AI 处理 attempts=%d", len(attempts))
                else:
                    if attempts:
                        event["community"] = "recovered"
                if attempts:
                    event["community_detail"] = " / ".join(attempts)
                if hits:
                    segments = []
                    for hit in sorted(hits, key=lambda x: x["startMs"]):
                        if segments and hit["startMs"] < segments[-1]["endMs"]:
                            segments[-1]["endMs"] = max(segments[-1]["endMs"], hit["endMs"])
                        else:
                            segments.append(hit)
                    length = max(duration * 1000, segments[-1]["endMs"])
                    return {
                        "jobId": secrets.token_hex(16),
                        "videoId": req.videoId,
                        "cid": cid,
                        "status": "ready",
                        "source": "community",
                        "segments": segments,
                        "durationMs": length,
                        "processedMs": length,
                        "error": None,
                    }, False
            return state.queue.submit_with_creation(req.videoId, cid, duration, playback=not asr_only)
        except SourceError as exc:
            if isinstance(exc, VideoUnavailable):
                with state.queue.db(True) as db:
                    state.queue.mark_unavailable(db, req.videoId)
            raise HTTPException(502 if str(exc) == "bilibili_error" else 422, str(exc)) from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.warning("解析分 P 失败 type=%s", type(exc).__name__)
            raise HTTPException(502, "resolve_failed") from exc
        except OverflowError as exc:
            raise HTTPException(429, "queue_full") from exc

    @app.get("/v1/jobs/{job}", dependencies=auth(app_key))
    def result(job: str):
        row = state.queue.get(job)
        if not row:
            raise HTTPException(404, "unknown_job")
        return row

    if asr_only:

        @app.get("/v1/jobs/{job}/transcript", dependencies=auth(app_key))
        def transcript(job: str):
            row = state.queue.get(job)
            if not row:
                raise HTTPException(404, "unknown_job")
            if row["status"] != "transcribed":
                raise HTTPException(409, "transcript_unavailable")
            end, lines, done = state.queue.prefix(job)
            if not done or end != row["durationMs"]:
                raise HTTPException(409, "transcript_unavailable")
            return {"jobId": job, "lines": lines}

    @app.post("/internal/claim", dependencies=auth(worker_key))
    def claim(x_worker: str = Header("worker", pattern=r"^[A-Za-z0-9_.-]{1,48}$")):
        part = state.queue.claim(time.time())
        if part is None:
            return Response(status_code=204)
        log.info(
            "claim job=%s worker=%s start=%d ms=%d epoch=%.3f",
            part["job"],
            x_worker,
            part["start"],
            part["duration"],
            time.time(),
        )
        return Response(
            part["audio"],
            media_type="application/octet-stream",
            headers={
                "X-Lease": part["lease"],
                "X-Duration-Ms": str(part["duration"]),
                "Cache-Control": "no-store",
            },
        )

    @app.post("/internal/complete/{lease}", dependencies=auth(worker_key), status_code=204)
    def complete(lease: str, lines: Annotated[list[Utterance], Field(max_length=512)]):
        try:
            accepted = state.queue.complete(lease, lines, time.time())
        except ValueError as exc:
            raise HTTPException(422, "invalid_timestamps") from exc
        if not accepted:
            raise HTTPException(409, "expired_lease")
        return Response(status_code=204)

    return app
