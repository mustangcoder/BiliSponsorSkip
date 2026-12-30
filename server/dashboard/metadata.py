"""只补齐公开标题和作者，不读取账号登录态。"""

import json
import re
import time
from pathlib import Path

import httpx

base = Path("/var/lib/bss-metadata")
source = Path("/var/lib/bss-metrics/snapshot.json")
cache = base / "titles.json"


def update():
    data = json.loads(source.read_text())
    titles = json.loads(cache.read_text()) if cache.exists() else {}
    jobs = sorted(data["jobs"], key=lambda j: not j["ads"])
    todo = list(
        dict.fromkeys(
            j["video"]
            for j in jobs + data.get("requests", [])
            if re.fullmatch(r"BV[0-9a-zA-Z]{10}", j["video"])
            and j["video"] not in titles
            and not j.get("title")
            and not j.get("unavailable")
        )
    )
    with httpx.Client(
        timeout=9,
        trust_env=False,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
        },
    ) as c:
        for video in todo[:120]:
            try:
                res = c.get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params={"bvid": video},
                    headers={"Referer": f"https://www.bilibili.com/video/{video}/"},
                )
                if res.status_code in (403, 412, 429):
                    print("公开信息暂不可用，保留 BV 号")
                    break
                value = {"code": -404} if res.status_code == 404 else res.raise_for_status().json()
                if value.get("code") in (-352, -412, -799):
                    print("公开信息暂不可用，保留 BV 号")
                    break
                item = value.get("data") or {}
                if value.get("code") == -404 or item.get("bvid") == video:
                    # 空列表只阻止标题补全重试，不改变业务库中的播放和广告状态。
                    titles[video] = [] if value.get("code") == -404 else [
                        str(item["title"])[:150],
                        str(item["owner"]["name"])[:60],
                        str(item["owner"]["mid"]),
                        int(item["pubdate"]),
                    ]
                    tmp = cache.with_suffix(".tmp")
                    tmp.write_text(json.dumps(titles, ensure_ascii=False))
                    tmp.replace(cache)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                print("部分公开标题暂不可用")
            time.sleep(1.2)
    print("标题缓存", len(titles))


if __name__ == "__main__":
    update()
