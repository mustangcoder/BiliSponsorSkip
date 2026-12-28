from concurrent.futures import ThreadPoolExecutor

import pytest

from sponsor.detection import Utterance
from sponsor.queue import Queue

video = "BV1pXUrzZETB"


def create(q):
    return q.submit(video, "123", 40)["jobId"]


def test_dedup_restart_and_no_late_overwrite(tmp_path):
    q = Queue(tmp_path / "d")
    with ThreadPoolExecutor(6) as pool:
        ids = list(pool.map(lambda _: create(q), range(12)))
    assert len(set(ids)) == 1
    job = ids[0]
    assert q.get(job)["status"] == "queued"
    assert q.next_job()["id"] == job
    q.publish(job, [(0, 20000, b"a"), (20000, 40000, b"b")])
    one, two = q.claim(1), q.claim(2)
    assert one["audio"] == b"a" and two["audio"] == b"b" and q.claim(3) is None
    lines = [Utterance(start=150, end=900, text="领券")]
    assert q.complete(two["lease"], lines, 3)
    assert q.prefix(job) == (0, [], False)
    new = q.claim(100)
    assert new["audio"] == b"a"
    assert not q.complete(one["lease"], lines, 101)
    assert q.complete(new["lease"], lines, 101)
    end, merged, done = q.prefix(job)
    assert done and end == 40000 and [l.start for l in merged] == [150, 20150]
    q.update(job, end, [], done)
    assert Queue(tmp_path / "d").get(job)["status"] == "ready"
    assert create(q) == job and q.next_job() is None


def test_retry_limit_and_earlier_partial_result(tmp_path):
    q = Queue(tmp_path / "d")
    j = create(q)
    q.publish(j, [(0, 20000, b"a"), (20000, 40000, b"b")])
    first = q.claim(0)
    with pytest.raises(ValueError):
        q.complete(first["lease"], [Utterance(start=3, end=20100, text="超出分片")], 1)
    assert q.complete(first["lease"], [], 1)
    ad = {"startMs": 5000, "endMs": 9000, "category": "sponsor"}
    q.update(j, 20000, [ad], False)
    assert q.get(j)["segments"] == [ad] and q.get(j)["status"] == "transcribing"
    for t in (10, 110, 210):
        assert q.claim(t)
    assert q.claim(310) is None
    assert q.get(j)["status"] == "failed"


@pytest.mark.parametrize("segments", [[], [{"category": "sponsor", "startMs": 100, "endMs": 3000}]])
def test_ai_result_survives_ttl_and_reopening(tmp_path, segments):
    db = tmp_path / "queue"
    q = Queue(db)
    j = create(q)
    q.publish(j, [(0, 40000, b"a")])
    q.update(j, 40000, segments, True)
    with q.db(True) as con:
        con.execute("UPDATE jobs SET updated=1")
    q = Queue(db)
    q.expire()
    assert q.get(j)["segments"] == segments
    assert q.cached(video, "123")["status"] == "ready"
    assert create(q) == j
    assert q.next_job() is None
