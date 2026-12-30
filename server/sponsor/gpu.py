"""每批独立的私有数据集和 GPU 脚本。单个协调进程串行派发，重启后接续查询。"""

import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .detection import Utterance
from .media import SourceError, VideoUnavailable, audio

log = logging.getLogger("uvicorn.error")


def cli(*args):
    # 子进程只继承 Kaggle CLI 需要的配置，不继承服务和模型凭证。
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "HOME", "LANG", "TMPDIR", "SSL_CERT_FILE") or k.startswith("KAGGLE_")
    }
    return subprocess.run(
        ["kaggle", *args], capture_output=True, text=True, check=True, timeout=1200, env=env
    ).stdout.strip()


def upload(client, q, owner, folder):
    with q.db() as db:
        rows = db.execute(
            "SELECT * FROM jobs WHERE status='gpu_wait' AND updated<=? ORDER BY updated,rowid LIMIT 64",
            (time.time(),),
        ).fetchall()
    if not rows:
        return
    jobs = []
    total = 0
    size = 0
    for row in rows:
        if jobs and total + row["duration"] > 24 * 3600000:
            break
        jid = row["id"]
        with q.db() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND status='gpu_wait'", (jid,)).fetchone():
                continue
        dest = folder / (jid + ".m4a")
        try:
            audio(client, row["video"], row["cid"], dest)
        except (httpx.HTTPError, SourceError, ValueError, TypeError, KeyError) as exc:
            dest.unlink(missing_ok=True)
            with q.db(True) as db:
                if isinstance(exc, VideoUnavailable):
                    # 下载期间任务可能已经转给实时播放，不能覆盖接管后的状态。
                    changed = db.execute(
                        """UPDATE jobs SET status='failed',error='video_unavailable',updated=?
                           WHERE id=? AND status='gpu_wait'""",
                        (time.time(), jid),
                    ).rowcount
                    if changed:
                        db.execute("UPDATE job_failures SET detail=? WHERE job=?", (exc.detail, jid))
                    continue
                if time.time() - row["created"] >= 86400:
                    db.execute(
                        "UPDATE jobs SET status='failed',error='media_failed',updated=? WHERE id=? AND status='gpu_wait'",
                        (time.time(), jid),
                    )
                else:
                    db.execute(
                        "UPDATE jobs SET updated=? WHERE id=? AND status='gpu_wait'",
                        (time.time() + 1800, jid),
                    )
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning(
                "批量音频下载失败 type=%s http=%s video=%s cid=%s",
                type(exc).__name__, status, row["video"], row["cid"],
            )
            continue
        size += dest.stat().st_size
        if size > 1536 * 1024 * 1024:
            dest.unlink()
            break
        jobs.append(jid)
        total += row["duration"]
    with q.db() as db:
        waiting = {r[0] for r in db.execute("SELECT id FROM jobs WHERE status='gpu_wait'")}
    for jid in set(jobs) - waiting:
        (folder / (jid + ".m4a")).unlink()
    jobs = [jid for jid in jobs if jid in waiting]
    if not jobs:
        return
    batch = secrets.token_hex(10)
    meta = {
        "title": "BSS Audio " + batch,
        "id": owner + "/bss-audio-" + batch,
        "licenses": [{"name": "other"}],
    }
    (folder / "dataset-metadata.json").write_text(json.dumps(meta))
    cli("datasets", "create", "-p", str(folder), "-q")
    with q.db(True) as db:
        # 上传期间也允许播放接管，不得将已转交 CPU 的任务改回 GPU。
        pending = [
            jid
            for jid in jobs
            if db.execute(
                "UPDATE jobs SET status='gpu_running' WHERE id=? AND status='gpu_wait'", (jid,)
            ).rowcount
        ]
        if pending:
            db.execute("INSERT INTO gpu_batch VALUES(?, 'data', ?)", (batch, json.dumps(pending)))


def ingest(q, batch, jobs, output):
    with q.db(True) as db:
        expected = {
            row[0]
            for row in db.execute(
                """SELECT j.id FROM json_each(?) x JOIN jobs j
               ON j.id=x.value WHERE j.status='gpu_running'""",
                (json.dumps(jobs),),
            )
        }
        returned = set(output["jobs"])
        if not output.get("gpu") or not expected.issubset(returned) or not returned.issubset(jobs):
            raise ValueError("GPU 回执与批次不匹配")
        for jid in jobs:
            if jid not in expected:
                continue
            row = db.execute(
                "SELECT duration FROM jobs WHERE id=? AND status='gpu_running'", (jid,)
            ).fetchone()
            if not row:
                raise ValueError("批次已失效")
            result = output["jobs"][jid]
            try:
                duration = result["duration"]
                if type(duration) is not int or abs(duration - row["duration"]) > 2000 or not result["lines"]:
                    raise ValueError("音轨不完整")
                last = 0
                for start, end, text in result["lines"]:
                    line = Utterance(start=start, end=end, text=text)
                    if line.start < last or line.end > duration:
                        raise ValueError("时间戳错误")
                    last = line.end
            except (ValueError, KeyError, TypeError):
                db.execute(
                    "UPDATE jobs SET status='failed',error='gpu_result_invalid',updated=? WHERE id=?",
                    (time.time(), jid),
                )
                continue
            db.execute(
                "INSERT INTO chunks(job,start,end,lines) VALUES(?,0,?,?)",
                (jid, duration, json.dumps(result["lines"], ensure_ascii=False)),
            )
            db.execute(
                "UPDATE jobs SET status='gpu_analyze',engine='GPU',duration=?,updated=? WHERE id=?",
                (duration, time.time(), jid),
            )
        db.execute("DELETE FROM gpu_batch WHERE id=?", (batch,))


