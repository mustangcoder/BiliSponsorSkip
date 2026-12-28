"""按已登录账号的关注关系和视频动态，筛选待分析的分 P。"""

import hashlib
import logging
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .media import MAX_SECONDS, SourceError, pages

log = logging.getLogger("uvicorn.error")
PRIMARY = ("bsb.prts.cc", "bsb.mugendaimewtype.com")
# 仅接受社区公开清单中的 HTTPS 域名，拒绝跨路径、带端口或多跳重定向。
MIRRORS = (
    "mirror.yqu.moe",
    "bsb.wufeng.site",
    "bsb.958008.xyz",
    "bsb.nekoha149.dpdns.org",
    "bsb.9612306.xyz",
    "eo.bsb.9612306.xyz",
    "bili.vps-hz2-ali.wzjer.com",
    "bsb.0doo.dev",
    "bsbvc.nekoha149.dpdns.org",
    "bsb.konfan.cn",
    "bsb.zengjt.com",
    "bsb.rhinelab.top",
    "bsb.cerha.cc.cd",
    "120-25-171-215.sslip.io",
)
VIDEO = re.compile(r"BV[A-Za-z0-9]{10}")


class ScanError(Exception):
    pass


def _account(client, session, path, **params):
    # 登录态只附加在 B 站官方接口的单次请求上，绝不用于媒体和社区请求。
    resp = client.get(
        "https://api.bilibili.com/x/" + path,
        params=params,
        headers={
            "Cookie": "SESSDATA=" + session,
            "Referer": "https://t.bilibili.com/",
        },
        follow_redirects=False,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0 or not isinstance(data.get("data"), dict):
        raise ScanError(f"B 站 {path} 请求失败 code={data.get('code')}")
    return data["data"]


def discover(client, uid, session, since, until):
    account = _account(client, session, "web-interface/nav")
    if not account.get("isLogin") or str(account.get("mid")) != uid:
        raise ScanError("当前登录账号与指定 UID 不符")
    following = set()
    for pn in range(1, 202):
        page = _account(client, session, "relation/followings", vmid=uid, pn=pn, ps=50, order="desc")
        before = len(following)
        following.update(str(x["mid"]) for x in (page.get("list") or []))
        if len(following) >= int(page["total"]):
            break
        if len(following) == before:
            raise ScanError("关注列表不完整")
    else:
        raise ScanError("关注分页超出限制")
    offset = ""
    found = {}
    # 只读取关注视频流。即使流里混入推荐，也必须通过关注 UID 校验。
    for _ in range(100):
        feed = _account(
            client,
            session,
            "polymer/web-dynamic/v1/feed/all",
            type="video",
            offset=offset,
            timezone_offset=-480,
        )
        times = []
        for item in feed["items"]:
            if item["type"] != "DYNAMIC_TYPE_AV":
                continue
            modules = item["modules"]
            author = modules["module_author"]
            published = int(author["pub_ts"])
            times.append(published)
            if str(author["mid"]) not in following or not since <= published <= until:
                continue
            video = modules["module_dynamic"]["major"]["archive"]["bvid"]
            if not VIDEO.fullmatch(video):
                raise ScanError("视频编号异常")
            found[video] = published
        if not feed["has_more"] or (times and max(times) < since):
            break
        if not feed.get("offset") or feed["offset"] == offset:
            raise ScanError("视频动态分页中断")
        offset = feed["offset"]
    else:
        raise ScanError("动态分页超出限制")
    return len(following), found


def community(client, video):
    path = "/api/skipSegments/" + hashlib.sha256(video.encode()).hexdigest()[:4]
    for server in PRIMARY:
        try:
            url = "https://" + server + path
            headers = {"Accept": "application/json", "Origin": "BiliSponsorSkip", "X-Ext-Version": "0.13.0"}
            resp = client.get(url, headers=headers, follow_redirects=False, timeout=10)
            if resp.has_redirect_location:
                target = urlsplit(resp.headers["location"])
                if target.netloc not in PRIMARY + MIRRORS or target.scheme != "https" or target.path != path:
                    continue
                resp = client.get(
                    "https://" + target.netloc + path, headers=headers, follow_redirects=False, timeout=10
                )
            if resp.status_code == 404 and resp.text.strip().lower() in ("", "not found", "[]"):
                return {}
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                continue
            marked = {}
            for row in data:
                if row["videoID"] != video:
                    continue
                for segment in row["segments"]:
                    if segment.get("actionType", "skip") != "skip" or segment["category"] != "sponsor":
                        continue
                    start, end = segment["segment"]
                    cid = str(segment["cid"])
                    if (
                        not cid.isdecimal()
                        or int(cid) <= 0
                        or not 0 <= float(start) < float(end) < float("inf")
                    ):
                        raise ValueError("社区片段无效")
                    marked.setdefault(cid, []).append(
                        {
                            "startMs": round(float(start) * 1000),
                            "endMs": round(float(end) * 1000),
                            "category": "sponsor",
                        }
                    )
            return marked
        except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError) as exc:
            log.warning("社区查询异常 host=%s type=%s", server, type(exc).__name__)
    raise ScanError("社区状态未知")


