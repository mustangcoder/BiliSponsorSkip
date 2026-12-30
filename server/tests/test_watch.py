import httpx
import pytest

from sponsor.queue import Queue
from sponsor.watch import ScanError, discover, scan

BVID = "BV1pXUrzZETB"
CID = "44675957702"
UID = "12345678"
NOW = 1800000000


def item(mid, ts, bv=BVID):
    return {
        "type": "DYNAMIC_TYPE_AV",
        "modules": {
            "module_author": {"mid": mid, "pub_ts": ts},
            "module_dynamic": {"major": {"archive": {"bvid": bv}}},
        },
    }


def fake(req):
    assert "cookie" not in req.headers or req.url.host == "api.bilibili.com"
    if req.url.path.endswith("/nav"):
        assert "SESSDATA=test" in req.headers["cookie"]
        data = {"mid": int(UID), "isLogin": True}
    elif req.url.path.endswith("/followings"):
        data = {"total": 2, "list": [{"mid": 9}, {"mid": 10}]}
    elif req.url.path.endswith("/feed/all"):
        data = {
            "has_more": False,
            "items": [
                item(9, NOW - 1),
                item(9, NOW - 1),
                item(8, NOW - 1, "BV1YjSTzEEnb"),
                item(10, NOW - 86401, "BV197411s736"),
            ],
        }
    elif req.url.path.endswith("pagelist"):
        data = [{"cid": int(CID), "duration": 300, "page": 1}, {"cid": 8, "duration": 60, "page": 2}]
    else:
        assert req.url.path.endswith("/skipSegments/59aa")
        return httpx.Response(
            200,
            json=[
                {
                    "videoID": BVID,
                    "segments": [
                        {"cid": CID, "actionType": "skip", "category": "sponsor", "segment": [10, 15]},
                        {"cid": "8", "actionType": "skip", "category": "intro", "segment": [0, 3]},
                    ],
                }
            ],
        )
    return httpx.Response(200, json={"code": 0, "data": data})


def test_scan_matching_and_idempotent(tmp_path):
    q = Queue(tmp_path / "db")
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        stats = scan(c, q, UID, "test", NOW)
        assert stats["community"] == 1 and stats["queued"] == 1
        assert q.cached(BVID, CID) is None
        job = q.cached(BVID, "8")["jobId"]
        assert scan(c, q, UID, "test", NOW + 1800)["queued"] == 0
        assert q.cached(BVID, "8")["jobId"] == job


def test_community_unavailable_does_not_trigger_ai(tmp_path):
    q = Queue(tmp_path / "db")

    def outage(req):
        if req.url.host != "api.bilibili.com":
            return httpx.Response(403)
        return fake(req)

    with httpx.Client(transport=httpx.MockTransport(outage)) as c:
        stats = scan(c, q, UID, "test", NOW)
        assert stats["deferred"] > 0
        assert q.next_job() is None
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        assert scan(c, q, UID, "test", NOW + 86401)["queued"] == 1


def test_bad_account_and_incomplete_list():
    with httpx.Client(transport=httpx.MockTransport(fake)) as c, pytest.raises(ScanError):
        discover(c, "77", "test", NOW - 86400, NOW)

    def partial(req):
        if req.url.path.endswith("/followings"):
            return httpx.Response(200, json={"code": 0, "data": {"total": 5, "list": []}})
        return fake(req)

    with httpx.Client(transport=httpx.MockTransport(partial)) as c, pytest.raises(ScanError):
        discover(c, UID, "test", NOW - 86400, NOW)


def test_cache_survives_scan_without_external_calls_for_marked_page(tmp_path):
    q = Queue(tmp_path / "db")
    for cid in [CID, "8"]:
        j = q.submit(BVID, cid, 300)["jobId"]
        q.publish(j, [(0, 300000, b"data")])
        q.update(j, 300000, [], True)

    def no_community(req):
        assert req.url.host == "api.bilibili.com"
        return fake(req)

    with httpx.Client(transport=httpx.MockTransport(no_community)) as c:
        r = scan(c, q, UID, "test", NOW)
        assert r["queued"] == 0 and r["cached"] == 2


