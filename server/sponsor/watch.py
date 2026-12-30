"""按已登录账号的关注关系和视频动态，筛选待分析的分 P。"""

import hashlib
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .media import MAX_SECONDS, SourceError, VideoUnavailable, pages
from .queue import save_info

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
# 从社区清单中选取经实测可直接查询的备用节点。重定向和直连共用白名单。
BACKUPS = ("mirror.yqu.moe", "bsb.wufeng.site", "bsb.0doo.dev")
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
            archive = modules["module_dynamic"]["major"]["archive"]
            video = archive["bvid"]
            if not VIDEO.fullmatch(video):
                raise ScanError("视频编号异常")
            found[video] = (
                str(archive.get("title") or "").strip()[:150] or None,
                str(author.get("name") or "").strip()[:60] or None,
                str(author["mid"]),
                published,
            )
        if not feed["has_more"] or (times and max(times) < since):
            break
        if not feed.get("offset") or feed["offset"] == offset:
            raise ScanError("视频动态分页中断")
        offset = feed["offset"]
    else:
        raise ScanError("动态分页超出限制")
    return len(following), found


def _parse_community(resp, video, durations):
    if resp.status_code == 404 and resp.text.strip().lower() in ("", "not found", "[]"):
        return {}
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise TypeError("响应格式无效")
    marked = {}
    for row in data:
        if row["videoID"] != video:
            continue
        if not isinstance(row["segments"], list):
            raise TypeError("片段列表无效")
        for segment in row["segments"]:
            if segment.get("actionType", "skip") != "skip" or segment["category"] != "sponsor":
                continue
            interval = segment["segment"]
            if not isinstance(interval, list) or len(interval) != 2 or any(isinstance(t, bool) for t in interval):
                raise ValueError("社区时间格式无效")
            start, end = map(float, interval)
            if not 0 <= start < end < float("inf"):
                raise ValueError("社区时间无效")
            cid = str(segment["cid"])
            start_ms, end_ms = round(start * 1000), round(end * 1000)
            if not cid.isdecimal() or int(cid) <= 0 or not 0 <= start_ms < end_ms:
                raise ValueError("社区片段无效")
            if cid in durations and end_ms > durations[cid] * 1000 + 2000:
                raise ValueError("社区时间越界")
            marked.setdefault(cid, []).append({"startMs": start_ms, "endMs": end_ms, "category": "sponsor"})
    return marked


def community(client, video, durations=None, attempts=None):
    """只发送哈希前缀。有效空列表代表没有标记，线路均不可用则由调用方决定是否继续。"""
    path = "/api/skipSegments/" + hashlib.sha256(video.encode()).hexdigest()[:4]
    headers = {"Accept": "application/json", "Origin": "BiliSponsorSkip", "X-Ext-Version": "0.13.0"}
    deadline = time.monotonic() + 8
    tried = set()
    for host in PRIMARY + BACKUPS:
        if host in tried:
            continue
        server = host
        try:
            for hop in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                tried.add(server)
                resp = client.get(
                    "https://" + server + path, headers=headers, follow_redirects=False, timeout=min(2, remaining)
                )
                if not resp.has_redirect_location:
                    break
                target = urlsplit(resp.headers["location"])
                if hop or target.netloc in tried:
                    raise ScanError("重复跳转")
                if target.netloc not in PRIMARY + MIRRORS:
                    raise ScanError("跳转域名未获信任")
                if target.scheme != "https" or target.path != path or target.query or target.fragment:
                    raise ScanError("跳转地址不符合规则")
                server = target.netloc
            marked = _parse_community(resp, video, durations or {})
        except ScanError as exc:
            reason = str(exc)
        except TimeoutError:
            reason = "查询总时限已到"
        except httpx.TimeoutException:
            reason = "请求超时"
        except httpx.HTTPStatusError as exc:
            reason = f"HTTP {exc.response.status_code}"
        except httpx.InvalidURL:
            reason = "跳转地址无效"
        except httpx.HTTPError:
            reason = "网络异常"
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            reason = "响应格式或片段无效"
        else:
            if attempts:
                attempts.append(f"{server} 查询成功")
            return marked
        # 不记录外部重定向地址、响应正文或异常原文。
        log.warning("社区查询异常 host=%s reason=%s", server, reason)
        if attempts is not None:
            attempts.append(f"{server} {reason}")
        if time.monotonic() >= deadline:
            break
    raise ScanError("社区状态未知")


