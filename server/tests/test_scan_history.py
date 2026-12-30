import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from sponsor import watch
from sponsor.queue import Queue

UID = "43"
BV = "BV1abcdefghj"
NOW = 1798542000


def feed(req):
    path = req.url.path
    if path.endswith("/nav"):
        data = {"mid": UID, "isLogin": True}
    elif path.endswith("/followings"):
        data = {"total": 1, "list": [{"mid": 24}]}
    elif path.endswith("/feed/all"):
        item = {
            "type": "DYNAMIC_TYPE_AV",
            "modules": {
                "module_author": {"mid": 24, "pub_ts": NOW - 30, "name": "测试 UP"},
                "module_dynamic": {"major": {"archive": {"bvid": BV, "title": "测试视频"}}},
            },
        }
        data = {"items": [item, item], "has_more": False}
    elif path.endswith("/pagelist"):
        assert "cookie" not in req.headers
        data = [{"cid": i, "duration": 60 if i != 4 else 10000} for i in range(1, 5)]
    else:
        raise AssertionError("unexpected request")
    return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture
def q(tmp_path):
    return Queue(tmp_path / "test.db")


def test_per_part_decisions_persist_and_cursor_is_independent(q, monkeypatch):
    monkeypatch.setattr(watch, "community", lambda *a: {"2": [1]})
    q.submit(BV, "1", 60, playback=True)
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        stats = watch.scan(http, q, UID, "token", NOW)
        assert [stats[k] for k in ("videos", "cached", "community", "queued", "unsupported")] == [1] * 5
        watch.scan(http, q, UID, "token", NOW + 1800)
    with Queue(q.path).db() as db:
        assert tuple(db.execute("SELECT title,author,mid,published FROM video_info").fetchone()) == (
            "测试视频",
            "测试 UP",
            "24",
            NOW - 30,
        )
        assert [tuple(r) for r in db.execute("SELECT kind,status FROM watch_runs ORDER BY id")] == [
            ("daily", "done"),
            ("regular", "done"),
        ]
        assert [r[0] for r in db.execute("SELECT decision FROM watch_items WHERE run=1 ORDER BY cid")] == [
            "cached",
            "community",
            "queued",
            "unsupported",
        ]
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2


def test_daily_catches_late_upload_and_does_not_repeat_after_restart(q, monkeypatch):
    monkeypatch.setattr(watch, "community", lambda *a: {})
    with q.db(True) as db:
        db.execute("INSERT INTO watch_state VALUES(?,?)", (UID, NOW + 600))
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        assert watch.scan(http, q, UID, "token", NOW + 2400)["queued"] == 3
        assert watch.scan(http, Queue(q.path), UID, "token", NOW + 4200)["videos"] == 0
        assert watch.scan(http, q, UID, "token", NOW + 86400 + 2400)["videos"] == 0
    with q.db() as db:
        assert [r[0] for r in db.execute("SELECT kind FROM watch_runs ORDER BY id")] == [
            "daily",
            "regular",
            "daily",
        ]


def test_scan_error_does_not_leak_or_advance(q, monkeypatch):
    def fail(*a):
        raise watch.ScanError("SESSDATA=private")

    monkeypatch.setattr(watch, "discover", fail)
    with pytest.raises(watch.ScanError):
        watch.scan(None, q, UID, "test", NOW)
    with q.db() as db:
        r = db.execute("SELECT * FROM watch_runs").fetchone()
        assert r["status"] == "failed" and r["error"] == "ScanError" and "private" not in str(dict(r))
        assert not db.execute("SELECT * FROM watch_state").fetchall()


def test_deferred_then_retry(q, monkeypatch):
    def fail(*args):
        raise watch.ScanError("unavailable")

    monkeypatch.setattr(watch, "community", fail)
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        assert watch.scan(http, q, UID, "test", NOW)["deferred"] == 1
        monkeypatch.setattr(watch, "community", lambda *a: {})
        monkeypatch.setattr(watch, "discover", lambda *a: (1, {}))
        result = watch.scan(http, q, UID, "test", NOW + 3600)
    assert result["videos"] == 0 and result["queued"] == 3
    with q.db() as db:
        assert (
            db.execute("SELECT reason FROM watch_items WHERE decision='deferred'").fetchone()[0]
            == "ScanError"
        )
        assert db.execute("SELECT count(*) FROM watch_items WHERE retry=1").fetchone()[0] == 4
        assert not db.execute("SELECT * FROM watch_pending").fetchall()


