import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dashboard import collect
from sponsor import api
from sponsor.queue import Queue

BV = "BV1pXUrzZETB"
AUTH = {"Authorization": "Bearer " + "a" * 32}
BODY = {"videoId": BV, "cid": "7"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIENT_TOKEN", "a" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "b" * 32)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "jobs"))
    monkeypatch.setenv("COMMUNITY_FIRST", "1")
    monkeypatch.setattr(api, "resolve", lambda *args: ("7", 60))
    monkeypatch.setattr(api, "community", lambda *args: {})
    with TestClient(api.create_app(schedule=False)) as http:
        yield http


def totals(q):
    with q.db() as db:
        return tuple(db.execute("SELECT sum(requests),sum(hits) FROM playback_counts").fetchone())


def test_count_once_across_lookups_polling_and_replays(client):
    q = client.app.state.queue
    assert client.post("/v1/jobs", json=BODY).status_code == 401
    assert client.post("/v1/jobs", headers=AUTH, json={}).status_code == 422
    assert totals(q) == (0, 0)
    job = client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"]
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"] == job
    assert client.get("/v1/jobs/" + job, headers=AUTH).status_code == 200
    assert totals(q) == (2, 0)
    q.publish(job, [(0, 60000, b"test")])
    q.update(job, 60000, [], True)
    assert client.post("/v1/jobs", headers=AUTH, json={"videoId": BV}).json()["status"] == "ready"
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["segments"] == []
    before = totals(q)
    assert q.cached(BV, "7")["status"] == "ready"
    assert q.submit(BV, "7", 60, gpu=True)["jobId"] == job
    assert before == totals(Queue(q.path)) == (4, 2)
    with q.db() as db:
        assert tuple(db.execute("SELECT origin,engine FROM jobs").fetchone()) == ("realtime", "CPU")


def test_community_and_fallback_are_not_cache_hits(client, monkeypatch):
    q = client.app.state.queue
    monkeypatch.setattr(api, "community", lambda *a: {"7": [{"startMs": 1000, "endMs": 5000}]})
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["source"] == "community"

    def fail(*args):
        raise api.ScanError("unavailable")

    monkeypatch.setattr(api, "community", fail)
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["status"] == "queued"
    with q.db() as db:
        row = db.execute("SELECT outcome,community FROM playback_requests ORDER BY id DESC").fetchone()
        assert tuple(row) == ("created", "fallback")
    assert totals(q) == (2, 0)


def test_batch_origin_survives_takeover_and_concurrent_hits(client):
    q = client.app.state.queue
    job = q.submit(BV, "7", 60, gpu=True)["jobId"]
    other = q.submit(BV, "8", 60, gpu=True)["jobId"]
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"] == job
    q.publish(job, [(0, 60000, b"test")])
    q.update(job, 60000, [], True)

    def play(_):
        return client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"]

    with ThreadPoolExecutor(5) as pool:
        assert set(pool.map(play, range(12))) == {job}
    assert totals(q) == (13, 12)
    with q.db() as db:
        assert [tuple(row) for row in db.execute("SELECT id,origin,engine FROM jobs ORDER BY cid")] == [
            (job, "batch", "CPU"),
            (other, "batch", "GPU"),
        ]


def test_upgrade_old_database_and_snapshot_without_inferred_sources(tmp_path, monkeypatch):
    path = tmp_path / "jobs"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY,video TEXT,cid TEXT,duration INTEGER,
            status TEXT,created INTEGER,updated INTEGER,processed INTEGER DEFAULT 0,
            segments TEXT DEFAULT '[]',error TEXT,UNIQUE(video,cid));
        """)
        db.execute(
            "INSERT INTO jobs(id,video,cid,status,updated) VALUES(?,?,?,'ready',?)",
            ("a" * 32, BV, "1", 12345),
        )
        db.executemany(
            "INSERT INTO jobs(id,video,cid,status,updated) VALUES(?,?,?,?,12345)",
            [(str(n), BV, str(n), state) for n, state in enumerate(
                ("gpu_wait", "gpu_running", "gpu_analyze", "queued"), start=3
            )],
        )
    q = Queue(path)
    q.record_playback(1999999900, True)
    q.record_playback(1999999900, False)
    q.record_playback(1900000000, True)
    q = Queue(path)
    q.submit(BV, "2", 60, gpu=True)
    monkeypatch.setattr(collect, "DB", f"file:{path}?mode=ro")
    monkeypatch.setattr(collect.time, "time", lambda: 2000000000)
    monkeypatch.setattr(collect, "command", lambda *args: "123.45 分片准备完成 job=" + "a" * 32)
    monkeypatch.setattr(collect.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    snap = collect.snapshot()
    items = {row["cid"]: row for row in snap["jobs"]}
    assert items["1"]["origin"] == "unknown" and items["1"]["source"] == "—"
    assert items["1"]["updated"] == 12345
    assert items["2"]["origin"] == "batch" and items["2"]["source"] == "GPU"
    for cid in ("3", "4", "5"):
        assert (items[cid]["origin"], items[cid]["source"]) == ("batch", "GPU")
        assert items[cid]["updated"] == 12345
    assert items["6"]["origin"] == "unknown"
    assert snap["playback"] == [[1999999900, 2, 1]]
    assert totals(q) == (3, 2)


def test_logs_unavailable_still_reports_database(client, monkeypatch):
    q = client.app.state.queue
    assert client.post("/v1/jobs", json=BODY, headers=AUTH).status_code == 200

    def cmd(*args):
        if args[0] == "journalctl":
            raise OSError("no journal")
        return ""

    monkeypatch.setattr(collect, "DB", f"file:{q.path}?mode=ro")
    monkeypatch.setattr(collect, "command", cmd)
    monkeypatch.setattr(collect.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    snap = collect.snapshot()
    assert snap["logsAvailable"] is False
    assert snap["jobs"][0]["origin"] == "realtime"
    assert snap["playback"][0][1:] == [1, 0]


def test_asr_only_no_playback_counts(client, monkeypatch):
    monkeypatch.setenv("ASR_ONLY", "1")
    with TestClient(api.create_app(schedule=False)) as asr:
        assert asr.post("/v1/jobs", headers=AUTH, json=BODY).status_code == 200
        assert totals(asr.app.state.queue) == (0, 0)
    assert totals(client.app.state.queue) == (0, 0)


def test_batch_result_found_after_resolve_counts_once(client, monkeypatch):
    q = client.app.state.queue

    def resolve(*args):
        job = q.submit(BV, "7", 60, gpu=True)["jobId"]
        with q.db(True) as db:
            db.execute("UPDATE jobs SET status='gpu_analyze' WHERE id=?", (job,))
        q.update(job, 60000, [], True)
        return "7", 60

    monkeypatch.setattr(api, "resolve", resolve)
    result = client.post("/v1/jobs", headers=AUTH, json=BODY).json()
    assert result["status"] == "ready" and totals(q) == (1, 1)
    with q.db() as db:
        assert tuple(db.execute("SELECT origin,engine FROM jobs").fetchone()) == ("batch", "GPU")


def test_bound_devices_share_one_task_and_keep_separate_requests(client, tmp_path, monkeypatch):
    import hashlib
    from threading import Barrier

    from sponsor.mobile import create_mobile

    binding = tmp_path / "device"
    devices = {}
    for device, key in (("phone", "c"), ("tv", "d")):
        token = key * 64
        path = binding if device == "phone" else tmp_path / "device-tv"
        path.write_text(hashlib.sha256(token.encode()).hexdigest())
        devices[device] = {
            "Authorization": "Bearer " + token,
            "X-BSS-Device": "tv" if device == "tv" else "",
            "X-BSS-Playback-Device": "phone" if device == "tv" else "tv",
        }

    q = client.app.state.queue
    client.headers.update(AUTH)
    barrier = Barrier(2)

    def resolve_together(*args):
        barrier.wait(timeout=5)
        return {}

    monkeypatch.setattr(api, "community", resolve_together)
    with TestClient(create_mobile(client, binding, "e" * 64, "f" * 64)) as gateway:
        def play(device):
            return gateway.post("/v1/jobs", headers=devices[device], json=BODY).json()["jobId"]

        with ThreadPoolExecutor(2) as pool:
            jobs = list(pool.map(play, devices))
        assert jobs[0] == jobs[1]
        job = jobs[0]
        assert gateway.get("/v1/jobs/" + job, headers=devices["tv"]).status_code == 200
        wrong = {**devices["phone"], "X-BSS-Device": "tv"}
        assert gateway.post("/v1/jobs", headers=wrong, json=BODY).status_code == 403
        q.publish(job, [(0, 60000, b"test")])
        q.update(job, 60000, [], True)
        assert play("tv") == play("phone") == job
        assert totals(q) == (4, 2)
    monkeypatch.setattr(collect, "DB", f"file:{q.path}?mode=ro")
    monkeypatch.setattr(collect, "command", lambda *a: "")
    monkeypatch.setattr(collect.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    snap = collect.snapshot()
    rows = snap["requests"]
    assert len(rows) == 4
    assert [r["device"] for r in rows[:2]] == ["phone", "tv"]
    assert {r["device"] for r in rows[2:]} == {"phone", "tv"}
    assert sorted(r["outcome"] for r in rows) == ["created", "hit", "hit", "reused"]
    creator = next(r["device"] for r in rows if r["outcome"] == "created")
    assert all(r["creator"] == creator and r["status"] == "ready" for r in rows)
    assert snap["jobs"][0]["creator"] == creator
    assert job not in str(snap) and "c" * 64 not in str(snap) and "d" * 64 not in str(snap)
    with Queue(q.path).db() as db:
        assert db.execute("SELECT started FROM metric_epochs").fetchone()[0] == snap["deviceSince"]
        assert db.execute("SELECT count(*) FROM playback_requests").fetchone()[0] == 4


def test_device_request_outcomes_and_page(client, monkeypatch):
    headers = {**AUTH, "X-BSS-Playback-Device": "tv"}
    monkeypatch.setattr(api, "community", lambda *a: {"7": [{"startMs": 0, "endMs": 3000}]})
    assert client.post("/v1/jobs", headers=headers, json={"videoId": BV, "page": 2}).status_code == 200

    def fail(*args):
        raise api.ScanError("private")

    monkeypatch.setattr(api, "community", fail)
    unknown = {**AUTH, "X-BSS-Playback-Device": "untrusted"}
    first = client.post("/v1/jobs", headers=unknown, json=BODY).json()
    q = client.app.state.queue
    job = q.submit(BV, "7", 60, gpu=True)["jobId"]
    assert first["jobId"] == job
    assert client.post("/v1/jobs", headers=headers, json=BODY).json()["jobId"] == job
    with q.db() as db:
        assert [tuple(r) for r in db.execute(
            "SELECT device,outcome,code,cid,page,job FROM playback_requests ORDER BY id"
        )] == [
            ("tv", "community", 200, "7", 2, None),
            ("unknown", "created", 200, "7", None, job),
            ("tv", "reused", 200, "7", None, job),
        ]
    assert totals(q) == (3, 0)


def test_client_metadata_persists_on_community_and_cache_hit(client, monkeypatch):
    q = client.app.state.queue
    monkeypatch.setattr(api, "community", lambda *a: {"7": [{"startMs": 2000, "endMs": 4000}]})
    body = {**BODY, "title": "  视频标题\n ", "author": "测试作者", "mid": "123"}
    assert client.post("/v1/jobs", headers=AUTH, json=body).json()["source"] == "community"
    with q.db() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        assert tuple(db.execute("SELECT title,author,mid FROM video_info").fetchone()) == (
            "视频标题", "测试作者", "123",
        )
    job = q.submit(BV, "7", 60, gpu=True)["jobId"]
    q.publish(job, [(0, 60000, b"fake")])
    q.update(job, 60000, [], True)
    assert client.post("/v1/jobs", headers=AUTH, json={**BODY, "title": "更新标题", "author": " "}).json()["jobId"] == job
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"] == job
    with Queue(q.path).db() as db:
        assert tuple(db.execute("SELECT title,author,mid FROM video_info").fetchone()) == (
            "更新标题", "测试作者", "123",
        )
    assert totals(q) == (3, 2)


@pytest.mark.parametrize("invalid", [{"mid": "-2"}, {"title": "a" * 151}, {"author": "x" * 61}, {"title": 7}])
def test_reject_invalid_metadata(client, invalid):
    assert client.post("/v1/jobs", headers=AUTH, json={**BODY, **invalid}).status_code == 422
    assert totals(client.app.state.queue) == (0, 0)


def test_blocked_redirects_trigger_ai_and_deduplicate(client, monkeypatch, caplog):
    import httpx

    from sponsor import watch

    seen = []

    def blocked(req):
        seen.append(req.url.host)
        assert req.url.host in watch.PRIMARY + watch.BACKUPS
        assert "authorization" not in req.headers and "cookie" not in req.headers
        return httpx.Response(302, headers={"Location": "https://not-approved.invalid/private?token=secret"})

    state = client.app.state
    monkeypatch.setattr(api, "community", watch.community)
    state.http.close()
    state.http = httpx.Client(transport=httpx.MockTransport(blocked))
    first = client.post("/v1/jobs", headers=AUTH, json=BODY)
    assert first.status_code == 200 and first.json()["status"] == "queued"
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["jobId"] == first.json()["jobId"]
    assert seen == list(watch.PRIMARY + watch.BACKUPS)
    with state.queue.db() as db:
        entries = db.execute("SELECT outcome,community,community_detail FROM playback_requests ORDER BY id").fetchall()
        assert entries[0]["outcome"] == "created" and entries[0]["community"] == "fallback"
        assert entries[0]["community_detail"].count("跳转域名未获信任") == len(seen)
        assert "secret" not in entries[0]["community_detail"] + caplog.text
        assert entries[1]["outcome"] == "reused" and entries[1]["community"] is None
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_bad_primary_range_then_mirror_hit(client, monkeypatch):
    import httpx

    from sponsor import watch

    def reply(req):
        if req.url.host == watch.PRIMARY[0]:
            raise httpx.ReadTimeout("timeout")
        end = 999 if req.url.host == watch.PRIMARY[1] else 6
        return httpx.Response(200, json=[{"videoID": BV, "segments": [
            {"cid": "7", "category": "sponsor", "segment": [2, end]},
        ]}])

    state = client.app.state
    state.http.close()
    state.http = httpx.Client(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(api, "community", watch.community)
    result = client.post("/v1/jobs", headers=AUTH, json=BODY)
    assert result.json()["source"] == "community"
    assert result.json()["segments"][0]["endMs"] == 6000
    assert state.queue.next_job() is None
    with state.queue.db() as db:
        entry = db.execute("SELECT * FROM playback_requests").fetchone()
        assert entry["community"] == "recovered" and "请求超时" in entry["community_detail"]
        assert watch.BACKUPS[0] in entry["community_detail"]


def test_community_failure_does_not_hide_other_submission_errors(client, monkeypatch):
    def unavailable(*args):
        raise api.ScanError("secret")

    def full(*args, **kwargs):
        raise OverflowError

    monkeypatch.setattr(api, "community", unavailable)
    monkeypatch.setattr(client.app.state.queue, "submit_with_creation", full)
    response = client.post("/v1/jobs", headers=AUTH, json=BODY)
    assert response.status_code == 429
    with client.app.state.queue.db() as db:
        row = db.execute("SELECT code,reason,community,community_detail FROM playback_requests").fetchone()
        assert tuple(row) == (429, "queue_full", "fallback", None)


def test_legacy_503_retries_preserve_original_request_and_match_only_same_device_part():
    def row(at, outcome, device="phone", cid="7", status=None):
        return {
            "at": at, "device": device, "video": BV, "cid": cid, "outcome": outcome, "status": status,
            "code": 503 if outcome == "error" else 200, "job": "a" * 32 if status else None,
        }

    rows = [
        row(179, "created", status="ready"), row(170, "community", device="tv"),
        row(130, "hit", cid="8", status="ready"), row(114, "error"),
        row(100, "error"), row(99, "error", cid=None), row(-300, "error"),
    ]
    collect.link_retries(rows)
    for request in rows[3:5]:
        assert request["code"] == 503 and request["reason"] == "community_unavailable"
        assert request["retry"]["at"] == 179 and request["retry"]["status"] == "ready"
        assert request["retry"]["ref"] == rows[0]["ref"]
    assert "retry" not in rows[5] and "retry" not in rows[6]
    assert "a" * 32 not in str(rows)


def test_concurrent_fallback_and_batch_share_job(client, monkeypatch):
    q = client.app.state.queue
    created = []

    def race(*args):
        created.append(q.submit(BV, "7", 60, gpu=True)["jobId"])
        raise api.ScanError("unavailable")

    monkeypatch.setattr(api, "community", race)
    response = client.post("/v1/jobs", headers=AUTH, json=BODY)
    assert response.status_code == 200 and response.json()["jobId"] == created[0]
    with q.db() as db:
        assert [tuple(r) for r in db.execute("SELECT origin,engine,status FROM jobs")] == [("batch", "CPU", "queued")]
        assert tuple(db.execute("SELECT outcome,community FROM playback_requests").fetchone()) == ("reused","fallback")