def advance(client, q, owner):
    with q.db() as db:
        row = db.execute("SELECT * FROM gpu_batch LIMIT 1").fetchone()
    with TemporaryDirectory(prefix="bss-kaggle-") as tmp:
        folder = Path(tmp)
        if not row:
            upload(client, q, owner, folder)
            return
        batch = row["id"]
        jobs = json.loads(row["jobs"])
        dataset = owner + "/bss-audio-" + batch
        kernel = owner + "/bss-asr-" + batch
        if row["stage"] == "data":
            if cli("datasets", "status", dataset).lower() != "ready":
                return
            meta = {
                "id": kernel,
                "title": "BSS ASR " + batch,
                "code_file": "transcribe.py",
                "kernel_type": "script",
                "language": "python",
                "is_private": True,
                "enable_gpu": True,
                "enable_internet": True,
                "dataset_sources": [dataset],
            }
            (folder / "kernel-metadata.json").write_text(json.dumps(meta))
            src = (Path(__file__).resolve().parents[1] / "kaggle/transcribe.py").read_text()
            url = os.environ.get("GPU_DISPATCH_URL")
            ticket = secrets.token_hex(32) if url else None
            ca = Path(os.environ.get("GPU_DISPATCH_CA", "ca.crt")).read_text() if url else None
            with q.db(True) as db:
                jobs = [
                    jid
                    for jid in jobs
                    if db.execute("SELECT 1 FROM jobs WHERE id=? AND status='gpu_running'", (jid,)).fetchone()
                ]
                if not jobs:
                    db.execute("DELETE FROM gpu_batch WHERE id=?", (batch,))
                    return
                files = {jid: jid + ".m4a" for jid in jobs}
                # 仅附带本批次领取凭据和公开 CA，无手机或协调器访问令牌。
                args = repr((files, url, ca, batch, ticket)) if url else repr((files,))
                (folder / "transcribe.py").write_text(src + "\nrun(*" + args + ")\n")
                if not db.execute(
                    "UPDATE gpu_batch SET stage='submitted',jobs=? WHERE id=? AND stage='data'",
                    (json.dumps(jobs), batch),
                ).rowcount:
                    return
                if ticket:
                    db.execute("INSERT INTO gpu_dispatch(batch,ticket) VALUES(?,?)", (batch, ticket))
            cli("kernels", "push", "-p", str(folder), "--accelerator", "NvidiaTeslaT4", "--timeout", "7200")
            return
        status = cli("kernels", "status", kernel + "/1").upper()
        if "KERNELWORKERSTATUS.COMPLETE" in status:
            cli(
                "kernels",
                "output",
                kernel + "/1",
                "-p",
                str(folder),
                "-q",
                "--file-pattern",
                r"^transcripts\.json$",
            )
            ingest(q, batch, jobs, json.loads((folder / "transcripts.json").read_text()))
        elif any("KERNELWORKERSTATUS." + s in status for s in ("ERROR", "CANCEL", "FAIL")):
            with q.db(True) as db:
                db.executemany(
                    "UPDATE jobs SET status='failed',error='gpu_failed',updated=? WHERE id=? AND status='gpu_running'",
                    [(time.time(), j) for j in jobs],
                )
                db.execute("DELETE FROM gpu_batch WHERE id=?", (batch,))


def cli_failure(exc):
    # 命令参数、标准输出和错误输出可能包含凭证和私有地址，只取白名单字段。
    if not isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        return "unknown", None, None
    command = exc.cmd
    op = "_".join(command[1:3]) if isinstance(command, (list, tuple)) else ""
    if op not in ("datasets_create", "datasets_status", "kernels_push", "kernels_status", "kernels_output"):
        op = "unknown"
    output = f"{exc.stderr} {exc.stdout}"
    status = re.search(
        r"\b([45]\d{2})(?: (?:Client|Server) Error| - |: (?:Forbidden|Not Found|Unauthorized|Too Many Requests))",
        output,
    )
    cause = re.search(
        r"\b(SSLError|ConnectTimeout|ReadTimeout|TimeoutError|NameResolutionError|ConnectionError|PermissionError)\b",
        output,
    )
    return op, status[1] if status else None, cause[1] if cause else None


def run_gpu(q, stop, owner, scanning):
    # GPU 上传和轮询使用独立连接，不继承关注接口的 Cookie，也不占用扫描计时器。
    with httpx.Client(
        headers={"User-Agent": "Mozilla/5.0 Chrome/130.0.0.0 Safari/537.36"}, trust_env=False
    ) as client:
        failures = 0
        while not stop.is_set():
            delay = 60
            if not scanning.is_set():
                try:
                    advance(client, q, owner)
                except (
                    sqlite3.Error,
                    subprocess.SubprocessError,
                    OSError,
                    KeyError,
                    TypeError,
                    ValueError,
                    httpx.HTTPError,
                ) as exc:
                    if not failures:
                        episode = secrets.token_hex(6)
                    failures += 1
                    delay = min(300, 60 * 2 ** min(failures - 1, 3))
                    op, status, cause = cli_failure(exc)
                    log.error(
                        "GPU 批次暂未完成 type=%s op=%s http=%s exit=%s group=%s retry=%s cause=%s",
                        type(exc).__name__, op, status, getattr(exc, "returncode", None), episode, delay, cause,
                    )
                else:
                    if failures:
                        log.info("GPU 轮询恢复 group=%s", episode)
                        failures = 0
            stop.wait(delay)
