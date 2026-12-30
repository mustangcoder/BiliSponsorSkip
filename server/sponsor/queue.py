"""一个协调进程维护 SQLite，任意数量的远端进程用短租约领取任务。"""

import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .detection import Utterance

TTL = 7 * 86400
TEXT_TTL = 3600


class VideoMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str | None = Field(None, max_length=150)
    author: str | None = Field(None, max_length=60)
    mid: str | None = Field(None, pattern=r"^[1-9][0-9]{0,18}$")

    @field_validator("title", "author")
    @classmethod
    def clean_text(cls, value):
        if value is None:
            return None
        return " ".join(value.replace("\x00", "").split()) or None


def save_info(db, records):
    """仅保存视频公开信息，缺失的字段不能覆盖已有值。"""
    db.executemany(
        """
        INSERT INTO video_info(video,title,author,mid,published) VALUES(?,?,?,?,?)
        ON CONFLICT(video) DO UPDATE SET
            title=coalesce(excluded.title,title), author=coalesce(excluded.author,author),
            mid=coalesce(excluded.mid,mid), published=coalesce(excluded.published,published)
    """,
        records,
    )


class GpuStart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    batch: str = Field(pattern=r"^[0-9a-f]{20}$")
    ticket: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


class Queue:
    def __init__(self, path):
        self.path = path
        self._dispatch_lock = threading.Lock()
        self._running = set()
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS watch_state (uid TEXT PRIMARY KEY, scanned INTEGER);
                CREATE TABLE IF NOT EXISTS watch_pending (
                    uid TEXT, video TEXT, published INTEGER, PRIMARY KEY(uid,video)
                );
                CREATE TABLE IF NOT EXISTS video_info (
                    video TEXT PRIMARY KEY, title TEXT, author TEXT, mid TEXT, published INTEGER,
                    unavailable INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS watch_runs (
                    id INTEGER PRIMARY KEY, uid TEXT NOT NULL, started INTEGER NOT NULL,
                    since INTEGER, finished INTEGER, kind TEXT NOT NULL, status TEXT NOT NULL,
                    stats TEXT NOT NULL DEFAULT '{}', error TEXT
                );
                CREATE INDEX IF NOT EXISTS watch_by_time ON watch_runs(started);
                CREATE TABLE IF NOT EXISTS watch_items (
                    run INTEGER REFERENCES watch_runs(id), video TEXT NOT NULL, cid TEXT NOT NULL,
                    decision TEXT NOT NULL, reason TEXT, retry INTEGER NOT NULL,
                    PRIMARY KEY(run,video,cid)
                );
                CREATE TABLE IF NOT EXISTS gpu_batch (
                    id TEXT PRIMARY KEY, stage TEXT NOT NULL, jobs TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, video TEXT, cid TEXT, duration INTEGER,
                    status TEXT, created INTEGER, updated INTEGER, processed INTEGER DEFAULT 0,
                    segments TEXT DEFAULT '[]', error TEXT, UNIQUE(video,cid)
                );
                CREATE TABLE IF NOT EXISTS playback_counts (
                    at INTEGER PRIMARY KEY, requests INTEGER NOT NULL, hits INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metric_epochs (
                    name TEXT PRIMARY KEY, started INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS playback_requests (
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, device TEXT NOT NULL,
                    video TEXT NOT NULL, cid TEXT, page INTEGER, job TEXT,
                    outcome TEXT NOT NULL, code INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS requests_by_time ON playback_requests(at);
                CREATE INDEX IF NOT EXISTS playback_reuse ON playback_requests(job) WHERE outcome='reused';
                CREATE UNIQUE INDEX IF NOT EXISTS request_creator ON playback_requests(job)
                    WHERE outcome='created';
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

            # 同一份迁移同时覆盖新库和旧库，已有任务不能从日志还原创建入口。
            db.execute("BEGIN IMMEDIATE")
            fields = {r["name"] for r in db.execute("PRAGMA table_info(playback_requests)")}
            for name in ("reason", "community", "community_detail"):
                if name not in fields:
                    db.execute(f"ALTER TABLE playback_requests ADD COLUMN {name} TEXT")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
            if "origin" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
            if "engine" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN engine TEXT NOT NULL DEFAULT '—'")
            if "origin" not in columns and "engine" not in columns:
                # 旧版只有关注扫描能创建 GPU 队列任务。已完成或转 CPU 的旧任务无法区分。
                db.execute(
                    """UPDATE jobs SET origin='batch',engine='GPU'
                       WHERE status IN ('gpu_wait','gpu_running','gpu_analyze')"""
                )
            # 每次失败独立留档，不随 jobs 的去重窗口、分片和临时音频一起清理。
            db.execute("""
                CREATE TABLE IF NOT EXISTS job_failures (
                    job TEXT PRIMARY KEY, video TEXT NOT NULL, cid TEXT NOT NULL, failed INTEGER NOT NULL,
                    error TEXT, origin TEXT, engine TEXT, retry_job TEXT, retried INTEGER, detail TEXT
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS retry_lookup ON job_failures(video,cid) WHERE retry_job IS NULL"
            )
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS record_failure AFTER UPDATE OF status ON jobs
                WHEN NEW.status='failed' AND OLD.status!='failed'
                BEGIN
                    INSERT OR IGNORE INTO job_failures(job,video,cid,failed,error,origin,engine)
                    VALUES(NEW.id,NEW.video,NEW.cid,CAST(NEW.updated AS INTEGER),NEW.error,NEW.origin,NEW.engine);
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS record_retry AFTER INSERT ON jobs
                BEGIN
                    UPDATE job_failures SET retry_job=NEW.id,retried=NEW.created
                    WHERE video=NEW.video AND cid=NEW.cid AND retry_job IS NULL;
                END
            """)
            db.execute("""
                INSERT OR IGNORE INTO job_failures(job,video,cid,failed,error,origin,engine)
                SELECT id,video,cid,CAST(updated AS INTEGER),error,origin,engine FROM jobs WHERE status='failed'
            """)
            # 首行记录统计起点，区分未采集和零请求。重启不重置。
            db.execute(
                "INSERT INTO playback_counts SELECT ?,0,0 WHERE NOT EXISTS (SELECT 1 FROM playback_counts)",
                (int(time.time()),),
            )

            db.execute(
                "INSERT OR IGNORE INTO metric_epochs VALUES('devices',?)", (int(time.time()),)
            )

    def record_playback(self, at, hit, *, event=None, info=None):
        with self.db(True) as db:
            db.execute(
                """INSERT INTO playback_counts(at,requests,hits) VALUES(?,1,?)
                   ON CONFLICT(at) DO UPDATE SET requests=requests+1,hits=hits+excluded.hits""",
                (at, int(hit)),
            )
            if event is not None:
                # 社区命中不创建任务，视频信息和请求明细一起落库。
                if info and (info.title or info.author or info.mid):
                    save_info(db, [(event["video"], info.title, info.author, info.mid, None)])
                db.execute(
                    """INSERT INTO playback_requests(
                           at,device,video,cid,page,job,outcome,code,reason,community,community_detail
                       ) VALUES(
                           :at,:device,:video,:cid,:page,:job,:outcome,:code,:reason,:community,:community_detail
                       )""",
                    {"at": at, "reason": None, "community": None, "community_detail": None, **event},
                )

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
        return self._response(row)

    @staticmethod
    def _response(row):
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
        db.execute("UPDATE jobs SET status='queued',engine='CPU',updated=? WHERE id=?", (time.time(), job))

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

    def unavailable(self, video, cid=None):
        # 分 P 列表的 404 影响整个稿件。播放接口只影响对应 CID，复用持久失败记录。
        with self.db() as db:
            row = db.execute(
                """SELECT 1 FROM video_info WHERE video=? AND unavailable=1
                   UNION ALL
                   SELECT 1 FROM job_failures WHERE video=? AND cid=?
                       AND error='video_unavailable' AND retry_job IS NULL LIMIT 1""",
                (video, video, cid),
            ).fetchone()
            return row is not None

    @staticmethod
    def mark_unavailable(db, video):
        db.execute(
            """INSERT INTO video_info(video,unavailable) VALUES(?,1)
               ON CONFLICT(video) DO UPDATE SET unavailable=1""",
            (video,),
        )
        db.execute("DELETE FROM watch_pending WHERE video=?", (video,))
        db.execute(
            """UPDATE jobs SET status='failed',error='video_unavailable',updated=?
               WHERE video=? AND status='gpu_wait'""",
            (time.time(), video),
        )

    def cached(self, video, cid, *, playback=False):
        with self.db(playback) as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE video=? AND cid=? AND status!='failed'",
                (video, cid),
            ).fetchone()
            if row and playback:
                self._foreground(db, row["id"], row["status"])
            return self._response(row)

    def submit(self, video, cid, seconds, *, gpu=False, playback=False):
        result, _ = self.submit_with_creation(video, cid, seconds, gpu=gpu, playback=playback)
        return result

    def submit_with_creation(self, video, cid, seconds, *, gpu=False, playback=False):
        with self.db(True) as db:
            job, created = self.enqueue(db, video, cid, seconds, gpu=gpu, playback=playback)
            # 在同一事务内返回提交时的状态，避免把首次提交误记为缓存命中。
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            return self._response(row), created

    def enqueue(self, db, video, cid, seconds, *, gpu=False, playback=False):
        # 扫描记录和任务创建共用事务；并发播放先入队时，扫描按复用计数。
        now = int(time.time())
        db.execute(
            "DELETE FROM jobs WHERE (status='failed' AND updated<?) OR (status='transcribed' AND updated<?)",
            (now - 60, now - TEXT_TTL),
        )
        row = db.execute("SELECT id,status FROM jobs WHERE video=? AND cid=?", (video, cid)).fetchone()
        if row:
            job = row["id"]
        else:
            if not gpu and (
                db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','transcribing')").fetchone()[
                    0
                ]
                >= 12
            ):
                raise OverflowError("任务队列已满")
            job = secrets.token_hex(16)
            db.execute(
                """INSERT INTO jobs(id,video,cid,duration,status,created,updated,origin,engine)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    job,
                    video,
                    cid,
                    seconds * 1000,
                    "gpu_wait" if gpu else "queued",
                    now,
                    now,
                    "batch" if gpu else "realtime",
                    "GPU" if gpu else "CPU",
                ),
            )
        if playback and not gpu:
            self._foreground(db, job, row["status"] if row else "queued")
        return job, row is None

    def expire(self):
        with self.db(True) as db:
            db.execute(
                "DELETE FROM jobs WHERE (status='failed' AND updated<?) OR (status='transcribed' AND updated<?)",
                (time.time() - TTL, time.time() - TEXT_TTL),
            )

    @contextmanager
    def reserve(self, *, stage, asr_only):
        # 单协调进程内只锁定选取和登记。下载、模型请求及结果写入不持有调度锁。
        with self._dispatch_lock:
            job = self.next_job(stage=stage, asr_only=asr_only, exclude=self._running)
            if job:
                self._running.add(job["id"])
        try:
            yield job
        finally:
            if job:
                with self._dispatch_lock:
                    self._running.remove(job["id"])

    def next_job(self, *, stage="any", asr_only=False, exclude=()):
        with self.db() as db:
            # 空位释放时按当前播放、就绪的实时转录、播放请求复用的 GPU 任务、普通批量排序。
            rows = db.execute(
                """
                SELECT jobs.*, id IS (SELECT job FROM foreground) AS is_foreground,
                       CASE WHEN status='gpu_analyze' THEN EXISTS (
                           SELECT 1 FROM playback_requests WHERE outcome='reused' AND job=jobs.id
                       ) ELSE 0 END AS reused,
                       CASE WHEN status='transcribing' THEN
                           (SELECT min(start) FROM chunks WHERE job=jobs.id AND lines IS NULL)
                       END AS gap
                FROM jobs
                WHERE (:media AND status='queued'
                       AND (SELECT count(*) FROM jobs WHERE status='transcribing')<2)
                   OR (:analysis AND status IN ('transcribing','gpu_analyze'))
                ORDER BY is_foreground DESC, status='transcribing' DESC, reused DESC,
                         status='gpu_analyze' DESC, rowid
                """,
                {"media": stage in ("media", "any"), "analysis": stage in ("analysis", "any")},
            )
            for job in rows:
                if job["id"] in exclude:
                    continue
                if job["status"] != "transcribing":
                    return job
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
                "UPDATE jobs SET status='transcribing',engine='CPU',duration=?,updated=? WHERE id=?",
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

    def fail(self, job, error, *, detail=None):
        with self.db(True) as db:
            db.execute(
                "UPDATE jobs SET status='failed',error=?,updated=? WHERE id=?", (error, time.time(), job)
            )
            if detail:
                db.execute("UPDATE job_failures SET detail=? WHERE job=?", (detail, job))
            db.execute("DELETE FROM chunks WHERE job=?", (job,))
