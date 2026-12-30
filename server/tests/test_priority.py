import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from sponsor import gpu
from sponsor.queue import Queue

BV = "BV1aaaaaaaaa"


def batch(q, ids, stage="submitted"):
    with q.db(True) as db:
        db.execute("INSERT INTO gpu_batch VALUES(?,?,?)", ("a" * 20, stage, json.dumps(ids)))
        db.executemany("UPDATE jobs SET status='gpu_running' WHERE id=?", [(j,) for j in ids])
        if stage == "submitted":
            db.execute("INSERT INTO gpu_dispatch(batch,ticket) VALUES(?,?)", ("a" * 20, "b" * 64))


def test_realtime_moves_ahead_of_queue_and_batched_analysis(tmp_path):
    q = Queue(tmp_path / "db")
    q.submit(BV, "2", 60)
    other = q.submit(BV, "3", 60, gpu=True)["jobId"]
    with q.db(True) as db:
        db.execute("UPDATE jobs SET status='gpu_analyze' WHERE id=?", (other,))
    job = q.submit(BV, "1", 60, gpu=True)["jobId"]

    def play(i):
        return q.cached(BV, "1", playback=True)["jobId"]

    with ThreadPoolExecutor(6) as pool:
        assert set(pool.map(play, range(12))) == {job}
    assert q.next_job()["id"] == job
    assert q.submit(BV, "1", 60, gpu=True)["jobId"] == job
    q.publish(job, [(0, 60000, b"pcm")])
    # 播放仍在等首个分片时，空闲的分析线程可以先处理批量任务。
    assert q.next_job(stage="analysis")["id"] == other
    claim = q.claim(1)
    assert claim["job"] == job
    assert q.complete(claim["lease"], [], 2)
    assert q.next_job(stage="analysis")["id"] == job


def test_cpu_claims_watched_chunks_first_without_stealing_leases(tmp_path):
    q = Queue(tmp_path / "db")
    a, b = [q.submit(BV, c, 60, playback=True)["jobId"] for c in ("1", "2")]
    for j in [a, b]:
        q.publish(j, [(0, 30000, b"pcm"), (30000, 60000, b"pcm")])
    assert q.claim(1)["job"] == b
    q.cached(BV, "1", playback=True)
    assert [q.claim(2)["job"] for _ in range(3)] == [a, a, b]
    assert q.claim(3) is None


@pytest.mark.parametrize("first", ["cpu", "gpu"])
def test_exclusive_handoff_and_restart(tmp_path, first):
    q = Queue(tmp_path / "db")
    a, b = [q.submit(BV, c, 60, gpu=True)["jobId"] for c in ("1", "2")]
    batch(q, [a, b])
    if first == "cpu":
        q.cached(BV, "1", playback=True)
    assert q.claim_gpu("a" * 20, "c" * 64) is None
    expected = [b] if first == "cpu" else [a, b]
    assert q.claim_gpu("a" * 20, "b" * 64) == expected
    q = Queue(q.path)
    assert q.cached(BV, "1", playback=True)["jobId"] == a
    assert q.claim_gpu("a" * 20, "b" * 64) == expected
    if first == "cpu":
        assert q.next_job()["id"] == a
        q.publish(a, [(0, 60000, b"pcm")])
        q.update(a, 60000, [], True)
    else:
        assert q.next_job() is None
    result = {"duration": 60000, "lines": [[1000, 2000, "正文"]]}
    gpu.ingest(q, "a" * 20, [a, b], {"gpu": "T4", "jobs": {k: result for k in expected}})
    if first == "cpu":
        assert q.get(a)["status"] == "ready"
    assert q.next_job()["id"] == expected[0]
    assert q.claim_gpu("a" * 20, "b" * 64) is None


def test_handoff_during_upload(tmp_path):
    q = Queue(tmp_path / "db")
    a, b = [q.submit(BV, c, 60, gpu=True)["jobId"] for c in ("1", "2")]

    def fake(*args):
        q.cached(BV, "1", playback=True)

    with (
        patch("sponsor.gpu.audio", side_effect=lambda c, v, i, d: d.write_bytes(b"audio")),
        patch("sponsor.gpu.cli", fake),
    ):
        gpu.upload(None, q, "owner", tmp_path)
    assert q.next_job()["id"] == a
    with q.db() as db:
        assert json.loads(db.execute("SELECT jobs FROM gpu_batch").fetchone()[0]) == [b]


