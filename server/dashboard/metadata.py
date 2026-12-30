"""用公开接口补齐缺失的标题和作者，不读取登录态。"""

import json
import re
import time
from pathlib import Path

import httpx

base = Path("/var/lib/bss-metadata")
source = Path("/var/lib/bss-metrics/snapshot.json")
cache = base / "titles.json"


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def update():
    data = json.loads(source.read_text())
    titles = json.loads(cache.read_text()) if cache.exists() else {}
    retry_file = cache.with_name("metadata-retry.json")
    state = json.loads(retry_file.read_text()) if retry_file.exists() else {}
    now = int(time.time())
    if state.get("pause", 0) > now:
        return
    # 最近的播放请求优先，未尝试的排在重试项之前。已补齐、已失效的条目自动移出。
    jobs = sorted(data["jobs"], key=lambda j: not j["ads"])
    missing = dict.fromkeys(
        j["video"]
        for j in data.get("requests", []) + jobs
        if re.fullmatch(r"BV[0-9a-zA-Z]{10}", j["video"])
        and j["video"] not in titles
        and not j.get("unavailable")
        and (not j.get("title") or not j.get("author"))
    )
    retry = {v: t for v, t in state.get("retry", {}).items() if v in missing}
    todo = sorted((v for v in missing if retry.get(v, 0) <= now), key=lambda v: retry.get(v, 0))
    pause = blocked = 0
    with httpx.Client(
        timeout=9,
        trust_env=False,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
        },
    ) as c:
        for video in todo[:120]:
            # 即使本轮超时退出，下一轮也先处理其他稿件。
            retry[video] = int(time.time()) + 900
            save(retry_file, {"retry": retry})
            try:
                res = c.get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params={"bvid": video},
                    headers={"Referer": f"https://www.bilibili.com/video/{video}/"},
                )
                value = res.json() if res.status_code == 200 else {}
                code = value.get("code") if isinstance(value, dict) else None
                if res.status_code == 429 or code == -799:
                    delay = res.headers.get("Retry-After", "")
                    pause = int(time.time()) + max(
                        300, int(delay) if re.fullmatch(r"[0-9]{1,8}", delay) else 0
                    )
                    print("公开接口限流，暂停补全")
                    break
                if res.status_code in (403, 412) or code in (-352, -412):
                    blocked += 1
                    print("公开信息受限", res.status_code, code if isinstance(code, int) else "")
                    if blocked >= 2:
                        pause = int(time.time()) + 600
                        break
                else:
                    blocked = 0
                    if res.status_code == 404 or code == -404:
                        titles[video] = []
                    else:
                        res.raise_for_status()
                        item = value["data"]
                        if code != 0 or item["bvid"] != video:
                            raise ValueError("视频信息不匹配")
                        owner = item["owner"]
                        title, author = item["title"], owner["name"]
                        if not all(isinstance(t, str) and t.strip() for t in (title, author)):
                            raise ValueError("公开标题或作者为空")
                        titles[video] = [title[:150], author[:60], str(owner["mid"]), int(item["pubdate"])]
                    save(cache, titles)
                    retry.pop(video)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                print("公开信息待重试", type(exc).__name__)
            time.sleep(1.2)
    save(retry_file, {"retry": retry, "pause": pause})
    print("标题缓存", len(titles), "待重试", len(retry))


if __name__ == "__main__":
    update()