def scan(client, q, uid, session, now):
    with q.db() as db:
        last = db.execute("SELECT scanned FROM watch_state WHERE uid=?", (uid,)).fetchone()
    since = last[0] - 300 if last else now - 86400
    count, found = discover(client, uid, session, since, now)
    # 游标和重试清单一起提交。部分视频查询失败也不会因跨过时间窗口而丢失。
    with q.db(True) as db:
        db.executemany(
            "INSERT OR IGNORE INTO watch_pending VALUES(?,?,?)", [(uid, v, t) for v, t in found.items()]
        )
        db.execute("INSERT OR REPLACE INTO watch_state VALUES(?,?)", (uid, now))
        pending = db.execute(
            "SELECT video FROM watch_pending WHERE uid=? ORDER BY published DESC", (uid,)
        ).fetchall()
    stats = {
        "following": count,
        "videos": len(found),
        "community": 0,
        "cached": 0,
        "queued": 0,
        "deferred": 0,
        "unsupported": 0,
    }
    for (video,) in pending:
        try:
            marked = None
            for part in pages(client, video):
                cid = str(part["cid"])
                seconds = int(part["duration"])
                if q.cached(video, cid):
                    stats["cached"] += 1
                    continue
                if marked is None:
                    marked = community(client, video)
                if cid in marked:
                    stats["community"] += 1
                elif not 0 < seconds <= MAX_SECONDS:
                    stats["unsupported"] += 1
                else:
                    job = q.submit(video, cid, seconds, gpu=True)
                    if job["status"] == "failed":
                        raise ScanError("等待重试")
                    stats["queued"] += 1
        except (ScanError, SourceError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.warning("分 P 待重试 type=%s", type(exc).__name__)
            stats["deferred"] += 1
            continue
        with q.db(True) as db:
            db.execute("DELETE FROM watch_pending WHERE uid=? AND video=?", (uid, video))
    return stats


def run_watcher(q, stop, uid, session_file, scanning):
    with q.db() as db:
        last = db.execute("SELECT scanned FROM watch_state WHERE uid=?", (uid,)).fetchone()
    due = last[0] + 1800 if last else 0

    def throttle(request):
        if stop.wait(0.55):
            raise InterruptedError

    with httpx.Client(
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        },
        trust_env=False,
        event_hooks={"request": [throttle]},
    ) as client:
        while not stop.is_set():
            now = int(time.time())
            if now >= due:
                scanning.set()
                try:
                    path = Path(session_file)
                    if path.stat().st_mode & 0o077:
                        raise PermissionError("登录文件权限应为 600")
                    session = path.read_text().strip()
                    if not session or any(char in session for char in ";\r\n"):
                        raise ValueError("登录文件无效")
                    stats = scan(client, q, uid, session, now)
                    log.info("关注扫描 %s", stats)
                    due = now + 1800
                except (
                    ScanError,
                    sqlite3.Error,
                    httpx.HTTPError,
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    IndexError,
                ) as exc:
                    log.error("关注扫描失败 type=%s", type(exc).__name__)
                    due = now + 300
                finally:
                    scanning.clear()
            else:
                scanning.clear()
            stop.wait(max(1, due - time.time()))