def test_failure_ledger_survives_cleanup_and_parallel_retry(q):
    first = q.submit(BV, "1", 60, gpu=True)["jobId"]
    q.fail(first, "gpu_failed")
    with q.db(True) as db:
        db.execute("UPDATE jobs SET updated=0")
    q.expire()
    assert q.get(first) is None
    with ThreadPoolExecutor(6) as pool:
        ids = set(pool.map(lambda _: q.submit(BV, "1", 60, playback=True)["jobId"], range(9)))
    assert len(ids) == 1
    second = ids.pop()
    with q.db(True) as db:
        db.execute("UPDATE jobs SET status='failed',error='worker_timeout',updated=10 WHERE id=?", (second,))
    third = q.submit(BV, "1", 60, gpu=True)["jobId"]
    with Queue(q.path).db() as db:
        assert [
            tuple(r) for r in db.execute("SELECT job,error,retry_job FROM job_failures ORDER BY rowid")
        ] == [(first, "gpu_failed", second), (second, "worker_timeout", third)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_real_time_race_counted_as_reuse(q, monkeypatch):
    def race(*args):
        q.submit(BV, "1", 60, playback=True)
        return {}

    monkeypatch.setattr(watch, "community", race)
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        result = watch.scan(http, q, UID, "test", NOW)
    assert (result["queued"], result["cached"]) == (2, 1)
    with q.db() as db:
        assert db.execute("select origin from jobs where cid='1'").fetchone()[0] == "realtime"


def test_snapshot_and_daily_archive_no_credentials(q, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from dashboard import collect

    monkeypatch.setattr(watch, "community", lambda *a: {"2": [1]})
    monkeypatch.setattr(collect, "command", lambda *args: "")
    monkeypatch.setattr(collect.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(collect, "DB", f"file:{q.path}?mode=ro")
    monkeypatch.setattr(time, "time", lambda: NOW)
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        watch.scan(http, q, UID, "secret-session", NOW)
    first = q.cached(BV, "1")["jobId"]
    q.fail(first, "analysis_failed")
    monkeypatch.setattr(time, "time", lambda: NOW + 1810)
    second = q.submit(BV, "1", 60, playback=True)["jobId"]
    q.publish(second, [(0, 60000, b"audio")])
    q.update(second, 60000, [], True)
    s = collect.snapshot(archive=tmp_path)
    assert len(s["scans"]) == 1
    assert len(s["scans"][0]["items"]) == 4 and s["scans"][0]["items"][0]["mid"] == "24"
    assert s["jobs"][0]["title"] == "测试视频"
    assert s["failures"][0]["retryStatus"] == "ready"
    assert s["failures"][0]["retried"] == NOW + 1810
    assert not any(v in json.dumps(s) for v in [first, second, "secret-session"])
    monkeypatch.setattr(time, "time", lambda: NOW + 10 * 86400)
    assert collect.snapshot(archive=tmp_path)["scans"] == []
    saved = list(tmp_path.glob("scans-*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text()) == s["scans"]
    assert not any(v in saved[0].read_text() for v in [first, second, "secret-session"])


def test_retry_cannot_erase_known_title(q):
    with q.db(True) as db:
        watch.save_info(db, [(BV, "标题", "UP", "24", NOW)])
        watch.save_info(db, [(BV, None, None, "24", NOW)])
        assert db.execute("SELECT title,author FROM video_info").fetchone()["author"] == "UP"


def test_upgrade_runs_once_even_with_recent_legacy_cursor(q, monkeypatch, tmp_path):
    from threading import Event
    from unittest.mock import Mock

    with q.db(True) as db:
        db.execute("INSERT INTO watch_state VALUES(?,?)", (UID, NOW - 60))
    session = tmp_path / "session"
    session.write_text("token")
    session.chmod(0o600)
    monkeypatch.setattr(watch, "discover", lambda *a: (1, {}))
    monkeypatch.setattr(time, "time", lambda: NOW)
    for _ in range(2):
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        watch.run_watcher(q, stop, UID, session, Event())
    with q.db() as db:
        assert (
            db.execute("SELECT count(*) FROM watch_runs WHERE kind='daily' AND status='done'").fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("code", [-404, 404])
def test_missing_video_skipped_on_first_scan_and_rediscovery(q, code):
    calls = []

    def missing(req):
        if req.url.path.endswith("/pagelist"):
            calls.append(req.url.path)
            return httpx.Response(404) if code == 404 else httpx.Response(200, json={"code": code})
        return feed(req)

    with httpx.Client(transport=httpx.MockTransport(missing)) as http:
        stats = watch.scan(http, q, UID, "test", NOW)
        assert stats["unavailable"] == 1 and not stats["deferred"]
        assert watch.scan(http, Queue(q.path), UID, "test", NOW + 60)["unavailable"] == 1
    assert len(calls) == 1
    with q.db() as db:
        assert not db.execute("SELECT * FROM watch_pending").fetchall()
        assert not db.execute("SELECT * FROM jobs").fetchall()
        assert db.execute("SELECT unavailable FROM video_info").fetchone()[0]


def test_previous_playurl_404_does_not_block_other_parts(q, monkeypatch):
    job = q.submit(BV, "1", 60, gpu=True)["jobId"]
    q.fail(job, "video_unavailable")
    monkeypatch.setattr(watch, "community", lambda *args: {})
    with httpx.Client(transport=httpx.MockTransport(feed)) as http:
        stats = watch.scan(http, q, UID, "test", NOW)
    assert stats["unavailable"] == 1 and stats["queued"] == 2 and not stats["deferred"]
