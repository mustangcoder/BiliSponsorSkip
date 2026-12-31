"""只允许固定设备入口的加密请求。中转不读取设备令牌、配对码或任务标识。"""

import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class RelayHandler(BaseHTTPRequestHandler):
    server_version = "Playback"
    sys_version = ""

    def log_message(self, *args):
        pass

    def send_body(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Type", "application/jose")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/edge":
            return self.send_body(404)
        if self.headers.get_content_type() != "application/jose" or "Transfer-Encoding" in self.headers:
            return self.send_body(415)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 5:
            return self.send_body(411)
        size = int(lengths[0])
        if not 1 <= size <= 16384:
            return self.send_body(413)
        data = self.rfile.read(size)
        if len(data) != size or data.count(b".") != 4:
            return self.send_body(400)
        try:
            with self.server.upstream.stream(
                "POST", "/v1/edge", content=data, headers={"Content-Type": "application/jose"}
            ) as r:
                if r.status_code != 200 or r.headers.get("content-type") != "application/jose":
                    return self.send_body(502)
                buf = bytearray()
                for chunk in r.iter_bytes():
                    if len(buf) + len(chunk) > 131072:
                        return self.send_body(502)
                    buf.extend(chunk)
                return self.send_body(200, buf)
        except httpx.HTTPError:
            return self.send_body(502)

    def do_GET(self):
        self.send_body(404)


class RelayServer(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, address, handler, upstream):
        self.upstream = upstream
        self.slots = threading.BoundedSemaphore(24)
        super().__init__(address, handler)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(15)
        return sock, address

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            self.close_request(request)
            return
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # 不记录连接地址、请求体或异常中的 URL。
        pass


def serve(handler=RelayHandler):
    base = Path(__file__).resolve().parent
    origin = (base / "origin.url").read_text().strip()
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query:
        raise ValueError("请设置固定 HTTPS 设备入口")
    ctx = ssl.create_default_context(cafile=str(base / "ca.crt"))
    with (
        httpx.Client(base_url=origin, verify=ctx, timeout=38, trust_env=False, follow_redirects=False) as client,
        RelayServer(("0.0.0.0", int(os.environ["RELAY_PORT"])), handler, client) as server,
    ):
        server.serve_forever()


if __name__ == "__main__":
    serve()
