"""每批独立的私有数据集和 GPU 脚本。单个协调进程串行派发，重启后接续查询。"""

import json
import logging
import os
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .detection import Utterance
from .media import SourceError, audio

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
        dest = folder / (jid + ".m4a")
        try:
            audio(client, row["video"], row["cid"], dest)
        except (httpx.HTTPError, SourceError, ValueError, TypeError, KeyError) as exc:
            dest.unlink(missing_ok=True)
            with q.db(True) as db:
                if time.time() - row["created"] >= 86400:
                    db.execute(
                        "UPDATE jobs SET status='failed',error='media_failed',updated=? WHERE id=?",
                        (time.time(), jid),
                    )
                else:
                    db.execute("UPDATE jobs SET updated=? WHERE id=?", (time.time() + 1800, jid))
            log.warning("批量音频下载失败 type=%s", type(exc).__name__)
            continue
        size += dest.stat().st_size
        if size > 1536 * 1024 * 1024:
            dest.unlink()
            break
        jobs.append(jid)
        total += row["duration"]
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
        db.execute("INSERT INTO gpu_batch VALUES(?, 'data', ?)", (batch, json.dumps(jobs)))
        db.executemany("UPDATE jobs SET status='gpu_running' WHERE id=?", [(i,) for i in jobs])


def ingest(q, batch, jobs, output):
    if not output.get("gpu") or set(output["jobs"]) != set(jobs):
        raise ValueError("GPU 回执与批次不匹配")
    with q.db(True) as db:
        for jid in jobs:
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
                "UPDATE jobs SET status='gpu_analyze',duration=?,updated=? WHERE id=?",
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
            files = {jid: jid + ".m4a" for jid in jobs}
            (folder / "transcribe.py").write_text(src + "\nrun(" + json.dumps(files) + ")\n")
            # 先记下投递意图。回包丢失时只查该唯一版本，绝不在排队中重复投递。
            with q.db(True) as db:
                db.execute("UPDATE gpu_batch SET stage='submitted' WHERE id=?", (batch,))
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
                    "UPDATE jobs SET status='failed',error='gpu_failed',updated=? WHERE id=?",
                    [(time.time(), j) for j in jobs],
                )
                db.execute("DELETE FROM gpu_batch WHERE id=?", (batch,))


def run_gpu(q, stop, owner, scanning):
    # GPU 上传和轮询使用独立连接，不继承关注接口的 Cookie，也不占用扫描计时器。
    with httpx.Client(
        headers={"User-Agent": "Mozilla/5.0 Chrome/130.0.0.0 Safari/537.36"}, trust_env=False
    ) as client:
        while not stop.is_set():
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
                    log.error("GPU 批次暂未完成 type=%s", type(exc).__name__)
            stop.wait(60)