@pytest.mark.parametrize("primary", ["", "primary"])
def test_gpu_queue_isolated_and_replayed(tmp_path, primary):
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from sponsor.api import tick
    from sponsor.gpu import advance

    q = Queue(tmp_path / "db")
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        scan(c, q, UID, "test", NOW)
        job = q.cached(BVID, "8")["jobId"]
        assert q.next_job() is None and q.claim(NOW) is None
        assert q.submit(BVID, "8", 60)["jobId"] == job
        calls = []

        def cli(*args):
            calls.append(args[:2])
            if args[:2] == ("datasets", "create"):
                from pathlib import Path

                d = Path(args[args.index("-p") + 1])
                assert {f.name for f in d.iterdir()} == {job + ".m4a", "dataset-metadata.json"}
                assert "--public" not in args
            if args[:2] == ("datasets", "status"):
                return "ready"
            if args[:2] == ("kernels", "push"):
                from pathlib import Path

                d = Path(args[args.index("-p") + 1])
                meta = json.loads((d / "kernel-metadata.json").read_text())
                assert meta["is_private"] and meta["enable_gpu"] and "NvidiaTeslaT4" in args
                src = (d / "transcribe.py").read_text()
                assert BVID not in src and "SESSDATA" not in src and UID not in src
                return "Kernel version 1 successfully pushed."
            if args[:2] == ("kernels", "status"):
                return "KernelWorkerStatus.COMPLETE"
            if args[:2] == ("kernels", "output"):
                from pathlib import Path

                path = Path(args[args.index("-p") + 1]) / "transcripts.json"
                path.write_text(
                    json.dumps(
                        {
                            "gpu": "Tesla T4",
                            "jobs": {
                                job: {
                                    "duration": 60000,
                                    "lines": [
                                        [0, 5000, "正片"],
                                        [5000, 12000, "感谢品牌赞助"],
                                        [12000, 60000, "继续"],
                                    ],
                                }
                            },
                        }
                    )
                )
            return ""

        with (
            patch("sponsor.gpu.cli", cli),
            patch("sponsor.gpu.audio", side_effect=lambda c, v, i, d: d.write_bytes(b"audio")),
        ):
            for _ in range(5):
                advance(c, Queue(tmp_path / "db"), "testuser")
        assert calls.count(("kernels", "push")) == 1
        assert q.claim(NOW) is None

        providers = []

        def llm(req):
            providers.append(req.url.host)
            if req.url.host == "inferaft.com":
                assert req.headers["authorization"] == "Bearer primary"
                return httpx.Response(429)
            assert req.url.host == "api.deepseek.com"
            assert req.headers["authorization"] == "Bearer test"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": '{"ads":[{"first":1,"last":1}]}'}}
                    ]
                },
            )

        with httpx.Client(transport=httpx.MockTransport(llm)) as model:
            tick(SimpleNamespace(queue=q, http=model, key="test", model="test", inferaft_key=primary))
        assert providers == (["inferaft.com"] if primary else []) + ["api.deepseek.com"]
        assert q.get(job)["segments"] == [{"category": "sponsor", "startMs": 5000, "endMs": 12000}]
        assert q.get(job)["status"] == "ready"
        assert q.prefix(job)[1] == []
        assert scan(c, q, UID, "test", NOW + 1800)["queued"] == 0


def test_account_and_feed_pagination(tmp_path):
    q = Queue(tmp_path / "db")

    def paged(req):
        if req.url.path.endswith("/followings"):
            return httpx.Response(
                200, json={"code": 0, "data": {"total": 2, "list": [{"mid": int(req.url.params["pn"]) + 8}]}}
            )
        if req.url.path.endswith("/feed/all"):
            if not req.url.params.get("offset"):
                data = {"has_more": True, "offset": "two", "items": [item(9, NOW - 1)]}
            else:
                assert req.url.params["offset"] == "two"
                data = {"has_more": False, "items": [item(10, NOW - 86400, "BV197411s736")]}
            return httpx.Response(200, json={"code": 0, "data": data})
        return fake(req)

    with httpx.Client(transport=httpx.MockTransport(paged)) as c:
        count, vid = discover(c, UID, "test", NOW - 86400, NOW)
        assert count == 2 and len(vid) == 2
        with pytest.raises(ScanError):
            scan(c, q, "123", "test", NOW)
        with q.db() as db:
            assert db.execute("select count(*) from watch_state").fetchone()[0] == 0


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 404, 200])
def test_bad_community_response_never_enqueues(tmp_path, status):
    def bad(req):
        if req.url.host == "api.bilibili.com":
            return fake(req)
        return httpx.Response(status, html="<html>login</html>")

    q = Queue(tmp_path / "db")
    with httpx.Client(transport=httpx.MockTransport(bad)) as c:
        assert scan(c, q, UID, "test", NOW)["deferred"] == 1
        assert q.cached(BVID, CID) is None and q.cached(BVID, "8") is None


def test_invalid_gpu_timestamps_and_partial_failure(tmp_path):
    from sponsor.gpu import ingest

    q = Queue(tmp_path / "db")
    a, b = [q.submit(BVID, cid, 60, gpu=True)["jobId"] for cid in [CID, "8"]]
    with q.db(True) as db:
        db.execute("UPDATE jobs SET status='gpu_running'")
    output = {
        "gpu": "Tesla T4",
        "jobs": {
            a: {"duration": 60000, "lines": [[0, 70000, "越界"]]},
            b: {"duration": 60000, "lines": [[0, 60000, "可用"]]},
        },
    }
    with pytest.raises(ValueError):
        ingest(q, "id", [a], output)
    ingest(q, "id", [a, b], output)
    assert q.get(a)["status"] == "failed"
    assert q.next_job()["id"] == b and q.claim(NOW) is None


def test_watch_disabled_in_asr_only(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sponsor.api import create_app

    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("CLIENT_TOKEN", "c" * 32)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "asr"))
    monkeypatch.setenv("ASR_ONLY", "1")
    monkeypatch.setenv("WATCH_ENABLED", "1")
    monkeypatch.delenv("WATCH_UID", raising=False)
    with TestClient(create_app()) as c:
        assert c.get("/health").json() == {"ok": True}


