"""仅服务已导出的指标。监听 HTTPS，独立登录，不代理业务接口。"""

import hashlib
import json
import os
import re
import secrets
import time
from collections import deque
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

BASE = Path(__file__).resolve().parent
DATA = Path("/var/lib/bss-metrics/snapshot.json")
PROGRESS = Path("/run/bss-progress/progress.json")
TITLES = Path("/run/board-titles/titles.json")
COOKIE = "__Host-bss"
HOST = os.environ["BOARD_HOST"]
LIFETIME = 12 * 3600
sessions = {}
attempts = {}
salt, expected = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "auth").read_text().strip().split(":")
assets = {"style.css", "app.js", "login.js", "logo.svg"}


def signed_in(request):
    sid = request.cookies.get(COOKIE, "")
    return bool(sid) and sessions.get(sid, 0) > time.monotonic()


async def home(request):
    return FileResponse(BASE / ("home.html" if signed_in(request) else "login.html"))


async def asset(request):
    name = request.path_params["name"]
    return FileResponse(BASE / name) if name in assets else Response(status_code=404)


async def login(request: Request):
    now = time.monotonic()
    ip = request.client.host
    if len(attempts) > 2048:
        for key in list(attempts):
            if not attempts[key] or attempts[key][-1] < now - 180:
                del attempts[key]
        if len(attempts) > 2048:
            return Response(status_code=429)
    queue = attempts.setdefault(ip, deque())
    while queue and queue[0] <= now - 180:
        queue.popleft()
    if len(queue) >= 8:
        return Response(status_code=429)
    queue.append(now)
    try:
        data = json.loads(await request.body())
        user, password = data["user"], data["password"]
        if not isinstance(user, str) or not isinstance(password, str):
            raise TypeError
    except (ValueError, KeyError, TypeError, UnicodeError):
        return Response(status_code=400)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    if not secrets.compare_digest(digest, expected) or user != "admin":
        return Response(status_code=401)
    attempts.pop(ip, None)
    for key in list(sessions):
        if sessions[key] <= now:
            del sessions[key]
    sessions.pop(request.cookies.get(COOKIE, ""), None)
    sid = secrets.token_urlsafe(32)
    sessions[sid] = now + LIFETIME
    response = Response(status_code=204)
    response.set_cookie(COOKIE, sid, secure=True, httponly=True, samesite="strict", max_age=LIFETIME)
    return response


async def logout(request):
    sessions.pop(request.cookies.get(COOKIE, ""), None)
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
    return response


def enrich(jobs):
    try:
        titles = json.loads(TITLES.read_text())
    except (ValueError, OSError):
        titles = {}
    for job in jobs:
        cached = titles.get(job["video"]) or []
        for index, field in enumerate(("title", "author", "mid", "published")):
            if not job.get(field) and len(cached) > index:
                job[field] = cached[index]
        job["title"] = job.get("title") or ""
        job["author"] = job.get("author") or ""


async def progress(request):
    if not signed_in(request):
        return Response(status_code=401)
    try:
        current = json.loads(PROGRESS.read_text())
        current["now"] = time.time()
        if not 0 <= current["now"] - current["taskAt"] / 1000 <= 12:
            return Response(status_code=503)
        if current["jobs"]:
            enrich(current["jobs"])
    except (ValueError, OSError, KeyError, TypeError):
        return Response(status_code=503)
    return JSONResponse(current)


async def snapshot(request):
    if not signed_in(request):
        return Response(status_code=401)
    try:
        snap = json.loads(DATA.read_text())
    except (ValueError, OSError):
        return Response(status_code=503)
    enrich(snap["jobs"] + snap.get("requests", []))
    snap["now"] = int(time.time())
    return JSONResponse(snap)


async def archived_scans(request):
    if not signed_in(request):
        return Response(status_code=401)
    day = request.path_params["day"]
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        return Response(status_code=400)
    archive = DATA.with_name("scans-" + day + ".json")
    if not archive.is_file():
        return JSONResponse([])
    return FileResponse(archive, media_type="application/json")


app = Starlette(
    routes=[
        Route("/", home),
        Route("/assets/{name}", asset),
        Route("/api/overview", snapshot),
        Route("/api/progress", progress),
        Route("/api/scans/{day}", archived_scans),
        Route("/login", login, methods=["POST"]),
        Route("/logout", logout, methods=["POST"]),
    ]
)


async def protect(request, call_next):
    if request.headers.get("host") not in (HOST, HOST + ":443"):
        return Response(status_code=400)
    if request.method == "POST":
        if (
            request.headers.get("origin") != "https://" + HOST
            or request.headers.get("content-type") != "application/json"
        ):
            return Response(status_code=403)
        size = request.headers.get("content-length", "")
        if (
            not size.isdecimal()
            or len(size) > 4
            or int(size) > 1024
            or "transfer-encoding" in request.headers
        ):
            return Response(status_code=413)
    res = await call_next(request)
    res.headers.update(
        {
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
    )
    return res


app.add_middleware(BaseHTTPMiddleware, dispatch=protect)
