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


def test_non_ai_responses_are_not_cache_hits(client, monkeypatch):
    q = client.app.state.queue
    monkeypatch.setattr(api, "community", lambda *a: {"7": [{"startMs": 1000, "endMs": 5000}]})
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).json()["source"] == "community"

    def fail(*args):
        raise api.ScanError("unavailable")

    monkeypatch.setattr(api, "community", fail)
    assert client.post("/v1/jobs", headers=AUTH, json=BODY).status_code == 503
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
