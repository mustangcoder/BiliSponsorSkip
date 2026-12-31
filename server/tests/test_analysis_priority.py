import json
import threading
import time
from collections import Counter

import httpx
import pytest
from fastapi.testclient import TestClient

from sponsor import api
from sponsor.detection import Utterance

BV = "BV1aaaaaaaaa"


@pytest.fixture
def service(tmp_path, monkeypatch, request):
    monkeypatch.setenv("ADAPTION_API_KEY", getattr(request, "param", ""))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "jobs"))
    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("WATCH_ENABLED", "0")
    monkeypatch.setenv("ASR_ONLY", "0")
    monkeypatch.setenv("INFERAFT_API_KEY", "primary")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official")
    monkeypatch.setenv("COMMUNITY_FIRST", "0")
    return api.create_app()


def batch(q, cid):
    job = q.submit(BV, cid, 60, gpu=True)["jobId"]
    with q.db(True) as db:
        db.execute("UPDATE jobs SET status='gpu_analyze' WHERE id=?", (job,))
        db.execute(
            "INSERT INTO chunks(job,start,end,lines) VALUES(?,0,60000,?)",
            (job, json.dumps([[0, 1000, cid]])),
        )
    return job


def wait_for(check):
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, "等待调度超时"
        time.sleep(0.02)


@pytest.mark.parametrize("service", ["", "adaption-test"], indirect=True)
def test_two_slots_live_first_and_no_duplicate(service, monkeypatch):
    q = service.state.queue
    queued = [batch(q, cid) for cid in ("1", "2", "3")]
    release = {cid: threading.Event() for cid in ("1", "2", "3", "4")}
    calls = []
    lock = threading.Lock()

    def reply(req):
        assert req.url.host == ("api.prod.adaptionlabs.ai" if service.state.adaption else "inferaft.com")
        cid = json.loads(json.loads(req.content)["messages"][1]["content"])[0][1]
        with lock:
            calls.append(cid)
        assert release[cid].wait(12)
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"ads":[]}'}}]}
        )

    service.state.http.close()
    service.state.http = httpx.Client(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(api, "resolve", lambda *a: ("4", 60))
    monkeypatch.setattr(api, "prepare", lambda *a: [(0, 60000, b"pcm")])
    with TestClient(service) as client:
        try:
            wait_for(lambda: len(calls) >= 2)
            assert sorted(calls) == ["1", "2"]
            jobs = [
                client.post(
                    "/v1/jobs",
                    json={"videoId": BV, "cid": "4"},
                    headers={"Authorization": "Bearer " + "c" * 32},
                ).json()["jobId"]
                for _ in range(3)
            ]
            assert len(set(jobs)) == 1
            live = jobs[0]
            wait_for(lambda: q.get(live)["status"] == "transcribing")
            chunk = q.claim(time.time())
            assert chunk["job"] == live
            assert q.complete(chunk["lease"], [Utterance(start=0, end=1000, text="4")], time.time())
            assert len(calls) == 2
            release["1"].set()
            wait_for(lambda: len(calls) >= 3)
            assert calls[2:] == ["4"]
            release["2"].set()
            wait_for(lambda: len(calls) >= 4)
            assert calls[3:] == ["3"]
        finally:
            for gate in release.values():
                gate.set()
        wait_for(lambda: all(q.get(job)["status"] == "ready" for job in [live, *queued]))
        assert Counter(calls) == Counter("1234")


def test_rolling_windows_do_not_overlap_during_a_slow_analysis(service, monkeypatch):
    from sponsor.detection import Utterance

    q = service.state.queue
    job = q.submit(BV, "7", 400, playback=True)["jobId"]
    q.publish(job, [(0, 90000, b"a"), (90000, 400000, b"b")])
    line = Utterance(start=0, end=2000, text="正文")
    q.complete(q.claim(0)["lease"], [line], 1)
    release = threading.Event()
    windows = []

    def detect(client, lines, *args):
        windows.append(len(lines))
        if len(lines) == 1:
            assert release.wait(8)
            return [{"category": "sponsor", "startMs": 0, "endMs": 2000}]
        return []

    monkeypatch.setattr(api, "detect", detect)
    with TestClient(service):
        try:
            wait_for(lambda: windows == [1])
            q.complete(q.claim(2)["lease"], [line], 3)
            # 两路都看到完整转录，但必须先写回首个窗口。
            assert not api.tick(service.state, stage="analysis")
            assert windows == [1]
        finally:
            release.set()
        wait_for(lambda: q.get(job)["status"] == "ready")
        assert windows == [1, 2]
        assert q.get(job)["segments"] == [{"category": "sponsor", "startMs": 0, "endMs": 2000}]


def test_reused_batch_jumps_ahead_and_reservation_released(service):
    q = service.state.queue
    background = batch(q, "1")
    previous = batch(q, "2")
    latest = batch(q, "3")
    for cid, job in (("2", previous), ("3", latest)):
        assert q.cached(BV, cid, playback=True)["jobId"] == job
        q.record_playback(
            1,
            False,
            event={
                "device": "phone",
                "video": BV,
                "cid": cid,
                "page": None,
                "job": job,
                "outcome": "reused",
                "code": 200,
            },
        )
    with q.reserve(stage="analysis", asr_only=False) as first:
        assert first["id"] == latest
        with pytest.raises(RuntimeError), q.reserve(stage="analysis", asr_only=False) as second:
            assert second["id"] == previous
            raise RuntimeError("处理异常")
        with q.reserve(stage="analysis", asr_only=False) as retry:
            assert retry["id"] == previous
            assert retry["origin"] == "batch"
    assert q.get(background)["status"] == "queued"
    service.state.http.close()


def test_playback_reuses_batch_with_short_timeout(service):
    state = service.state
    q = state.queue
    first, live = batch(q, "1"), batch(q, "2")
    assert q.cached(BV, "2", playback=True)["jobId"] == live
    calls = []

    def reply(req):
        calls.append(req.extensions["timeout"]["read"])
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"ads":[]}'}}]}
        )

    state.http.close()
    with httpx.Client(transport=httpx.MockTransport(reply)) as state.http:
        assert api.tick(state, stage="analysis")
        assert q.get(live)["status"] == "ready"
        assert api.tick(state, stage="analysis")
        assert q.get(first)["status"] == "ready"
    assert calls == [5, 20]
