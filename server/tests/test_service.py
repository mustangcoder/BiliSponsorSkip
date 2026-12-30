import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sponsor.api import create_app
from sponsor.detection import Utterance
from sponsor.worker import work_once

client = {"Authorization": "Bearer " + "c" * 32}
worker = {"Authorization": "Bearer " + "w" * 32}
body = {"videoId": "BV1pXUrzZETB", "cid": "44675957702"}


@pytest.fixture
def api(tmp_path, monkeypatch, request):
    primary = getattr(request, "param", "")
    monkeypatch.setenv("INFERAFT_API_KEY", primary)
    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "jobs.db"))
    app = create_app(schedule=False)
    assert app.state.inferaft_key == primary
    with TestClient(app, raise_server_exceptions=True) as http:
        yield http


def test_access_and_input(api):
    assert api.post("/v1/jobs", json=body).status_code == 401
    assert api.post("/internal/claim", headers=client).status_code == 401
    assert api.post("/v1/jobs", json=body, headers=worker).status_code == 401
    for vid in ["https://example.org", "BV../", "av0", ""]:
        assert api.post("/v1/jobs", json={"videoId": vid}, headers=client).status_code == 422
    assert api.post("/internal/claim", headers=worker).status_code == 204


@pytest.mark.parametrize("api", ["", "primary"], indirect=True)
def test_two_workers_and_deepseek_contract(api, monkeypatch):
    from sponsor import api as service

    state = api.app.state

    def reply(request):
        if request.url.host == "api.bilibili.com":
            return httpx.Response(
                200, json={"code": 0, "data": [{"cid": int(body["cid"]), "page": 1, "duration": 40}]}
            )
        assert request.url.host == ("inferaft.com" if state.inferaft_key else "api.deepseek.com")
        assert request.headers["authorization"] == "Bearer " + (state.inferaft_key or "fake")
        msg = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert msg == [[0, "在骑行"], [1, "开始推广"], [2, "领券购买"], [3, "继续骑行"]]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"ads":[{"first":1,"last":2}]}'}}
                ]
            },
        )

    def fake_prepare(*args):
        return [(0, 20000, b"a"), (20000, 40000, b"b" * 640000)]

    monkeypatch.setattr(service, "prepare", fake_prepare)
    state.http.close()
    state.http = httpx.Client(transport=httpx.MockTransport(reply))
    job = api.post("/v1/jobs", json=body, headers=client).json()
    path = "/v1/jobs/" + job["jobId"]
    assert job["status"] == "queued"
    service.tick(state)
    slow = api.post("/internal/claim", headers=worker)
    assert slow.content == b"a"

    def asr(pcm, duration):
        assert pcm == b"b" * 640000 and duration == 20000
        return [
            Utterance(start=0, end=2000, text="领券购买"),
            Utterance(start=2200, end=4500, text="继续骑行"),
        ]

    api.headers.update(worker)
    assert work_once(api, asr)
    del api.headers["Authorization"]
    assert api.get(path, headers=client).json()["processedMs"] == 0
    submit = "/internal/complete/" + slow.headers["X-Lease"]
    data = [{"start": 0, "end": 3000, "text": "在骑行"}, {"start": 16000, "end": 20000, "text": "开始推广"}]
    assert api.post(submit, headers=worker, json=data).status_code == 204
    assert api.post(submit, headers=worker, json=data).status_code == 409
    service.tick(state)
    result = api.get(path, headers=client).json()
    assert result["status"] == "ready"
    assert result["segments"] == [{"startMs": 16000, "endMs": 22000, "category": "sponsor"}]
    assert api.post("/v1/jobs", headers=client, json=body).json() == result
    assert api.post("/internal/claim", headers=worker).status_code == 204


