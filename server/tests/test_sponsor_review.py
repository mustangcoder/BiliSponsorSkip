"""自动跳过保护及三种任务来源的幂等测试。"""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from sponsor import api
from sponsor.detection import Utterance
from sponsor.queue import Queue

VIDEO = "BV1aaaaaaaaa"


@pytest.mark.parametrize("mode", ["batch", "realtime", "mixed"])
def test_concurrent_dedup(tmp_path, mode):
    q = Queue(tmp_path / "db")
    flags = [True] * 20 if mode == "batch" else [False] * 20 if mode == "realtime" else [True, False] * 10
    with ThreadPoolExecutor(8) as pool:
        jobs = list(pool.map(lambda gpu: q.submit(VIDEO, "1", 196, gpu=gpu), flags))
    assert len({job["jobId"] for job in jobs}) == 1
    with q.db() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert q.submit(VIDEO, "2", 196, gpu=True)["jobId"] != jobs[0]["jobId"]


@pytest.mark.parametrize("gpu_first", [True, False])
def test_batch_and_click_reuse_inflight_and_finished(tmp_path, gpu_first):
    q = Queue(tmp_path / "db")
    j = q.submit(VIDEO, "1", 120, gpu=gpu_first)["jobId"]
    for stage in ["gpu_wait", "gpu_running", "gpu_analyze"] if gpu_first else ["queued", "transcribing"]:
        with q.db(True) as db:
            db.execute("UPDATE jobs SET status=? WHERE id=?", (stage, j))
        assert q.submit(VIDEO, "1", 120, gpu=not gpu_first)["jobId"] == j
    q.update(j, 120000, [], True)
    assert Queue(q.path).submit(VIDEO, "1", 120, gpu=not gpu_first)["jobId"] == j
    assert q.next_job() is None


def test_short_video_analyzed_once_even_with_concurrent_clicks(tmp_path, monkeypatch):
    q = Queue(tmp_path / "db")
    state = SimpleNamespace(queue=q, http=None, key="fake", model="fake")
    calls = []

    def fake(client, lines, *args):
        calls.append(len(lines))
        return []

    monkeypatch.setattr(api, "detect", fake)
    j = q.submit(VIDEO, "1", 300)["jobId"]
    q.publish(j, [(i, i + 20000, b"a") for i in range(0, 300000, 20000)])
    for i in range(15):
        lease = q.claim(i)["lease"]
        q.complete(lease, [Utterance(start=200, end=15000, text="讲解")], i + 1)
        assert q.submit(VIDEO, "1", 300, gpu=True)["jobId"] == j
        api.tick(state)
    assert calls == [15]
    assert q.get(j)["status"] == "ready"


@pytest.mark.parametrize(
    ("old", "fresh", "kept"),
    [
        ([], [(8850, 160740)], False),
        ([], [(0, 50000), (55000, 110000)], False),
        ([(0, 45000)], [(50000, 110000)], False),
        ([], [(1000, 101000)], True),
        ([], [(30000, 55000)], True),
    ],
)
def test_coverage_includes_previous_windows(old, fresh, kept, monkeypatch):
    import json

    def segments(pairs):
        return [{"startMs": s, "endMs": e, "category": "sponsor"} for s, e in pairs]

    monkeypatch.setattr(api, "detect", lambda *args: segments(fresh))
    job = {
        "id": "test",
        "duration": 200000,
        "processed": 50000 if old else 0,
        "segments": json.dumps(segments(old)),
    }
    state = SimpleNamespace(http=None, key="fake", model="fake")
    assert api.analyze(state, job, [], 200000, True) == (segments(old + fresh) if kept else [])
