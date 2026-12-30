import json
import time

from starlette.testclient import TestClient

from dashboard import collect
from sponsor.queue import Queue


def test_progress_reads_only_public_task_fields(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("进度采集不能调用命令、日志或 Kaggle")

    monkeypatch.setattr(collect, "command", forbidden)
    db = tmp_path / "jobs"
    q = Queue(db)
    uri = f"file:{db}?mode=ro"
    job = q.submit("BV1aaaaaaaaa", "1", 1026, playback=True)["jobId"]
    q.publish(job, [(0, 1026304, b"private audio")])
    q.update(job, 133070, [], False)
    with q.db(True) as c:
        c.execute("UPDATE jobs SET updated=1")
    first = collect.progress(uri)
    row = first["jobs"][0]
    assert row["status"] == "transcribing" and row["processed"] * 100 // row["duration"] == 12
    assert job not in str(first) and "private audio" not in str(first)
    q.update(job, 1026304, [], True)
    last = collect.progress(uri)
    assert last["taskAt"] >= first["taskAt"]
    assert last["jobs"][0]["ref"] == row["ref"]
    assert last["jobs"][0]["status"] == "ready"
    with q.db(True) as c:
        c.execute("UPDATE jobs SET updated=1")
    assert collect.progress(uri)["jobs"] == []


def test_progress_requires_login_and_rejects_stale_data(tmp_path, monkeypatch):
    (tmp_path / "auth").write_text("00:00")
    monkeypatch.setenv("BOARD_HOST", "bss.local")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    from dashboard import board

    monkeypatch.setattr(board, "HOST", "bss.local")
    monkeypatch.setattr(board, "PROGRESS", tmp_path / "progress.json")
    monkeypatch.setattr(board, "TITLES", tmp_path / "titles.json")
    monkeypatch.setattr(board, "sessions", {"example": time.time() + 60})
    with TestClient(board.app, base_url="https://bss.local") as client:
        assert client.get("/api/progress").status_code == 401
        client.cookies.set(board.COOKIE, "example")
        assert client.get("/api/progress").status_code == 503
        board.TITLES.write_text(json.dumps({"BV1aaaaaaaaa": ["标题", "作者"]}))
        data = {"taskAt": int(time.time() * 1000), "jobs": [{"video": "BV1aaaaaaaaa"}]}
        collect.publish(tmp_path, "progress", data)
        r = client.get("/api/progress")
        assert "no-store" in r.headers["cache-control"]
        assert r.json()["jobs"][0]["title"] == "标题"
        data["taskAt"] -= 20000
        collect.publish(tmp_path, "progress", data)
        assert client.get("/api/progress").status_code == 503
