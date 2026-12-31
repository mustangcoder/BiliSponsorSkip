"""从协调器单向导出看板快照。网页进程没有业务库、日志或凭证的读取权限。"""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

DB = "file:/var/lib/bss-asr/jobs?mode=ro"
TARGET = Path("/var/lib/bss-metrics")
WORKERS = ("colo", "rack", "alt")


def command(*args, timeout=12):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout).stdout


def read_logs(lines):
    errors, claims = [], []
    groups = {}
    last_missing = None
    for line in lines:
        try:
            at = int(float(line.split()[0]))
        except (ValueError, IndexError):
            continue
        group = re.search(r"\bgroup=([0-9a-f]{12})\b", line)
        if "GPU 轮询恢复" in line and group:
            for event in groups.pop(group[1], []):
                event["recoveredAt"] = at
        elif "B站请求失败 path=playurl code=-404" in line:
            last_missing = at
        elif "claim job=" in line:
            item = re.search(r"worker=(colo|rack|alt) start=\d+ ms=(\d+)", line)
            if item:
                claims.append([at, item[1], int(item[2])])
        elif any(
            t in line
            for t in (
                "GPU 批次暂未完成",
                "批量音频下载失败",
                "超过五分钟未收到转录",
            )
        ):
            stage = (
                "节点超时"
                if "超过五分钟" in line
                else "批量音频下载"
                if "批量音频" in line
                else "Kaggle 批次"
            )
            detail = re.search(r"type=([A-Za-z0-9_]+)", line)
            status = re.search(r"http=(\d{3})", line)
            reason = (detail[1] if detail else "Timeout") + (" · HTTP " + status[1] if status else "")
            event = {"at": at, "stage": stage, "reason": reason}
            if stage == "Kaggle 批次" and group:
                event["group"] = group[1]
                groups.setdefault(group[1], []).append(event)
                op = re.search(r"\bop=(datasets_create|datasets_status|kernels_push|kernels_status|kernels_output)\b", line)
                if op:
                    event["op"] = op[1]
                cause = re.search(r"\bcause=([A-Za-z]{1,32}(?:Error|Timeout))\b", line)
                if cause:
                    event["reason"] = cause[1]
                for field in ("exit", "retry"):
                    value = re.search(rf"\b{field}=(-?\d{{1,5}})\b", line)
                    if value:
                        event[field] = int(value[1])
            if stage == "批量音频下载":
                part = re.search(r"\bvideo=(BV[a-zA-Z0-9]{10}) cid=(\d{1,19})\b", line)
                if part:
                    event["part"] = part[1] + " · CID " + part[2]
                if "code=-404" in line:
                    event["reason"] = "B 站播放接口返回 -404"
                elif not part and reason == "SourceError" and last_missing is not None and 0 <= at - last_missing <= 1:
                    event["reason"] = "SourceError · 同期播放接口返回 -404"
                last_missing = None
            errors.append(event)
    return errors, claims


