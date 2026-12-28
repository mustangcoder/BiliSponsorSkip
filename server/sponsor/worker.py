"""每台 CPU 机器常驻一个识别器，空闲时再领取下一段。"""

import logging
import os
import re
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import numpy as np

from .detection import utterances

log = logging.getLogger(__name__)


class Recognizer:
    def __init__(self, folder: Path, threads: int):
        import sherpa_onnx

        self.model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(folder / "model.int8.onnx"),
            tokens=str(folder / "tokens.txt"),
            language="zh",
            use_itn=True,
            num_threads=threads,
            provider="cpu",
        )

    def __call__(self, pcm, duration):
        stream = self.model.create_stream()
        stream.accept_waveform(16000, np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768)
        self.model.decode_stream(stream)
        result = stream.result
        if not result.tokens and result.text.strip():
            raise ValueError("识别结果缺少分词")
        return utterances(result.tokens, result.timestamps, duration)


def _process(client, recognize, part):
    duration = int(part.headers["X-Duration-Ms"])
    if not re.fullmatch(r"[a-f0-9]{32}", part.headers["X-Lease"]):
        raise ValueError("无效的分片租约")
    if not 0 < duration <= 26000 or len(part.content) % 2 or abs(len(part.content) - duration * 32) > 16:
        raise ValueError("PCM 数据长度与分片不符")
    start = time.monotonic()
    lines = recognize(part.content, duration)
    response = client.post(
        "/internal/complete/" + part.headers["X-Lease"], json=[x.model_dump() for x in lines]
    )
    if response.status_code == 409:
        log.warning("分片租约已过期，本次回执未采用")
        return True
    response.raise_for_status()
    log.info("分片完成 duration_ms=%d lines=%d seconds=%.2f", duration, len(lines), time.monotonic() - start)
    return True


def work_once(client, recognize):
    part = client.post("/internal/claim")
    if part.status_code == 204:
        return False
    part.raise_for_status()
    return _process(client, recognize, part)


def work_batch(client, recognize, pool):
    # 计算当前片时只预取下一片。保持单个模型实例，慢节点不预留额外工作。
    part = client.post("/internal/claim")
    while part.status_code != 204:
        part.raise_for_status()
        future = pool.submit(client.post, "/internal/claim")
        try:
            _process(client, recognize, part)
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            log.error("预取模式分片失败 type=%s", type(exc).__name__)
        part = future.result()


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    url = os.environ["SERVICE_URL"]
    parts = urlsplit(url)
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("远程协调器必须使用 HTTPS")
    recognize = Recognizer(
        Path(os.environ.get("MODEL_DIR", "model")), int(os.environ.get("ASR_THREADS", "2"))
    )
    tls = ssl.create_default_context(cafile=os.environ.get("WORKER_CA"))
    if os.environ.get("WORKER_CERT"):
        tls.load_cert_chain(os.environ["WORKER_CERT"], os.environ["WORKER_KEY"])
    headers = {
        "Authorization": "Bearer " + os.environ["WORKER_TOKEN"],
        "X-Worker": os.environ.get("WORKER_ID", "worker"),
    }
    prefetch = os.environ.get("ASR_PREFETCH") == "1"
    with (
        httpx.Client(base_url=url, headers=headers, verify=tls, timeout=20) as client,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        while True:
            try:
                if prefetch:
                    work_batch(client, recognize, pool)
                elif work_once(client, recognize):
                    continue
                time.sleep(1)
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                log.error(
                    "处理分片失败 type=%s http=%s",
                    type(exc).__name__,
                    getattr(getattr(exc, "response", None), "status_code", None),
                )
                time.sleep(5)


if __name__ == "__main__":
    main()
