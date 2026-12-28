"""在本机终端显示 B 站登录二维码，仅保存账号扫描使用的会话值。"""

import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

from .watch import _account


def login(client, uid, path):
    import qrcode

    base = "https://passport.bilibili.com/x/passport-login/web/qrcode/"
    data = client.get(base + "generate").raise_for_status().json()["data"]
    url = urlsplit(data["url"])
    if url.scheme != "https" or not (url.hostname or "").endswith(".bilibili.com"):
        raise ValueError("登录地址无效")
    qr = qrcode.QRCode(border=3)
    qr.add_data(data["url"])
    qr.print_ascii(invert=True)
    print("用哔哩哔哩 App 扫码并确认。请勿转发此二维码。", flush=True)
    for _ in range(65):
        time.sleep(3)
        result = (
            client.get(base + "poll", params={"qrcode_key": data["qrcode_key"]}).raise_for_status().json()
        )
        code = result["data"]["code"]
        if code in (86101, 86090):
            continue
        if code != 0:
            break
        session = client.cookies.get("SESSDATA")
        if not session:
            raise ValueError("缺少登录态")
        account = _account(client, session, "web-interface/nav")
        if not account.get("isLogin") or str(account.get("mid")) != uid:
            raise ValueError("当前登录账号与指定 UID 不符")
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            tmp.write(session)
        try:
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        print("已验证账号并保存本机会话。")
        return
    raise ValueError("登录二维码失效")


if __name__ == "__main__":
    with httpx.Client(
        headers={
            "Referer": "https://www.bilibili.com/",
            "User-Agent": "Mozilla/5.0 Chrome/130.0.0.0 Safari/537.36",
        },
        timeout=15,
        trust_env=False,
    ) as client:
        try:
            login(client, os.environ["WATCH_UID"], Path(os.environ["WATCH_SESSION_FILE"]))
        except (ValueError, KeyError, httpx.HTTPError, OSError) as exc:
            raise SystemExit("扫码登录未完成 " + type(exc).__name__) from None
