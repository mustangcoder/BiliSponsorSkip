import hashlib
import json
import sqlite3
import time
from contextlib import closing

import httpx
from fastapi.testclient import TestClient

from dashboard.collect import route_stats
from sponsor.mobile import create_mobile


def sample(now):
    return {
        "id": "a" * 32,
        "at": now - 90,
        "line": "Altare",
        "action": "submit",
        "elapsed": 12000,
        "result": "connect_timeout",
        "switched": False,
    }


def test_routes_auth_replay_and_offline_batch(tmp_path):
    def unexpected(req):
        raise AssertionError(req.url.path)

    now = int(time.time())
    store = tmp_path / "routes.sqlite3"
    assert route_stats(now, store) is None
    for name, char in [("device", "a"), ("device-tv", "b")]:
        (tmp_path / name).write_text(hashlib.sha256((char * 64).encode()).hexdigest())
    phone = {"authorization": "Bearer " + "a" * 64}
    tv = {"authorization": "Bearer " + "b" * 64, "x-bss-device": "tv"}
    events = [
        sample(now),
        dict(sample(now), id="b" * 32, elapsed=260, result="ok", line="ColoCrossing", switched=True),
    ]
    with (
        httpx.Client(transport=httpx.MockTransport(unexpected)) as backend,
        TestClient(create_mobile(backend, tmp_path / "device", "c" * 64, "d" * 64)) as client,
    ):

        def send(rows, headers):
            return client.post("/v1/metrics", json=rows, headers=headers)

        assert send(events, {}).status_code == 401
        assert send(events, dict(phone, **{"x-bss-device": "tv"})).status_code == 403
        assert send(events, phone).json() == {"received": 2}
        assert send(events, phone).json() == {"received": 2}
        assert (
            send(
                [dict(sample(now), action="poll", line="RackNerd", result="ok", elapsed=331)], tv
            ).status_code
            == 200
        )
        for bad in [
            {"device": "tv"},
            {"elapsed": -1},
            {"result": "raw"},
            {"at": now + 86400},
            {"id": "invalid"},
        ]:
            assert send([dict(sample(now), **bad)], phone).status_code == 422
        assert send(events * 20, phone).status_code == 422
    with closing(sqlite3.connect(store)) as db:
        assert db.execute("select count(*) from attempts").fetchone()[0] == 3
    stats = route_stats(now, store)
    assert len(stats["day"]) == 3
    assert ["phone", "Altare", "submit", "connect_timeout", 1, 12000, 0] in stats["day"]
    assert ["phone", "ColoCrossing", "submit", "ok", 1, 260, 1] in stats["week"]
    assert ["tv", "RackNerd", "poll", "ok", 1, 331, 0] in stats["day"]
    assert "a" * 32 not in json.dumps(stats)
    assert not route_stats(now + 86400, store)["day"]


def test_routes_period_boundaries_and_missing_storage(tmp_path):
    p = tmp_path / "routes.sqlite3"
    p.write_text("broken")
    assert route_stats(1716220800, p) is None


def test_report_time_is_not_request_time(tmp_path):
    # 北京时间 08:00，昨晚范围截至 06:00，今天从 00:00 开始。
    import datetime

    now = int(datetime.datetime.fromisoformat("2026-12-31T08:00:00+08:00").timestamp())
    path = tmp_path / "routes.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table attempts(device,line,action,result,at,elapsed,switched,received)")
        times = [-7 * 86400, -86400, -14 * 3600, -8 * 3600, -2 * 3600, 0]
        db.executemany(
            "insert into attempts values('phone','Altare','poll','ok',?,300,1,?)",
            [(now + value, now) for value in times],
        )
    result = route_stats(now, path)
    assert result["received"]["phone"] == now
    for span, total in (("week", 5), ("day", 4), ("today", 2), ("last", 2)):
        assert result[span][0][4:] == [total, total * 300, total]
