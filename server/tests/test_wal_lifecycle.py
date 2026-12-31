import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sponsor.api import create_app


@pytest.mark.parametrize("asr_only", [False, True])
def test_wal_survives_short_connections_but_does_not_pin_a_snapshot(tmp_path, monkeypatch, asr_only):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "jobs"))
    monkeypatch.setenv("CLIENT_TOKEN", "a" * 32)
    monkeypatch.setenv("WORKER_TOKEN", "b" * 32)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setenv("ASR_ONLY", "1" if asr_only else "0")
    monkeypatch.setenv("WATCH_ENABLED", "0")
    app = create_app(schedule=False)
    q = app.state.queue
    wal = Path(str(q.path) + "-wal")
    shm = Path(str(q.path) + "-shm")

    with TestClient(app):
        assert wal.is_file() and shm.is_file()
        original = (wal.stat().st_ino, shm.stat().st_ino)
        jid = q.submit("BV1aaaaaaaaa", "123", 60)["jobId"]
        for _ in range(4):
            assert q.next_job()["id"] == jid
            with closing(sqlite3.connect(Path(q.path).as_uri() + "?mode=ro", uri=True)) as reader:
                assert reader.execute("SELECT count(*) FROM jobs").fetchone() == (1,)
            assert (wal.stat().st_ino, shm.stat().st_ino) == original
        with closing(sqlite3.connect(q.path, timeout=0.2)) as db:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        assert wal.stat().st_size == 0
    assert not wal.exists() and not shm.exists()
    assert q.get(jid)["status"] == "queued"
