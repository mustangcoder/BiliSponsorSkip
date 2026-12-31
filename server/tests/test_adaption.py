import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from sponsor import detection as det
from sponsor.api import create_app

HOST = "api.prod.adaptionlabs.ai"
LINES = [det.Utterance(start=i * 1000, end=(i + 1) * 1000, text="模拟内容") for i in range(6)]


def completion(content='{"ads":[]}', tokens=600):
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"total_tokens": tokens},
        },
    )


@pytest.fixture
def clock(monkeypatch):
    now = [det.QINIU_FREE_END - 9000]
    monkeypatch.setattr(det.time, "time", lambda: now[0])
    return now


def analyze(client, limit, live=False):
    return det.detect(
        client,
        LINES,
        "official",
        "test",
        inferaft_key="secondary",
        qiniu_key="third",
        qiniu_cooldown=det.QiniuCooldown(),
        inferaft_cooldown=det.InferaftCooldown(),
        realtime=live,
        adaption=limit,
    )


@pytest.mark.parametrize("live", [True, False])
def test_first_choice_no_storage_and_no_duplicate_even_when_empty(live):
    calls = []

    def reply(req):
        calls.append(req.url.host)
        assert str(req.url) == f"https://{HOST}/api/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer primary"
        body = json.loads(req.content)
        assert body["model"] == "qwen4-35b-a3b" and body["store"] is False
        assert body["reasoning_effort"] == "none" and "thinking" not in body
        assert body["response_format"] == {"type": "json_object"}
        assert req.extensions["timeout"]["read"] == (5 if live else 20)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert analyze(client, det.Adaption("primary"), live) == []
    assert calls == [HOST]


def test_order_and_isolation(clock, caplog):
    calls = []
    keys = ["primary", "secondary", "third", "official"]

    def reply(req):
        body = json.loads(req.content)
        assert req.headers["authorization"] == "Bearer " + keys[len(calls)]
        if calls:
            assert "reasoning_effort" not in body and "store" not in body
        calls.append(req.url.host)
        if len(calls) < 4:
            return httpx.Response(503, text="私密错误")
        return completion('{"ads":[{"first":1,"last":2}]}')

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert analyze(client, det.Adaption("primary"))[0]["endMs"] == 3000
    assert calls == [HOST, "inferaft.com", "api.qnaigc.com", "api.deepseek.com"]
    assert all(word not in caplog.text for word in ["私密错误", "模拟内容", *keys])


@pytest.mark.parametrize("status,delay", [(429, 121), (402, 3600), (401, 3600), (403, 3600), (503, 30)])
def test_cooldown_restart_and_expiry(status, delay, tmp_path, clock):
    path = tmp_path / "jobs.adaption.limit"
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": "121" if status == 429 else "2"})
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        analyze(client, det.Adaption("primary", path))
        clock[0] += delay - 1
        limit = det.Adaption("primary", path)
        analyze(client, limit, True)
        clock[0] += 1
        analyze(client, limit, True)
    assert calls == [HOST, "inferaft.com", "inferaft.com", HOST]
    assert all(word not in path.read_text() for word in ("primary", "模拟内容", "messages"))


def test_rpm_realtime_reserve_and_restart(clock, tmp_path):
    calls = []
    path = tmp_path / "jobs.adaption.limit"

    def reply(req):
        calls.append(req.url.host)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        limit = det.Adaption("primary", path)
        for _ in range(21):
            analyze(client, limit)
        assert calls == [HOST] * 20 + ["inferaft.com"]
        limit = det.Adaption("primary", path)
        for _ in range(6):
            analyze(client, limit, True)
        assert calls[21:] == [HOST] * 5 + ["inferaft.com"]
        clock[0] += 60
        analyze(client, limit)
        assert calls[-1] == HOST


def test_tpm_and_usage_correction(clock):
    calls = []

    def reply(req):
        calls.append(req.url.host)
        return completion(tokens=199999 if len(calls) == 1 else 50001)

    limit = det.Adaption("primary")
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        for live in (False, False, True, True):
            analyze(client, limit, live)
    assert calls == [HOST, "inferaft.com", HOST, "inferaft.com"]


@pytest.mark.parametrize("failure", ["timeout", "invalid", "redirect"])
def test_fast_fallback_on_error(failure):
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("timeout")
            if failure == "invalid":
                return completion('{"ads":[{"first":1,"last":999}]}')
            return httpx.Response(307, headers={"Location": "https://example.org"})
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True) as c:
        limit = det.Adaption("primary")
        analyze(c, limit, True)
        assert calls == [HOST, "inferaft.com"]
        if failure == "timeout":
            analyze(c, limit, True)
            analyze(c, limit)
            assert calls[2:] == ["inferaft.com", HOST]


def test_only_one_recovery_probe_and_no_wait(clock):
    gate, probe = Event(), Event()
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(429)
        if req.url.host == HOST:
            probe.set()
            assert gate.wait(4)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as c, ThreadPoolExecutor(2) as pool:
        limit = det.Adaption("primary")
        analyze(c, limit)
        clock[0] += 60
        first = pool.submit(analyze, c, limit)
        try:
            assert probe.wait(2)
            analyze(c, limit, True)
            assert calls[-1] == "inferaft.com"
        finally:
            gate.set()
        assert first.result(timeout=3) == []


def test_setting_is_optional_and_separate(tmp_path, monkeypatch):
    for name, value in {
        "CLIENT_TOKEN": "a" * 32,
        "WORKER_TOKEN": "b" * 32,
        "DEEPSEEK_API_KEY": "other",
        "ADAPTION_API_KEY": "other",
        "DB_PATH": str(tmp_path / "jobs"),
        "WATCH_ENABLED": "0",
        "ASR_ONLY": "0",
    }.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="Adaption"):
        create_app(schedule=False)
    monkeypatch.setenv("ADAPTION_API_KEY", "primary")
    for mode in ["1", "0"]:
        monkeypatch.setenv("ASR_ONLY", mode)
        app = create_app(schedule=False)
        assert (app.state.adaption is None) == (mode == "1")
        app.state.http.close()


def test_inflight_tokens_are_reserved_across_workers(clock):
    started, release = Event(), Event()
    calls = []
    large = [det.Utterance(start=i, end=i + 1, text="甲" * 490) for i in range(98)]

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            started.set()
            assert release.wait(4)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as c, ThreadPoolExecutor(2) as pool:
        limit = det.Adaption("primary")

        def submit():
            return det.detect(c, large, "official", "test", inferaft_key="secondary", adaption=limit)

        first = pool.submit(submit)
        try:
            assert started.wait(2)
            assert submit() == []
            assert calls == [HOST, "inferaft.com"]
        finally:
            release.set()
        assert first.result(timeout=3) == []
        assert submit() == []
        assert calls[-1] == HOST
