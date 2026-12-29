"""从协调器单向导出看板快照。网页进程没有业务库、日志或凭证的读取权限。"""

import ast
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path

DB = "file:/var/lib/bss-asr/jobs?mode=ro"
TARGET = Path("/var/lib/bss-metrics")
WORKERS = ("colo", "rack", "alt")


def command(*args, timeout=12):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout).stdout


def read_logs(lines):
    scans, errors, claims = [], [], []
    cpu, done = set(), set()
    for line in lines:
        try:
            at = int(float(line.split()[0]))
        except (ValueError, IndexError):
            continue
        job = re.search(r"job=([a-f0-9]{32})\b", line)
        if "关注扫描 {" in line:
            match = re.search(r"关注扫描 (\{[^{}]{1,360}\})", line)
            if not match:
                continue
            try:
                values = ast.literal_eval(match[1])
                scans.append(
                    dict(
                        at=at,
                        **{
                            k: int(values[k])
                            for k in (
                                "following",
                                "videos",
                                "queued",
                                "community",
                                "cached",
                                "deferred",
                                "unsupported",
                            )
                        },
                    )
                )
            except (TypeError, KeyError, ValueError, SyntaxError):
                continue
        elif "claim job=" in line:
            item = re.search(r"worker=(colo|rack|alt) start=\d+ ms=(\d+)", line)
            if item:
                claims.append([at, item[1], int(item[2])])
            if job:
                cpu.add(job[1])
        elif "分片准备完成" in line and job:
            cpu.add(job[1])
        elif "分析结果" in line and "done=True" in line and job:
            done.add(job[1])
        elif any(
            t in line
            for t in (
                "任务失败",
                "关注扫描失败",
                "GPU 批次暂未完成",
                "批量音频下载失败",
                "超过五分钟未收到转录",
            )
        ):
            stage = (
                "媒体获取"
                if "stage=media" in line
                else "广告分析"
                if "stage=analysis" in line
                else "关注扫描"
                if "关注扫描失败" in line
                else "节点超时"
                if "超过五分钟" in line
                else "批量音频下载"
                if "批量音频" in line
                else "Kaggle 批次"
            )
            detail = re.search(r"type=([A-Za-z0-9_]+)", line)
            status = re.search(r"http=(\d{3})", line)
            errors.append(
                {
                    "at": at,
                    "stage": stage,
                    "reason": (detail[1] if detail else "Timeout")
                    + (" · HTTP " + status[1] if status else ""),
                }
            )
    return scans, errors, claims, cpu, done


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


def snapshot():
    now = int(time.time())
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
        "关注扫描 |任务失败|分析结果|分片准备完成|claim job=|关注扫描失败|GPU 批次暂未完成|批量音频下载失败|超过五分钟未收到转录",
    )
    scans, errors, claims, cpu, done = read_logs(logs.splitlines())
    db = sqlite3.connect(DB, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    jobs = []
    for row in db.execute("""SELECT id,video,cid,duration,status,created,updated,processed,segments,error
             FROM jobs ORDER BY updated DESC"""):
        j = dict(row)
        jid = j.pop("id")
        j["ref"] = hashlib.sha256(jid.encode()).hexdigest()[:12]
        j["source"] = (
            "CPU"
            if jid in cpu or j["status"] in ("queued", "transcribing")
            else "GPU"
            if jid in done or j["status"].startswith("gpu_")
            else "—"
        )
        j["ads"] = [
            [s["startMs"], s["endMs"]] for s in json.loads(j.pop("segments")) if s["category"] == "sponsor"
        ]
        j["updated"] = int(j["updated"])
        jobs.append(j)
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
        "jobs": jobs,
        "scans": scans,
        "events": errors,
        "claims": [[*k, n, lengths[k]] for k, n in counts.items()],
        "services": services,
        "connected": sorted(connected),
        "pending": pending,
        "cursor": cursor,
        "gpu": {"count": batch["n"], "state": gpu_status(batch)} if batch else None,
    }


if __name__ == "__main__":
    snap = snapshot()
    temp = TARGET / "snapshot.tmp"
    temp.write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")))
    temp.chmod(0o640)
    temp.replace(TARGET / "snapshot.json")
