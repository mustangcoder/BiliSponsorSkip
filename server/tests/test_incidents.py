import logging
import subprocess
import threading
import time
from unittest.mock import Mock

import httpx
import pytest

from dashboard.collect import read_logs
from sponsor import gpu
from sponsor.queue import Queue

BV = "BV1aaaaaaaaa"


@pytest.mark.parametrize(
    ("error", "expected"),
    [(-404, "failed"), (404, "failed"), (-412, "gpu_wait"), (503, "gpu_wait"),
     ("timeout", "gpu_wait"), ("takeover", "queued")],
)
def test_download_no_recheck_on_404(tmp_path, error, expected):
    q = Queue(tmp_path / "jobs")
    job = q.submit(BV, "1", 60, gpu=True)["jobId"]
    calls = []

    def reply(req):
        calls.append(req.url.path)
        if error == "timeout":
            raise httpx.ReadTimeout("timeout")
        if error == "takeover":
            q.cached(BV, "1", playback=True)
            return httpx.Response(404)
        if error > 0:
            return httpx.Response(error)
        return httpx.Response(200, json={"code": error})

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        gpu.upload(c, q, "test", tmp_path)
        gpu.upload(c, q, "test", tmp_path)
    assert calls == ["/x/player/playurl"]
    with q.db() as db:
        row = db.execute("SELECT * FROM jobs").fetchone()
        assert row["status"] == expected and row["id"] == job
        if expected == "gpu_wait":
            assert row["updated"] > time.time() + 1700
        failed = db.execute("SELECT * FROM job_failures").fetchall()
        assert len(failed) == int(expected == "failed")
        if failed:
            assert failed[0]["error"] == "video_unavailable" and "404" in failed[0]["detail"]
    with q.db(True) as db:
        db.execute("DELETE FROM jobs WHERE status='failed'")
    restarted = Queue(q.path)
    assert restarted.unavailable(BV, "1") == (expected == "failed")
    assert not restarted.unavailable(BV, "2")


def test_kaggle_backoff_and_recovery(monkeypatch, caplog):
    failure = subprocess.CalledProcessError(
        1, ["kaggle", "kernels", "status", "private"], stderr="503 Server Error: private"
    )
    advance = Mock(side_effect=[failure] * 5 + [None, failure])
    monkeypatch.setattr(gpu, "advance", advance)
    stop = threading.Event()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 7:
            stop.set()

    monkeypatch.setattr(stop, "wait", wait)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        gpu.run_gpu(None, stop, "test", threading.Event())
    assert waits == [60, 120, 240, 300, 300, 60, 60]
    assert "private" not in caplog.text
    events, _ = read_logs(f"{n}.0 {m}" for n, m in enumerate(caplog.messages))
    assert len(events) == 6
    assert events[0]["op"] == "kernels_status" and events[0]["exit"] == 1
    assert events[0]["reason"].endswith("HTTP 503")
    assert all(e["recoveredAt"] == 5 for e in events[:-1])
    assert "recoveredAt" not in events[-1] and events[-1]["group"] != events[0]["group"]


def test_legacy_and_identified_events():
    events, _ = read_logs([
        "100 B站请求失败 path=playurl code=-404",
        "101 批量音频下载失败 type=SourceError",
        "104 批量音频下载失败 type=SourceError",
        "105 GPU 批次暂未完成 type=CalledProcessError",
        f"200 批量音频下载失败 type=SourceError code=-404 video={BV} cid=22",
    ])
    assert len(events) == 4
    assert "同期" in events[0]["reason"] and "part" not in events[0]
    assert events[1]["reason"] == "SourceError"
    assert events[2]["reason"] == "CalledProcessError"
    assert BV in events[3]["part"] and "-404" in events[3]["reason"]


def test_missing_pagelist_retires_waiting_only(tmp_path):
    q = Queue(tmp_path / "jobs")
    waiting = q.submit(BV, "1", 60, gpu=True)["jobId"]
    ready = q.submit(BV, "2", 60)["jobId"]
    q.publish(ready, [(0, 60000, b"test")])
    q.update(ready, 60000, [], True)
    with q.db(True) as db:
        q.mark_unavailable(db, BV)
    assert q.get(waiting)["error"] == "video_unavailable"
    assert q.cached(BV, "2")["status"] == "ready"


@pytest.mark.parametrize("code", [404, -404])
def test_metadata_not_retried_on_404(tmp_path, monkeypatch, code):
    import json

    from dashboard import metadata

    source = tmp_path / "snapshot.json"
    source.write_text(json.dumps({"jobs": [{"video": BV, "ads": []}]}))
    monkeypatch.setattr(metadata, "source", source)
    monkeypatch.setattr(metadata, "cache", tmp_path / "titles.json")
    monkeypatch.setattr(metadata.time, "sleep", lambda _: None)
    response = httpx.Response(404) if code == 404 else httpx.Response(
        200, json={"code": code}, request=httpx.Request("GET", "https://example.org")
    )
    fetch = Mock(return_value=response)
    monkeypatch.setattr(httpx.Client, "get", fetch)
    metadata.update()
    metadata.update()
    assert fetch.call_count == 1
