"""仅处理公开分 P 和播放接口返回的音轨，不使用登录凭证。"""

import logging
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit

import httpx
import imageio_ffmpeg
import numpy as np

log = logging.getLogger(__name__)
MAX_SECONDS = 7200
MAX_BYTES = 128 * 1024 * 1024
DOMAINS = (
    ".bilivideo.com",
    ".bilivideo.cn",
    ".bilivideo.net",
    ".hdslb.com",
    ".akamaized.net",
    ".edge.mountaintoys.cn",
    ".yirujs.com",
)
RATE = 16000


class SourceError(Exception):
    pass


class VideoUnavailable(SourceError):
    def __init__(self, path, code):
        super().__init__("video_unavailable")
        self.detail = ("分 P 接口" if path == "pagelist" else "播放接口") + "返回 " + code


def _request(client, video, path, params):
    resp = client.get(
        "https://api.bilibili.com/x/player/" + path,
        params=params,
        headers={"Referer": f"https://www.bilibili.com/video/{video}/"},
        timeout=12,
    )
    if resp.status_code == 404:
        raise VideoUnavailable(path, "HTTP 404")
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        log.warning("B站请求失败 path=%s code=%s", path, data.get("code"))
        if data.get("code") == -404:
            raise VideoUnavailable(path, "-404")
        raise SourceError("bilibili_error")
    return data["data"]


def pages(client, video):
    params = {"aid": video[2:]} if video.startswith("av") else {"bvid": video}
    result = _request(client, video, "pagelist", params)
    if not result:
        raise SourceError("page_not_found")
    return result


def resolve(client, video, cid, page):
    parts = pages(client, video)
    if not cid and page is None and len(parts) > 1:
        raise SourceError("page_required")
    for item in parts:
        if (cid is None or str(item["cid"]) == cid) and (page is None or item["page"] == page):
            if not 0 < item["duration"] <= MAX_SECONDS:
                raise SourceError("unsupported_duration")
            return str(item["cid"]), item["duration"]
    raise SourceError("page_not_found")


def audio(client, video, cid, dest: Path):
    params = {"avid": video[2:]} if video.startswith("av") else {"bvid": video}
    info = _request(client, video, "playurl", dict(params, cid=cid, fnval=16, fnver=0, qn=32, fourk=0))
    tracks = (info.get("dash") or {}).get("audio") or []
    if not tracks:
        raise SourceError("no_audio")
    track = min(tracks, key=lambda a: a["bandwidth"])
    urls = [
        track.get("baseUrl") or track.get("base_url"),
        *(track.get("backupUrl") or track.get("backup_url") or []),
    ]
    headers = {"Referer": f"https://www.bilibili.com/video/{video}/", "Range": "bytes=0-"}
    pending = list(dict.fromkeys(filter(None, urls)))
    seen = set()
    while pending and len(seen) < 9:
        url = pending.pop(0)
        if url in seen:
            continue
        seen.add(url)
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not (parts.hostname or "").endswith(DOMAINS)
            or parts.username is not None
            or (
                parts.port not in (None, 443)
                and not (parts.port == 8082 and parts.hostname.endswith(".mcdn.bilivideo.cn"))
                and not (parts.port == 4483 and parts.hostname.endswith(".edge.mountaintoys.cn"))
            )
        ):
            continue
        try:
            with client.stream(
                "GET", url, headers=headers, timeout=httpx.Timeout(35, connect=6), follow_redirects=False
            ) as res:
                if res.has_redirect_location:
                    pending.insert(0, urljoin(url, res.headers["location"]))
                    continue
                res.raise_for_status()
                size = int(res.headers.get("content-length", 0))
                if res.status_code == 206:
                    match = re.fullmatch(r"bytes 0-(\d+)/(\d+)", res.headers.get("content-range", ""))
                    if not match or int(match[1]) + 1 != int(match[2]):
                        raise ValueError("音轨不完整")
                    size = int(match[2])
                if size > MAX_BYTES:
                    raise ValueError("音轨过大")
                with dest.open("wb") as out:
                    for part in res.iter_bytes(65536):
                        if out.tell() + len(part) > MAX_BYTES:
                            raise ValueError("音轨过大")
                        out.write(part)
                with dest.open("rb") as src:
                    if (size and size != dest.stat().st_size) or src.read(8)[4:] != b"ftyp":
                        raise ValueError("音轨无效")
                return
        except (httpx.HTTPError, ValueError) as exc:
            log.warning(
                "音轨下载失败 host=%s error=%s status=%s",
                parts.hostname,
                type(exc).__name__,
                getattr(getattr(exc, "response", None), "status_code", None),
            )
    raise SourceError("download_failed")


def cuts(samples):
    # 复用实测的分片策略，每次从 9～26 秒区间内找低能量点，保留原始时间轴。
    n = len(samples)
    frames = samples[: n // 160 * 160].reshape(-1, 160)
    energy = np.empty(len(frames))
    for i in range(0, len(frames), 6000):
        energy[i : i + 6000] = np.square(frames[i : i + 6000], dtype=np.float32).mean(
            axis=1, dtype=np.float64
        )
    avg = np.convolve(energy, np.ones(24) / 24, "same")
    start = 0
    while n - start > 26 * RATE:
        lo = start // 160 + 900
        hi = min(start // 160 + 2600, len(energy) - 650)
        split = int(np.argmin(avg[lo:hi] + (1e-18 * 32768**2) * abs(np.arange(lo, hi) - lo - 900)) + lo) * 160
        yield start, split
        start = split
    yield start, n


def prepare(client, video, cid, duration):
    with TemporaryDirectory(prefix="bili-") as tmp:
        source = Path(tmp) / "audio.m4a"
        audio(client, video, cid, source)
        raw = Path(tmp) / "audio.pcm"
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(),
                "-v",
                "error",
                "-xerror",
                "-nostdin",
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-i",
                str(source),
                "-t",
                str(duration + 3),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(RATE),
                "-f",
                "s16le",
                str(raw),
            ],
            check=True,
            timeout=150,
        )
        if raw.stat().st_size < 320 or abs(raw.stat().st_size / (2 * RATE) - duration) > 2:
            raise SourceError("duration_mismatch")
        data = np.memmap(raw, mode="r", dtype="<i2")
        for start, end in cuts(data):
            yield start // 16, round(end / 16), data[start:end].tobytes()