def _process(client, q, run, uid, video, retry):
    cid = ""
    attempts = []
    try:
        if q.unavailable(video):
            with q.db(True) as db:
                db.execute(
                    """UPDATE watch_items SET decision='unavailable',reason='此前分 P 接口返回 404'
                       WHERE run=? AND video=? AND decision='pending'""",
                    (run, video),
                )
                db.execute("DELETE FROM watch_pending WHERE uid=? AND video=?", (uid, video))
            return
        marked = None
        parts = pages(client, video)
        for part in parts:
            cid = str(part["cid"])
            seconds = int(part["duration"])
            if not cid.isdecimal() or int(cid) <= 0:
                raise ValueError("分 P 无效")
            if q.cached(video, cid):
                decision = "cached"
            elif q.unavailable(video, cid):
                decision = "unavailable"
            elif not 0 < seconds <= MAX_SECONDS:
                decision = "unsupported"
            else:
                if marked is None:
                    durations = {str(p["cid"]): int(p["duration"]) for p in parts}
                    marked = community(client, video, durations, attempts)
                decision = "community" if cid in marked else "queued"
            with q.db(True) as db:
                if decision == "queued":
                    job, created = q.enqueue(db, video, cid, seconds, gpu=True)
                    if not created:
                        if db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()[0] == "failed":
                            raise ScanError("等待重试")
                        decision = "cached"
                db.execute(
                    "INSERT OR REPLACE INTO watch_items VALUES(?,?,?,?,?,?)",
                    (run, video, cid, decision, None, retry),
                )
            cid = ""
    except (ScanError, SourceError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        reason = type(exc).__name__
        if attempts and isinstance(exc, ScanError) and marked is None:
            reason = "社区查询失败 · " + " / ".join(attempts)
        with q.db(True) as db:
            db.execute("DELETE FROM watch_items WHERE run=? AND video=? AND decision='pending'", (run, video))
            if isinstance(exc, VideoUnavailable):
                db.execute(
                    "INSERT OR REPLACE INTO watch_items VALUES(?,?,?,'unavailable',?,?)",
                    (run, video, cid, exc.detail, retry),
                )
                q.mark_unavailable(db, video)
                return
            log.warning("分 P 待重试 type=%s", reason)
            db.execute(
                "INSERT OR REPLACE INTO watch_items VALUES(?,?,?,'deferred',?,?)",
                (run, video, cid, reason, retry),
            )
        return
    with q.db(True) as db:
        db.execute("DELETE FROM watch_items WHERE run=? AND video=? AND decision='pending'", (run, video))
        db.execute("DELETE FROM watch_pending WHERE uid=? AND video=?", (uid, video))


def _finish(q, run, error=None):
    with q.db(True) as db:
        stats = json.loads(db.execute("SELECT stats FROM watch_runs WHERE id=?", (run,)).fetchone()[0])
        for key in ("queued", "community", "cached", "deferred", "unsupported"):
            stats[key] = 0
        stats.update(
            dict(
                db.execute("SELECT decision,count(*) FROM watch_items WHERE run=? GROUP BY decision", (run,))
            )
        )
        db.execute(
            "UPDATE watch_runs SET finished=?,status=?,stats=?,error=? WHERE id=?",
            (int(time.time()), "failed" if error else "done", json.dumps(stats), error, run),
        )
        return stats


def scan(client, q, uid, session, now):
    midnight = (now + 28800) // 86400 * 86400 - 28800
    with q.db(True) as db:
        last = db.execute("SELECT scanned FROM watch_state WHERE uid=?", (uid,)).fetchone()
        daily = not db.execute(
            "SELECT 1 FROM watch_runs WHERE uid=? AND kind='daily' AND status='done' AND started>=? LIMIT 1",
            (uid, midnight),
        ).fetchone()
        since = last[0] - 300 if last else now - 86400
        if daily:
            since = min(since, now - 86400)
        run = db.execute(
            "INSERT INTO watch_runs(uid,started,since,kind,status) VALUES(?,?,?,?,'running')",
            (uid, now, since, "daily" if daily else "regular"),
        ).lastrowid
    try:
        if isinstance(session, Path):
            if session.stat().st_mode & 0o077:
                raise PermissionError("登录文件权限应为 600")
            session = session.read_text().strip()
            if not session or any(char in session for char in ";\r\n"):
                raise ValueError("登录文件无效")
        count, found = discover(client, uid, session, since, now)
        # 先将元数据、重试清单和游标一并落库，中途重启可接续。
        with q.db(True) as db:
            save_info(db, ((v, *fields) for v, fields in found.items()))
            retries = {r[0] for r in db.execute("SELECT video FROM watch_pending WHERE uid=?", (uid,))}
            db.executemany(
                "INSERT OR IGNORE INTO watch_pending VALUES(?,?,?)",
                [(uid, v, fields[3]) for v, fields in found.items()],
            )
            db.execute("INSERT OR REPLACE INTO watch_state VALUES(?,?)", (uid, now))
            pending = db.execute(
                "SELECT video FROM watch_pending WHERE uid=? ORDER BY published DESC", (uid,)
            ).fetchall()
            db.execute(
                "UPDATE watch_runs SET stats=? WHERE id=?",
                (json.dumps({"following": count, "videos": len(found), "retries": len(retries)}), run),
            )
            db.executemany(
                "INSERT INTO watch_items VALUES(?,?,'','pending',NULL,?)",
                [(run, video, video in retries) for (video,) in pending],
            )
        for (video,) in pending:
            _process(client, q, run, uid, video, video in retries)
        return _finish(q, run)
    except Exception as exc:
        _finish(q, run, type(exc).__name__)
        raise


def run_watcher(q, stop, uid, session_file, scanning):
    with q.db() as db:
        stale = db.execute("SELECT id FROM watch_runs WHERE uid=? AND status='running'", (uid,)).fetchall()
    for (run,) in stale:
        _finish(q, run, "InterruptedError")
    with q.db() as db:
        last = db.execute("SELECT scanned FROM watch_state WHERE uid=?", (uid,)).fetchone()
        reconciled = db.execute(
            "SELECT 1 FROM watch_runs WHERE uid=? AND kind='daily' AND status='done' LIMIT 1",
            (uid,),
        ).fetchone()
    # 首次升级立即补扫，后续重启保留原来的半小时间隔。
    due = last[0] + 1800 if last and reconciled and not stale else 0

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
                    stats = scan(client, q, uid, Path(session_file), now)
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
