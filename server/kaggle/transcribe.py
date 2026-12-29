"""独立 Kaggle 脚本。提交器只在文件尾追加随机任务号、音频文件名和入口调用。"""

import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

REV = "9958dae7b381e725e8169610baa031a812073ca0"
MODEL = Path("/tmp/sensevoice")
ROOT = Path("/kaggle/input")


def download(name):
    for attempt in range(3):
        try:
            with requests.get(
                f"https://huggingface.co/FunAudioLLM/SenseVoiceSmall/resolve/{REV}/{name}",
                stream=True,
                timeout=(12, 90),
            ) as res:
                res.raise_for_status()
                with (MODEL / name).open("wb") as out:
                    for block in res.iter_content(1024 * 1024):
                        out.write(block)
            return
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2)


def transcribe(model, path):
    import imageio_ffmpeg
    import numpy as np

    pcm = subprocess.check_output(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "file",
            "-i",
            str(path),
            "-t",
            "7203",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "-",
        ],
        timeout=180,
    )
    samples = np.frombuffer(pcm, dtype="<i2")
    frames = samples[: len(samples) // 160 * 160].reshape(-1, 160)
    energy = np.convolve(np.square(frames, dtype=np.float32).mean(axis=1), np.ones(24), "same")
    cuts = [0]
    while len(samples) - cuts[-1] > 26 * 16000:
        lo = cuts[-1] // 160 + 900
        hi = min(cuts[-1] // 160 + 2600, len(energy) - 650)
        cuts.append(int(lo + np.argmin(energy[lo:hi])) * 160)
    cuts.append(len(samples))
    lines = []
    for i in range(0, len(cuts) - 1, 8):
        spans = list(zip(cuts[i : i + 8], cuts[i + 1 : i + 9]))
        batch = [samples[s:e].astype("float32") / 32768 for s, e in spans]
        rows = model.generate(input=batch, batch_size=8, language="zh", use_itn=True, output_timestamp=True)
        for (s, e), row in zip(spans, rows, strict=True):
            base = s // 16
            limit = round(e / 16)
            words = row.get("words", [])
            if not words:
                text = re.sub(r"<[|].*?[|]>", "", row["text"]).strip()
                if any(c.isalnum() for c in text):
                    lines.append([base, limit, text])
                continue
            first = last = 0
            part = []
            for word, (start, end) in zip(words, row["timestamp"], strict=True):
                if part and (start - last >= 700 or len(part) >= 32):
                    lines.append([base + first, min(limit, base + last), "".join(part)])
                    part = []
                if not part:
                    first = start
                last = end
                part.append(word)
            if part:
                lines.append([base + first, min(limit, base + last), "".join(part)])
    return {"duration": round(len(samples) / 16), "lines": lines}


def claim(inputs, url, ca, batch, ticket):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as folder:
        cert = Path(folder) / "ca.pem"
        cert.write_text(ca)
        for attempt in range(4):
            try:
                resp = requests.post(
                    url,
                    json={"batch": batch, "ticket": ticket},
                    verify=str(cert),
                    timeout=12,
                    allow_redirects=False,
                )
                resp.raise_for_status()
                accepted = resp.json()["jobs"]
                if not isinstance(accepted, list) or not set(accepted).issubset(inputs):
                    raise ValueError("领取清单不匹配")
                return {jid: inputs[jid] for jid in accepted}
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(2**attempt)


def run(inputs, url=None, ca=None, batch=None, ticket=None):
    if url:
        inputs = claim(inputs, url, ca, batch, ticket)
        if not inputs:
            Path("/kaggle/working/transcripts.json").write_text(json.dumps({"gpu": "skipped", "jobs": {}}))
            return
    start = time.time()
    os.environ.update(USE_TF="0", USE_FLAX="0", HF_HUB_OFFLINE="1", OMP_NUM_THREADS="2")
    MODEL.mkdir(exist_ok=True)
    with ThreadPoolExecutor(5) as pool:
        files = pool.map(
            download,
            [
                "config.yaml",
                "configuration.json",
                "am.mvn",
                "chn_jpn_yue_eng_ko_spectok.bpe.model",
                "model.pt",
            ],
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-q",
                "funasr==1.5.0",
                "transformers==4.57.6",
                "imageio-ffmpeg==0.6.0",
                "setuptools<81",
            ],
            check=True,
            timeout=420,
        )
        list(files)
    import torch
    from funasr import AutoModel

    if not torch.cuda.is_available():
        raise RuntimeError("GPU required")
    model = AutoModel(
        model=str(MODEL),
        hub="hf",
        device="cuda:0",
        disable_update=True,
        disable_pbar=True,
        ncpu=2,
        trust_remote_code=False,
    )
    if not next(model.model.parameters()).is_cuda:
        raise RuntimeError("GPU model required")
    result = {"gpu": torch.cuda.get_device_name(0), "started": start, "loaded": time.time(), "jobs": {}}
    for job, filename in inputs.items():
        try:
            result["jobs"][job] = transcribe(model, next(ROOT.rglob(filename)))
        except (
            StopIteration,
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            subprocess.SubprocessError,
            OSError,
        ) as exc:
            result["jobs"][job] = {"error": type(exc).__name__}
    result["ended"] = time.time()
    Path("/kaggle/working/transcripts.json").write_text(json.dumps(result, ensure_ascii=False))