def test_partial_detection_does_not_hide_later_ads(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sponsor import api as service
    from sponsor.queue import Queue

    q = Queue(tmp_path / "jobs.db")
    state = SimpleNamespace(queue=q, http=None, key="fake", model="fake")
    j = q.submit(body["videoId"], body["cid"], 400)["jobId"]
    q.publish(j, [(t, t + 20000, b"a") for t in range(0, 400000, 20000)])

    def fake_detect(client, lines, *args):
        return [
            {"startMs": u.start, "endMs": u.end, "category": "sponsor"} for u in lines if u.text == "推广"
        ]

    monkeypatch.setattr(service, "detect", fake_detect)
    for i in range(20):
        lease = q.claim(i)["lease"]
        q.complete(lease, [Utterance(start=50, end=18000, text="推广" if i in (1, 17) else "普通")], i + 1)
        service.tick(state)
        if i == 5:
            assert q.get(j)["status"] == "transcribing"
            assert len(q.get(j)["segments"]) == 1
    assert [s["startMs"] for s in q.get(j)["segments"]] == [20050, 340050]
    assert q.get(j)["status"] == "ready"


def test_other_videos_progress_without_waiting_for_slow_part(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sponsor import api as service
    from sponsor.queue import Queue

    q = Queue(tmp_path / "jobs.db")
    state = SimpleNamespace(queue=q, http=None, key="fake", model="fake")
    first = q.submit(body["videoId"], "1", 20)["jobId"]
    second = q.submit(body["videoId"], "2", 20)["jobId"]
    q.publish(first, [(0, 20000, b"a")])
    q.claim(1)
    monkeypatch.setattr(service, "prepare", lambda *args: [(0, 20000, b"b")])
    monkeypatch.setattr(service, "detect", lambda *args: [])
    service.tick(state)
    assert q.get(second)["status"] == "transcribing"
    assert q.complete(q.claim(2)["lease"], [Utterance(start=0, end=12000, text="正文")], 3)
    service.tick(state)
    assert q.get(second)["status"] == "ready"
    assert q.get(first)["status"] == "transcribing"


def test_ready_ad_result_is_durable(tmp_path):
    from sponsor.queue import Queue

    q = Queue(tmp_path / "expiry.db")
    j = q.submit(body["videoId"], "1", 20)["jobId"]
    q.publish(j, [(0, 20000, b"a")])
    q.update(j, 20000, [], True)
    with q.db(True) as db:
        db.execute("UPDATE jobs SET updated=100")
    assert q.get(j)["status"] == "ready"
    assert q.get(j)["segments"] == []


def test_lease_exhaustion_never_finishes_silently(tmp_path):
    from sponsor.queue import Queue

    q = Queue(tmp_path / "timeout.db")
    job = q.submit(body["videoId"], "1", 20)["jobId"]
    q.publish(job, [(0, 10000, b"a"), (10000, 20000, b"b")])
    for n in range(3):
        assert q.claim(n * 100)
    assert not q.claim(310)
    assert q.get(job)["error"] == "worker_timeout"
    assert not q.claim(311)


def test_transcribe_only_keeps_text_private_without_llm(tmp_path, monkeypatch):
    from sponsor import api as service

    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "asr.db"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("ASR_ONLY", "1")
    monkeypatch.setenv("INFERAFT_API_KEY", "unused")
    monkeypatch.setenv("QINIU_API_KEY", "unused")
    monkeypatch.setattr(service, "detect", lambda *args: pytest.fail("只转录时禁止调用模型"))
    app = create_app(schedule=False)
    with TestClient(app) as http:
        assert not app.state.inferaft_key and not app.state.qiniu_key
        q = app.state.queue
        job = q.submit(body["videoId"], body["cid"], 120)["jobId"]
        path = "/v1/jobs/" + job
        q.publish(job, [(i, i + 20000, b"pcm") for i in range(0, 120000, 20000)])
        for i in range(6):
            lease = q.claim(0)["lease"]
            assert q.complete(lease, [Utterance(start=200, end=700, text="测试")], 1)
            service.tick(app.state)
        assert http.get(path, headers=client).json()["status"] == "transcribed"
        assert http.get(path + "/transcript", headers=worker).status_code == 401
        result = http.get(path + "/transcript", headers=client).json()
        assert len(result["lines"]) == 6 and result["lines"][-1]["start"] == 100200
        assert q.next_job() is None
        assert http.post("/internal/claim", headers=worker).status_code == 204
        with q.db(True) as db:
            db.execute("UPDATE jobs SET updated=0")
        assert http.get(path + "/transcript", headers=client).status_code == 404
        q.expire()
        assert q.get(job) is None
        assert q.prefix(job)[1] == []


def test_ad_mode_does_not_serve_transcripts(api):
    assert api.get("/v1/jobs/not-a-job/transcript", headers=client).status_code == 404


@pytest.mark.parametrize("ads", [[], [{"startMs": 2000, "endMs": 9000, "category": "sponsor"}]])
def test_repeat_play_after_gpu_result_needs_no_network(api, ads):
    from sponsor.queue import Queue

    state = api.app.state
    q = state.queue
    job = q.submit(body["videoId"], body["cid"], 60, gpu=True)["jobId"]
    assert api.post("/v1/jobs", json=body, headers=client).json()["jobId"] == job
    with q.db(True) as db:
        db.execute("UPDATE jobs SET status='gpu_analyze' WHERE id=?", (job,))
    q.update(job, 60000, ads, True)
    with q.db(True) as db:
        db.execute("UPDATE jobs SET updated=1")
    state.queue = Queue(q.path)
    state.queue.expire()
    state.http.close()
    result = api.post("/v1/jobs", json=body, headers=client).json()
    assert result["status"] == "ready" and result["segments"] == ads and result["jobId"] == job
    assert state.queue.next_job() is None


def test_provider_keys_must_be_distinct(monkeypatch):
    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setenv("INFERAFT_API_KEY", "test")
    with pytest.raises(ValueError, match="Inferaft"):
        create_app(schedule=False)


@pytest.mark.parametrize("path", ["pagelist", "playurl"])
def test_playback_does_not_retry_missing_media(api, path):
    from sponsor import api as service

    calls = []

    def reply(req):
        calls.append(req.url.path)
        if req.url.path.endswith(path):
            return httpx.Response(404)
        return httpx.Response(200, json={"code": 0, "data": [{"cid": int(body["cid"]), "duration": 60}]})

    state = api.app.state
    state.http.close()
    state.http = httpx.Client(transport=httpx.MockTransport(reply))
    first = api.post("/v1/jobs", json=body, headers=client)
    if path == "playurl":
        assert first.status_code == 200
        service.tick(state)
    else:
        assert first.status_code == 422
    second = api.post("/v1/jobs", json=body, headers=client)
    assert second.status_code == 422 and second.json()["detail"] == "video_unavailable"
    assert calls == ["/x/player/pagelist"] + (["/x/player/playurl"] if path == "playurl" else [])


def test_qiniu_key_must_be_independent(monkeypatch):
    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setenv("INFERAFT_API_KEY", "primary")
    monkeypatch.setenv("QINIU_API_KEY", "primary")
    with pytest.raises(ValueError, match="七牛云"):
        create_app(schedule=False)


@pytest.mark.parametrize("batch", [True, False])
def test_qiniu_after_primary_outage_uses_same_cache(tmp_path, monkeypatch, batch):
    from sponsor import api as service
    from sponsor import detection

    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "jobs"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official")
    monkeypatch.setenv("INFERAFT_API_KEY", "primary")
    monkeypatch.setenv("QINIU_API_KEY", "free")
    monkeypatch.setattr(detection, "QINIU_FREE_END", float("inf"))
    monkeypatch.setattr(detection, "_qiniu_cooldown", detection.QiniuCooldown())
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if req.url.host == "inferaft.com":
            return httpx.Response(503)
        assert req.url.host == "api.qnaigc.com"
        assert req.headers["authorization"] == "Bearer free"
        assert body["videoId"].encode() not in req.content
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"ads":[]}'}}]})

    app = create_app(schedule=False)
    app.state.http.close()
    app.state.http = httpx.Client(transport=httpx.MockTransport(reply))
    with TestClient(app) as c:
        q = app.state.queue
        job = q.submit(body["videoId"], body["cid"], 30, gpu=batch)["jobId"]
        with q.db(True) as db:
            db.execute("UPDATE jobs SET status=? WHERE id=?", ("gpu_analyze" if batch else "transcribing", job))
            db.execute(
                "INSERT INTO chunks(job,start,end,lines) VALUES(?,0,30000,?)",
                (job, json.dumps([[0, 30000, "这是一次普通旅行。"]])),
            )
        service.tick(app.state)
        assert q.get(job)["status"] == "ready"
        assert c.post("/v1/jobs", json=body, headers=client).json()["jobId"] == job
        assert calls == ["inferaft.com", "api.qnaigc.com"]