def test_interval_restarts_and_retries(tmp_path, monkeypatch):
    import threading
    from unittest.mock import Mock

    from sponsor import watch

    q = Queue(tmp_path / "db")
    session = tmp_path / "test.session"
    session.write_text("test")
    session.chmod(0o600)
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    clock = Mock()
    clock.time.return_value = NOW
    monkeypatch.setattr(watch, "time", clock)

    def empty(client, uid, key, since, until):
        assert key == "test" and since == NOW - 86400 and until == NOW
        return 0, {}

    monkeypatch.setattr(watch, "discover", empty)
    watch.run_watcher(q, stop, UID, session, threading.Event())
    stop.wait.assert_called_once_with(1800)
    clock.time.return_value = NOW + 30
    stop.is_set.side_effect = [False, True]
    watch.run_watcher(Queue(tmp_path / "db"), stop, UID, session, threading.Event())
    stop.wait.assert_called_with(1770)
    clock.time.return_value = NOW + 1800
    session.chmod(0o644)
    stop.is_set.side_effect = [False, True]
    watch.run_watcher(q, stop, UID, session, threading.Event())
    stop.wait.assert_called_with(300)
    with q.db() as db:
        assert db.execute("SELECT scanned FROM watch_state").fetchone()[0] == NOW


def test_login_only_saves_session_for_matched_uid(tmp_path, monkeypatch, capsys):
    from sponsor import login

    def passport(req):
        if req.url.path.endswith("generate"):
            return httpx.Response(
                200, json={"data": {"url": "https://passport.bilibili.com/test", "qrcode_key": "example"}}
            )
        if req.url.path.endswith("poll"):
            return httpx.Response(
                200,
                json={"data": {"code": 0}},
                headers={"set-cookie": "SESSDATA=test; Secure; Domain=.bilibili.com; Path=/"},
            )
        return fake(req)

    monkeypatch.setattr(login.time, "sleep", lambda n: None)
    dest = tmp_path / "auth.session"
    with httpx.Client(transport=httpx.MockTransport(passport)) as client:
        with pytest.raises(ValueError):
            login.login(client, "99", dest)
        assert not dest.exists()
        login.login(client, UID, dest)
        assert dest.read_text() == "test" and dest.stat().st_mode & 0o777 == 0o600
        assert "SESSDATA=" not in capsys.readouterr().out


def test_whole_following_batch_uses_one_kaggle_submission(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from sponsor import gpu

    q = Queue(tmp_path / "db")
    for i in range(62):
        q.submit(BVID, str(i + 1), 900, gpu=True)
    calls = []

    def submit(*args):
        calls.append(args[:2])
        if args[:2] == ("datasets", "create"):
            path = Path(args[args.index("-p") + 1])
            assert len(list(path.glob("*.m4a"))) == 62
        if args[:2] == ("datasets", "status"):
            return "ready"
        if args[:2] == ("kernels", "status"):
            return "KernelWorkerStatus.QUEUED"
        return ""

    monkeypatch.setattr(gpu, "cli", submit)
    monkeypatch.setattr(gpu, "audio", lambda c, v, i, d: d.write_bytes(b"demo"))
    for _ in range(4):
        gpu.advance(None, Queue(tmp_path / "db"), "testuser")
    assert calls.count(("kernels", "push")) == 1
    with q.db() as db:
        assert len(json.loads(db.execute("select jobs from gpu_batch").fetchone()[0])) == 62
    assert q.next_job() is None and q.claim(NOW) is None


def test_community_redirect_rules_and_batch_recovery(tmp_path):
    from dashboard.collect import scan_history
    from sponsor import watch

    seen = []

    def outage(req):
        if req.url.host == "api.bilibili.com":
            return fake(req)
        seen.append(req.url.host)
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": f"https://{watch.BACKUPS[0]}{req.url.path}"})
        if len(seen) == 2:
            return httpx.Response(302, headers={"Location": "https://outside.invalid/"})
        if len(seen) == 3:
            return httpx.Response(302, headers={"Location": f"https://{watch.BACKUPS[1]}{req.url.path}?key=secret"})
        return httpx.Response(503)

    q = Queue(tmp_path / "db")
    with httpx.Client(transport=httpx.MockTransport(outage)) as c:
        result = scan(c, q, UID, "test", NOW)
        assert result["deferred"] == 1 and result["queued"] == 0
    assert set(seen) == set(watch.PRIMARY + watch.BACKUPS) and len(seen) == len(set(seen))
    with q.db() as db:
        assert db.execute("SELECT count(*) FROM watch_pending").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        assert scan(c, q, UID, "test", NOW + 1800)["queued"] == 1
    with q.db() as db:
        first, second = scan_history(db, NOW - 1, NOW + 1801)
        original = first["items"][0]
        assert "HTTP 503" in original["reason"] and "secret" not in original["reason"]
        assert original["retryAt"] == second["at"] and original["retryDecision"] == "community"
        assert not db.execute("SELECT 1 FROM watch_pending").fetchone()