def test_gateway_takeover_and_late_receipt(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sponsor.api import create_app

    for key, value in {
        "CLIENT_TOKEN": "a" * 32,
        "WORKER_TOKEN": "b" * 32,
        "DEEPSEEK_API_KEY": "mock",
        "DB_PATH": str(tmp_path / "db"),
    }.items():
        monkeypatch.setenv(key, value)
    app = create_app(schedule=False)
    q = app.state.queue
    a, b = [q.submit(BV, c, 60, gpu=True)["jobId"] for c in ("1", "2")]
    batch(q, [a, b])
    h = {"Authorization": "Bearer " + "a" * 32}
    with TestClient(app) as client:
        for i in range(3):
            job = client.post("/v1/jobs", headers=h, json={"videoId": BV, "cid": "1"}).json()
            assert job["jobId"] == a
        assert q.next_job()["id"] == a
        body = {"batch": "a" * 20, "ticket": "b" * 64}
        assert client.post("/internal/gpu/start", json=body).status_code == 401
        assert client.post("/internal/gpu/start", headers=h, json=body).json() == {"jobs": [b]}
        q.publish(a, [(0, 60000, b"cpu")])
        stale = {"duration": 60000, "lines": [[1, 2000, "迟到的转录"]]}
        gpu.ingest(q, "a" * 20, [a, b], {"gpu": "T4", "jobs": {a: stale, b: stale}})
        assert q.get(a)["status"] == "transcribing"
        assert q.claim(1)["audio"] == b"cpu"
        assert client.post("/internal/gpu/start", headers=h, json=body).status_code == 403


def test_gpu_error_does_not_overwrite_promoted_job(tmp_path):
    q = Queue(tmp_path / "db")
    a, b = [q.submit(BV, c, 60, gpu=True)["jobId"] for c in ("1", "2")]
    batch(q, [a, b])
    q.cached(BV, "1", playback=True)
    with patch("sponsor.gpu.cli", return_value="KernelWorkerStatus.ERROR"):
        gpu.advance(None, q, "owner")
    assert q.next_job()["id"] == a and q.get(b)["status"] == "failed"


def test_no_kernel_when_last_job_was_promoted(tmp_path):
    q = Queue(tmp_path / "db")
    job = q.submit(BV, "1", 60, gpu=True)["jobId"]
    batch(q, [job], "data")
    q.cached(BV, "1", playback=True)
    with patch("sponsor.gpu.cli", return_value="ready") as cli:
        gpu.advance(None, q, "owner")
    assert cli.call_count == 1
    assert q.next_job()["id"] == job
    with q.db() as db:
        assert not db.execute("select * from gpu_batch").fetchall()


def test_two_writers_race_for_same_video(tmp_path):
    import threading

    for i in range(20):
        q = Queue(tmp_path / str(i))
        job = q.submit(BV, "1", 60, gpu=True)["jobId"]
        batch(q, [job])
        sync = threading.Barrier(2)
        with ThreadPoolExecutor(2) as pool:
            gpu_future = pool.submit(lambda sync=sync, q=q: (sync.wait(), q.claim_gpu("a" * 20, "b" * 64))[1])
            sync.wait()
            assert q.cached(BV, "1", playback=True)["jobId"] == job
            picked = gpu_future.result()
        assert (picked == [job] and q.next_job() is None) or (picked == [] and q.next_job()["id"] == job)


def test_submit_script_contains_only_eligible_jobs_and_claim_is_atomic(tmp_path, monkeypatch):
    import ast

    q = Queue(tmp_path / "db")
    a, b = [q.submit(BV, c, 60, gpu=True)["jobId"] for c in ("1", "2")]
    batch(q, [a, b], "data")
    cert = tmp_path / "ca.crt"
    cert.write_text("public ca")
    monkeypatch.setenv("GPU_DISPATCH_URL", "https://example.com/v1/gpu/start")
    monkeypatch.setenv("GPU_DISPATCH_CA", str(cert))

    def cli(*args):
        from pathlib import Path

        if args[:2] == ("datasets", "status"):
            q.cached(BV, "1", playback=True)
            return "ready"
        src = (Path(args[args.index("-p") + 1]) / "transcribe.py").read_text()
        compile(src, "transcribe.py", "exec")
        files, url, ca, ident, ticket = ast.literal_eval(src.split("run(*")[-1].strip()[:-1])
        assert files == {b: b + ".m4a"} and ca == "public ca" and url.endswith("/v1/gpu/start")
        assert q.claim_gpu(ident, ticket) == [b]

    with patch("sponsor.gpu.cli", cli):
        gpu.advance(None, q, "owner")
    assert q.next_job()["id"] == a