def gpu_status(batch):
    if batch["stage"] != "submitted":
        return "数据准备中"
    if not re.fullmatch("[0-9a-f]{20}", batch["id"]):
        return "状态未知"
    owner = os.environ.get("WATCH_KAGGLE_OWNER", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", owner):
        return "未配置 Kaggle 账号"
    try:
        pid = command("systemctl", "show", "bss-api", "-p", "MainPID", "--value").strip()
        result = command(
            "nsenter",
            "-t",
            pid,
            "-m",
            "--",
            "runuser",
            "-u",
            "bss-api",
            "--",
            "env",
            "HOME=/var/lib/bss-asr",
            "KAGGLE_CONFIG_DIR=/var/lib/bss-asr/.kaggle",
            "/opt/bili-sponsor-asr/.kaggle-venv/bin/kaggle",
            "kernels",
            "status",
            f"{owner}/bss-asr-{batch['id']}/1",
            timeout=15,
        )
        for name, label in {
            "QUEUED": "排队中",
            "RUNNING": "转录中",
            "COMPLETE": "等待回收",
            "ERROR": "执行失败",
            "CANCEL": "已取消",
        }.items():
            if "KernelWorkerStatus." + name in result:
                return label
    except (OSError, subprocess.SubprocessError):
        pass
    return "状态未知"


def scan_history(db, start, end):
    runs = {}
    for row in db.execute(
        """
        SELECT id,started AS at,since,finished,kind,status,error,stats
        FROM watch_runs WHERE started>=? AND started<? ORDER BY started,id
    """,
        (start, end),
    ):
        run = dict(row)
        run.update(json.loads(run.pop("stats")))
        run["items"] = []
        runs[run["id"]] = run
    deferred = {}
    for row in db.execute(
        """
        SELECT r.uid,i.run,i.video,i.cid,i.decision,i.reason,i.retry,
               v.title,v.author,v.mid,v.published,v.unavailable
        FROM watch_runs r JOIN watch_items i ON i.run=r.id
        LEFT JOIN video_info v ON v.video=i.video
        WHERE r.started>=? AND r.started<? ORDER BY i.run,v.published DESC,i.video,i.cid
    """,
        (start, end),
    ):
        item = dict(row)
        run = runs[item.pop("run")]
        key = (item.pop("uid"), item["video"], item["cid"])
        if item["decision"] == "deferred":
            deferred.setdefault(key, []).append(item)
        elif item["retry"] and item["decision"] != "pending":
            for old in deferred.pop(key, []):
                old.update(retryAt=run["at"], retryDecision=item["decision"])
        run["items"].append(item)
    return list(runs.values())


def archive_scans(db, cutoff, directory):
    # 把已离开近期窗口的完整北京时间自然日单独导出。网页只读导出文件。
    days = db.execute(
        """
        SELECT DISTINCT (started+28800)/86400*86400-28800 FROM watch_runs WHERE started<?
    """,
        (cutoff,),
    )
    for (day,) in days:
        name = time.strftime("%Y-%m-%d", time.gmtime(day + 28800))
        target = directory / ("scans-" + name + ".json")
        if target.exists():
            continue
        rows = scan_history(db, day, day + 86400)
        if any(row["status"] == "running" for row in rows):
            continue
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
        temp.chmod(0o640)
        temp.replace(target)


def read_jobs(db, since=None):
    jobs = []
    for row in db.execute(
        """SELECT j.id,j.video,j.cid,j.duration,j.status,j.created,j.updated,j.processed,j.segments,j.error,
                    j.origin,j.engine AS source,c.device AS creator,v.title,v.author,v.mid,v.published,v.unavailable
             FROM jobs j LEFT JOIN video_info v ON v.video=j.video
             LEFT JOIN playback_requests c ON c.job=j.id AND c.outcome='created'
             WHERE ? IS NULL OR j.status NOT IN ('ready','failed','transcribed') OR j.updated>=?
             ORDER BY j.updated DESC""",
        (since, since),
    ):
        j = dict(row)
        jid = j.pop("id")
        j["ref"] = hashlib.sha256(jid.encode()).hexdigest()[:12]
        j["ads"] = [
            [s["startMs"], s["endMs"]] for s in json.loads(j.pop("segments")) if s["category"] == "sponsor"
        ]
        j["updated"] = int(j["updated"])
        jobs.append(j)
    return jobs


def progress(db_uri=DB):
    # 仅查询任务和展示字段。最近结束的任务覆盖两次完整快照之间的状态变化。
    with closing(sqlite3.connect(db_uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        at = time.time_ns() // 1_000_000
        jobs = read_jobs(db, at // 1000 - 300)
        return {"taskAt": at, "jobs": jobs}


def link_retries(requests):
    # 按请求时间倒序关联，同一设备类型、同一 BV/CID 的五分钟窗口内才视为重试。
    # 保留每次请求自己的 HTTP 结果，不改变请求数、任务来源或命中率。
    accepted, failed = {}, {}
    for row in requests:
        job = row.pop("job")
        row["ref"] = hashlib.sha256(job.encode()).hexdigest()[:12] if job else None
        if row["code"] == 503 and not row.get("reason"):
            row["reason"] = "community_unavailable"
        if not row["cid"] or row["device"] not in ("phone", "tv"):
            continue
        key = (row["device"], row["video"], row["cid"])
        if row["outcome"] in ("error", "failed"):
            later = accepted.get(key)
            if not later or later["at"] - row["at"] > 300:
                later = failed.get(key)
            if later and later["at"] - row["at"] <= 300:
                row["retry"] = {k: later[k] for k in ("at", "outcome", "status", "ref", "code")}
            failed[key] = row
        else:
            accepted[key] = row


def route_stats(now, path=Path("/var/lib/bss-phone/routes.sqlite3")):
    # 按设备实际发起时间聚合，补报时间只用于判断数据新鲜度。快照不带事件标识。
    day = 86400
    midnight = (now + 28800) // day * day - 28800
    windows = {
        "last": (midnight - 21600, min(now, midnight + 21600)),
        "today": (midnight, now),
        "day": (now - day, now),
        "week": (now - 7 * day, now),
    }
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            result = {"received": dict(db.execute("SELECT device,MAX(received) FROM attempts GROUP BY device"))}
            for key, bounds in windows.items():
                result[key] = [
                    list(row) for row in db.execute(
                        """SELECT device,line,action,result,COUNT(*),SUM(elapsed),SUM(switched)
                           FROM attempts WHERE at>=? AND at<? GROUP BY device,line,action,result""",
                        bounds,
                    )
                ]
            return result
    except sqlite3.Error:
        # 线路库不可用时其余看板仍应正常刷新。
        return None


def snapshot(archive=None):
    now = int(time.time())
    try:
        logs = command(
            "journalctl",
            "-u",
            "bss-api",
            "--since",
            "@" + str(now - 8 * 86400),
            "--no-pager",
            "-o",
            "short-unix",
            "-g",
            "claim job=|GPU 批次暂未完成|GPU 轮询恢复|批量音频下载失败|B站请求失败 path=playurl code=-404|超过五分钟未收到转录",
        )
    except (OSError, subprocess.SubprocessError):
        # 日志只补充运行异常与节点领取量，不能阻止任务和请求计数刷新。
        logs = None
    errors, claims = read_logs((logs or "").splitlines())
    db = sqlite3.connect(DB, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    # 统计与任务读取同一快照，滚动区间由浏览器按请求秒数截取。
    task_at = time.time_ns() // 1_000_000
    tracking_since = db.execute("SELECT MIN(at) FROM playback_counts").fetchone()[0]
    playback = [
        list(row)
        for row in db.execute(
            "SELECT at,requests,hits FROM playback_counts WHERE at>=? AND requests>0 ORDER BY at",
            (now - 8 * 86400,),
        )
    ]
    device_since = db.execute("SELECT started FROM metric_epochs WHERE name='devices'").fetchone()[0]
    requests = [
        dict(row)
        for row in db.execute(
            """SELECT r.at,r.device,r.video,r.cid,r.page,r.outcome,r.code,r.job,r.reason,
                      r.community,r.community_detail AS communityDetail,
                      COALESCE(j.status, CASE WHEN f.job IS NOT NULL THEN 'failed' END) AS status,
                      COALESCE(j.origin,f.origin) AS origin, c.device AS creator,
                      COALESCE(j.error,f.error) AS error, v.title,v.author,v.mid,v.published,v.unavailable
               FROM playback_requests r
               LEFT JOIN jobs j ON j.id=r.job
               LEFT JOIN job_failures f ON f.job=r.job
               LEFT JOIN playback_requests c ON c.job=r.job AND c.outcome='created'
               LEFT JOIN video_info v ON v.video=r.video
               WHERE r.at>=? ORDER BY r.at DESC,r.id DESC""",
            (now - 8 * 86400,),
        )
    ]
    link_retries(requests)
    cutoff = (now + 28800) // 86400 * 86400 - 28800 - 8 * 86400
    scans = scan_history(db, cutoff, now + 1)
    if archive is not None:
        archive_scans(db, cutoff, archive)
    failures = [
        dict(row)
        for row in db.execute("""
        SELECT f.video,f.cid,f.failed AS at,f.error,f.origin,f.engine,f.retried,f.detail,
               CASE WHEN later.job IS NOT NULL THEN 'failed' ELSE j.status END AS retryStatus,
               v.title,v.author,v.mid,v.published,v.unavailable
        FROM job_failures f LEFT JOIN jobs j ON j.id=f.retry_job
        LEFT JOIN job_failures later ON later.job=f.retry_job
        LEFT JOIN video_info v ON v.video=f.video ORDER BY f.failed DESC
    """)
    ]
    jobs = read_jobs(db)
    pending = db.execute("select count(*) from watch_pending").fetchone()[0]
    cursor = db.execute("select max(scanned) from watch_state").fetchone()[0]
    batch = db.execute("SELECT id,stage,json_array_length(jobs) AS n FROM gpu_batch LIMIT 1").fetchone()
    db.close()
    # 连接是观测值。只有实际领取分片才会写入节点日志。
    connected = set()
    for line in command("ss", "-ntH", "state", "established", "( sport = :18765 )").splitlines():
        parts = line.split()
        if len(parts) >= 4:
            host = parts[3].rsplit(":", 1)[0]
            connected.update(k for k in WORKERS if os.environ.get("PEER_" + k.upper()) == host)
    services = {
        s: subprocess.run(["systemctl", "is-active", "--quiet", "bss-" + s], check=False).returncode == 0
        for s in ("api", "phone", "worker")
    }
    if not services["worker"]:
        connected.discard("colo")
    # 以分钟汇总，避免把成千上万条逐片日志发给浏览器。
    counts = Counter()
    lengths = Counter()
    for at, name, ms in claims:
        key = (at // 60 * 60, name)
        counts[key] += 1
        lengths[key] += ms
    return {
        "at": now,
        "taskAt": task_at,
        "jobs": jobs,
        "trackingSince": tracking_since,
        "playback": playback,
        "deviceSince": device_since,
        "routes": route_stats(now),
        "requests": requests,
        "logsAvailable": logs is not None,
        "scans": scans,
        "scanFrom": cutoff,
        "failures": failures,
        "events": errors,
        "claims": [[*k, n, lengths[k]] for k, n in counts.items()],
        "services": services,
        "connected": sorted(connected),
        "pending": pending,
        "cursor": cursor,
        "gpu": {"count": batch["n"], "state": gpu_status(batch)} if batch else None,
    }


def publish(target, name, snap):
    temp = target / (name + ".tmp")
    temp.write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")))
    temp.chmod(0o640)
    temp.replace(target / (name + ".json"))


def stream_progress():
    previous = None
    last_write = 0
    while True:
        snap = progress("file:/run/bss-progress-db/jobs?mode=ro")
        # 空闲时只保留心跳，避免重复落盘。读取失败时由 systemd 重启。
        if snap["jobs"] != previous or time.monotonic() - last_write >= 6:
            publish(Path("/run/bss-progress"), "progress", snap)
            previous = snap["jobs"]
            last_write = time.monotonic()
        time.sleep(1.5)


if __name__ == "__main__":
    if sys.argv[1:] == ["--progress"]:
        stream_progress()
    else:
        publish(TARGET, "snapshot", snapshot(archive=TARGET))
