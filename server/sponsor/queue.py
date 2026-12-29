"""一个协调进程维护 SQLite，任意数量的远端进程用短租约领取任务。"""

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager

from pydantic import BaseModel, ConfigDict, Field

from .detection import Utterance

TTL = 7 * 86400
TEXT_TTL = 3600


class GpuStart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    batch: str = Field(pattern=r"^[0-9a-f]{20}$")
    ticket: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


class Queue:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS watch_state (uid TEXT PRIMARY KEY, scanned INTEGER);
                CREATE TABLE IF NOT EXISTS watch_pending (
                    uid TEXT, video TEXT, published INTEGER, PRIMARY KEY(uid,video)
                );
                CREATE TABLE IF NOT EXISTS gpu_batch (
                    id TEXT PRIMARY KEY, stage TEXT NOT NULL, jobs TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, video TEXT, cid TEXT, duration INTEGER,
                    status TEXT, created INTEGER, updated INTEGER, processed INTEGER DEFAULT 0,
                    segments TEXT DEFAULT '[]', error TEXT, UNIQUE(video,cid)
                );
                CREATE TABLE IF NOT EXISTS foreground (
                    slot INTEGER PRIMARY KEY CHECK(slot=1), job TEXT REFERENCES jobs(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS gpu_dispatch (
                    batch TEXT PRIMARY KEY REFERENCES gpu_batch(id) ON DELETE CASCADE,
                    ticket TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS by_status ON jobs(status);
                CREATE TABLE IF NOT EXISTS chunks (
                    job TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                    start INTEGER, end INTEGER, audio BLOB, lines TEXT,
                    lease TEXT UNIQUE, deadline REAL DEFAULT 0, tries INTEGER DEFAULT 0,
                    PRIMARY KEY(job,start)
                );
                CREATE INDEX IF NOT EXISTS unfinished ON chunks(start,deadline) WHERE lines IS NULL;
            """)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def get(self, job):
        with self.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if not row or (row["status"] == "transcribed" and row["updated"] < time.time() - TEXT_TTL):
            return None
        return {
            "jobId": row["id"],
            "videoId": row["video"],
            "cid": row["cid"],
            "durationMs": row["duration"],
            "processedMs": row["processed"],
            "status": "queued" if row["status"].startswith("gpu_") else row["status"],
            "segments": json.loads(row["segments"]),
            "error": row["error"],
        }

    def _foreground(self, db, job, status):
        if status in ("ready", "failed", "transcribed"):
            return
        db.execute("INSERT OR REPLACE INTO foreground VALUES(1,?)", (job,))
        if status not in ("gpu_wait", "gpu_running"):
            return
        if status == "gpu_running":
            # 已提交的旧脚本没有领取协议，不能抢占。已被 GPU 领取的整批也不能再转走。
            safe = db.execute(
                """
                SELECT 1 FROM gpu_batch b JOIN json_each(b.jobs) j
                LEFT JOIN gpu_dispatch d ON b.id=d.batch
                WHERE j.value=? AND (b.stage='data' OR d.claimed=0)
            """,
                (job,),
            ).fetchone()
            if not safe:
                return
        db.execute("UPDATE jobs SET status='queued',updated=? WHERE id=?", (time.time(), job))

    def claim_gpu(self, batch, ticket):
        # 手机播放和 GPU 启动对同一个数据库串行写入。领取之后名单不再变化，丢包重试可复用。
        with self.db(True) as db:
            row = db.execute(
                """SELECT b.jobs,d.ticket,d.claimed FROM gpu_batch b
                            JOIN gpu_dispatch d ON b.id=d.batch WHERE b.id=? AND b.stage='submitted'""",
                (batch,),
            ).fetchone()
            if row is None or not secrets.compare_digest(row["ticket"], ticket):
                return None
            if row["claimed"]:
                return json.loads(row["jobs"])
            jobs = [
                v[0]
                for v in db.execute(
                    """SELECT j.id FROM json_each(?) a JOIN jobs j ON j.id=a.value
                            WHERE j.status='gpu_running' ORDER BY a.key""",
                    (row["jobs"],),
                )
            ]
            db.execute("UPDATE gpu_batch SET jobs=? WHERE id=?", (json.dumps(jobs), batch))
            db.execute("UPDATE gpu_dispatch SET claimed=1 WHERE batch=?", (batch,))
            return jobs

    def cached(self, video, cid, *, playback=False):
        with self.db(playback) as db:
            row = db.execute(
                "SELECT id,status FROM jobs WHERE video=? AND cid=? AND status!='failed'",
                (video, cid),
            ).fetchone()
            if row and playback:
                self._foreground(db, row["id"], row["status"])
        return self.get(row["id"]) if row else None

    def submit(self, video, cid, seconds, *, gpu=False, playback=False):
        now = int(time.time())
        with self.db(True) as db:
            db.execute(
                "DELETE FROM jobs WHERE (status='failed' AND updated<?) OR (status='transcribed' AND updated<?)",
                (now - 60, now - TEXT_TTL),
            )
            row = db.execute("SELECT id,status FROM jobs WHERE video=? AND cid=?", (video, cid)).fetchone()
            if row:
                job = row["id"]
            else:
                if not gpu and (
                    db.execute(
                        "SELECT count(*) FROM jobs WHERE status IN ('queued','transcribing')"
                    ).fetchone()[0]
                    >= 12
                ):
                    raise OverflowError("任务队列已满")
                job = secrets.token_hex(16)
                db.execute(
                    "INSERT INTO jobs(id,video,cid,duration,status,created,updated) VALUES(?,?,?,?,?,?,?)",
                    (job, video, cid, seconds * 1000, "gpu_wait" if gpu else "queued", now, now),
                )
            if playback and not gpu:
                self._foreground(db, job, row["status"] if row else "queued")
        return self.get(job)

    def expire(self):
        with self.db(True) as db:
            db.execute(
                "DELETE FROM jobs WHERE (status='failed' AND updated<?) OR (status='transcribed' AND updated<?)",
                (time.time() - TTL, time.time() - TEXT_TTL),
            )

    def next_job(self, *, asr_only=False):
        with self.db() as db:
            # 每个任务只取第一个缺口。其他视频仍可以转录、分析或返回结果。
            current = db.execute("SELECT jobs.* FROM foreground JOIN jobs ON job=id WHERE slot=1").fetchone()
            active = db.execute("""
                SELECT jobs.*, (SELECT min(start) FROM chunks
                   WHERE job=jobs.id AND lines IS NULL) AS gap
                FROM jobs WHERE status='transcribing' ORDER BY id IS (SELECT job FROM foreground) DESC,rowid
            """).fetchall()
            if current and (
                current["status"] == "gpu_analyze" or (current["status"] == "queued" and len(active) < 2)
            ):
                return current
            for job in active:
                # 5 分钟以内的正片可一次读完，避免把半段教程误当植入或重复发送同一段。
                step = 240000 if job["processed"] else 90000
                if not asr_only and job["duration"] <= 300000:
                    step = job["duration"]
                if (
                    job["gap"] is None
                    or job["gap"] - job["processed"] >= step
                    or time.time() - job["updated"] > 300
                ):
                    return job
            if current and current["status"] == "transcribing":
                return None
            analysis = db.execute(
                "SELECT * FROM jobs WHERE status='gpu_analyze' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if analysis:
                return analysis
            if len(active) < 2:
                return db.execute(
                    "SELECT * FROM jobs WHERE status='queued' ORDER BY rowid LIMIT 1"
                ).fetchone()
            return None

    def publish(self, job, chunks):
        with self.db(True) as db:
            duration = 0
            for start, end, pcm in chunks:
                if start != duration or end <= start:
                    raise ValueError("音频分片不连续")
                db.execute("INSERT INTO chunks(job,start,end,audio) VALUES(?,?,?,?)", (job, start, end, pcm))
                duration = end
            if not duration:
                raise ValueError("音频为空")
            db.execute(
                "UPDATE jobs SET status='transcribing',duration=?,updated=? WHERE id=?",
                (duration, time.time(), job),
            )

    def claim(self, now):
        with self.db(True) as db:
            row = db.execute(
                """SELECT job,start,end,audio,tries FROM chunks WHERE lines IS NULL
                              AND deadline<=? ORDER BY job IS (SELECT job FROM foreground) DESC,start LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                return None
            if row["tries"] >= 3:
                db.execute("DELETE FROM chunks WHERE job=?", (row["job"],))
                db.execute(
                    "UPDATE jobs SET status='failed',error='worker_timeout',updated=? WHERE id=?",
                    (time.time(), row["job"]),
                )
                return None
            lease = secrets.token_hex(16)
            db.execute(
                "UPDATE chunks SET lease=?,deadline=?,tries=tries+1 WHERE job=? AND start=?",
                (lease, now + 90, row["job"], row["start"]),
            )
            return {
                "lease": lease,
                "job": row["job"],
                "start": row["start"],
                "audio": row["audio"],
                "duration": row["end"] - row["start"],
            }

    def complete(self, lease, lines, now):
        with self.db(True) as db:
            chunk = db.execute(
                "SELECT job,start,end FROM chunks WHERE lease=? AND deadline>?", (lease, now)
            ).fetchone()
            if not chunk:
                return False
            offset = chunk["start"]
            prev = 0
            values = []
            for line in lines:
                if line.start < prev or line.end + offset > chunk["end"]:
                    raise ValueError("时间戳超出分片或顺序错误")
                values.append([line.start + offset, line.end + offset, line.text])
                prev = line.end
            db.execute(
                "UPDATE chunks SET lines=?,audio=NULL,lease=NULL WHERE lease=?",
                (json.dumps(values, ensure_ascii=False), lease),
            )
            db.execute("UPDATE jobs SET updated=? WHERE id=?", (time.time(), chunk["job"]))
            return True

    def prefix(self, job):
        end = 0
        lines = []
        with self.db() as db:
            for row in db.execute("SELECT end,lines FROM chunks WHERE job=? ORDER BY start", (job,)):
                if row["lines"] is None:
                    return end, lines, False
                lines.extend(Utterance(start=s, end=e, text=t) for s, e, t in json.loads(row["lines"]))
                end = row["end"]
        return end, lines, True

    def update(self, job, end, segments, done, *, keep_text=False):
        status = ("transcribed" if keep_text else "ready") if done else "transcribing"
        with self.db(True) as db:
            db.execute(
                """UPDATE jobs SET processed=?,segments=?,status=?,updated=?
                          WHERE id=? AND status IN ('transcribing','gpu_analyze')""",
                (end, json.dumps(segments), status, time.time(), job),
            )
            if done and not keep_text:
                db.execute("DELETE FROM chunks WHERE job=?", (job,))

    def fail(self, job, error):
        with self.db(True) as db:
            db.execute(
                "UPDATE jobs SET status='failed',error=?,updated=? WHERE id=?", (error, time.time(), job)
            )
            db.execute("DELETE FROM chunks WHERE job=?", (job,))
