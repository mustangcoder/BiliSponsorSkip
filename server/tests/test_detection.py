import itertools
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier, Event, Lock

import httpx
import pytest

from sponsor.detection import Utterance, detect, utterances


def test_timed_units_and_pauses():
    tokens = list("吃饭，胡子多。买它。出发")
    times = [0.1, 0.2, 0.3, 1.4, 1.55, 1.65, 1.8, 2.0, 2.15, 2.32, 2.55, 2.7]
    lines = utterances(tokens, times, 3000)
    assert [x.text for x in lines] == ["吃饭，", "胡子多。", "买它。", "出发"]
    assert [x.start for x in lines] == [100, 1400, 2000, 2550]
    assert all(a.end <= b.start for a, b in itertools.pairwise(lines))
    assert lines[-1].end <= 3000
    assert utterances(["。"], [0.5], 1000) == []
    with pytest.raises(ValueError):
        utterances(["买"], [], 1500)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    from sponsor import detection

    monkeypatch.setattr(detection, "_inferaft_cooldown", detection.InferaftCooldown())
    monkeypatch.setattr("sponsor.detection.time.sleep", lambda _: None)


lines = [
    Utterance(start=i * 5000, end=(i + 1) * 5000, text=t)
    for i, t in enumerate(["回到骑行", "出门要刮胡子", "某品牌剃须刀", "评论区领券", "继续骑车"])
]


def call(content, finish="stop"):
    def reply(req):
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        assert req.headers["authorization"] == "Bearer secret"
        body = json.loads(req.content)
        assert body["response_format"] == {"type": "json_object"}
        assert body["model"] == "deepseek-flash"
        assert json.loads(body["messages"][1]["content"])[1] == [1, "出门要刮胡子"]
        return httpx.Response(
            200, json={"choices": [{"finish_reason": finish, "message": {"content": content}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        return detect(client, lines, "secret", "deepseek-flash")


def test_only_ids_become_ranges():
    assert call('{"ads":[{"first":1,"last":3}]}') == [
        {"startMs": 5000, "endMs": 20000, "category": "sponsor"}
    ]
    assert call('{"ads":[]}') == []


@pytest.mark.parametrize(
    "raw",
    [
        "  ",
        "{}",
        "not json",
        '{"ads":[{"first":-1,"last":4}]}',
        '{"ads":[{"first":1,"last":50}]}',
        '{"ads":[{"first":3,"last":1}]}',
        '{"ads":[{"first":true,"last":3}]}',
        '{"ads":[{"first":0,"last":4}]}',
        '{"ads":[{"first":0,"last":2},{"first":2,"last":3}]}',
    ],
)
def test_invalid_cannot_skip(raw):
    with pytest.raises(ValueError):
        call(raw)


def test_truncated_is_not_empty():
    with pytest.raises(ValueError):
        call('{"ads":[]}', "length")


def test_rejects_conflicting_results_and_suspicious_end():
    with pytest.raises(ValueError):
        call('{"ads":[{"first":1,"last":3,"endMs":123456}]}')


def completion(content='{"ads":[]}', finish="stop"):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {"content": content}}]})


@pytest.mark.parametrize("content,count", [('{"ads":[]}', 0), ('{"ads":[{"first":1,"last":2}]}', 1)])
def test_inferaft_success_never_calls_official(content, count):
    def reply(req):
        assert str(req.url) == "https://inferaft.com/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer primary"
        data = json.loads(req.content)
        assert data["model"] == "deepseek-v4.1-flash"
        assert data["response_format"] == {"type": "json_object"}
        assert "thinking" not in data
        return completion(content)

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert len(detect(client, lines, "official", "test", inferaft_key="primary")) == count


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("连接异常"),
        httpx.ReadTimeout("读取超时"),
        httpx.Response(307, headers={"Location": "https://example.org"}),
        *[httpx.Response(code) for code in (401, 402, 429, 503)],
        httpx.Response(200, text="bad gateway"),
        httpx.Response(200, json={"error": {"message": "私密信息"}}),
        httpx.Response(200, json={"choices": [None]}),
        completion(""),
        completion("私密信息"),
        completion(finish="length"),
        completion('{"ads":[{"first":0,"last":4}]}'),
    ],
)
def test_inferaft_failure_switches_once(failure, caplog):
    calls = []

    def reply(req):
        calls.append(req)
        if len(calls) == 1:
            assert req.url.host == "inferaft.com"
            if isinstance(failure, Exception):
                raise failure
            return failure
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        assert req.headers["authorization"] == "Bearer official"
        data = json.loads(req.content)
        assert data["model"] == "custom" and data["thinking"] == {"type": "disabled"}
        assert data["messages"] == json.loads(calls[0].content)["messages"]
        return completion('{"ads":[{"first":2,"last":3}]}')

    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True) as client:
        result = detect(client, lines, "official", "custom", inferaft_key="primary")
    assert result == [{"startMs": 10000, "endMs": 20000, "category": "sponsor"}]
    assert len(calls) == 2
    assert "Inferaft" in caplog.text
    assert all(secret not in caplog.text for secret in ("私密信息", "primary", "official", "剃须刀"))


def test_both_unavailable_preserves_official_retries_and_next_window_resets():
    hosts = []

    def reply(req):
        hosts.append(req.url.host)
        return httpx.Response(503) if len(hosts) <= 4 else completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            detect(client, lines, "official", "test", inferaft_key="primary")
        assert hosts == ["inferaft.com"] + ["api.deepseek.com"] * 3
        assert detect(client, lines, "official", "test", inferaft_key="primary") == []
        assert hosts[-1] == "inferaft.com"


def test_inferaft_shares_two_slots_across_playback_and_batch():
    start = Barrier(6)
    lock = Lock()
    full, overflow, release = Event(), Event(), Event()
    active = 0
    calls = []

    def reply(req):
        nonlocal active
        assert req.url.host == "inferaft.com"
        with lock:
            calls.append(req.headers["authorization"])
            active += 1
            if active == 2:
                full.set()
            if active > 2:
                overflow.set()
        try:
            assert release.wait(5)
            return completion()
        finally:
            with lock:
                active -= 1

    def run(i):
        start.wait(timeout=5)
        scope = "完整分 P" if i % 2 else "长视频局部，含回看上下文"
        return detect(client, lines, "official", "test", scope, f"test-key-{i % 2}")

    with httpx.Client(transport=httpx.MockTransport(reply)) as client, ThreadPoolExecutor(6) as pool:
        futures = [pool.submit(run, i) for i in range(6)]
        try:
            assert full.wait(3)
            assert not overflow.wait(0.2)
        finally:
            release.set()
        assert all(f.result(timeout=5) == [] for f in futures)
    assert not overflow.is_set()
    assert sorted(calls) == ["Bearer test-key-0"] * 3 + ["Bearer test-key-1"] * 3


@pytest.fixture
def qiniu_clock(monkeypatch):
    from sponsor import detection

    monkeypatch.setattr(detection, "_qiniu_cooldown", detection.QiniuCooldown())
    monkeypatch.setattr(detection.time, "time", lambda: detection.QINIU_FREE_END - 3600)
    return detection


def test_qiniu_is_optional_between_inferaft_and_official(qiniu_clock):
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if req.url.host == "inferaft.com":
            return httpx.Response(503)
        assert str(req.url) == "https://api.qnaigc.com/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer free"
        payload = json.loads(req.content)
        assert payload["model"] == "qiniu/conatus-free"
        assert payload["response_format"] == {"type": "json_object"}
        assert json.loads(payload["messages"][1]["content"])[0] == [0, lines[0].text]
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        assert detect(c, lines, "official", "custom", inferaft_key="primary", qiniu_key="free") == []
    assert calls == ["inferaft.com", "api.qnaigc.com"]


@pytest.mark.parametrize("code", [401, 403, 502, 307, 200])
def test_qiniu_failure_uses_official_and_keeps_credentials_separate(qiniu_clock, code, caplog):
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            assert req.url.host == "api.qnaigc.com"
            return httpx.Response(code, headers={"Location": "https://example.org"}, text="private-text")
        assert req.headers["authorization"] == "Bearer official"
        assert json.loads(req.content)["model"] == "custom"
        return completion('{"ads":[{"first":1,"last":2}]}')

    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True) as c:
        result = detect(c, lines, "official", "custom", qiniu_key="free")
    assert result[0]["startMs"] == 5000
    assert calls == ["api.qnaigc.com", "api.deepseek.com"]
    assert "private-text" not in caplog.text and "Bearer" not in caplog.text


def test_qiniu_rate_limit_and_campaign_expiry(qiniu_clock, monkeypatch):
    start = qiniu_clock.QINIU_FREE_END - 3600
    now = start
    monkeypatch.setattr(qiniu_clock.time, "time", lambda: now)
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "90"})
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        for now in [start, start + 75, start + 91, qiniu_clock.QINIU_FREE_END]:
            assert detect(c, lines, "official", "test", qiniu_key="free") == []
    assert calls == [
        "api.qnaigc.com", "api.deepseek.com",  # 收到 429，本次回退
        "api.deepseek.com",  # 仍在冷却
        "api.qnaigc.com",  # 冷却结束
        "api.deepseek.com",  # 免费活动结束
    ]


def test_qiniu_never_called_after_successful_inferaft(qiniu_clock):
    def reply(req):
        assert req.url.host == "inferaft.com"
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        assert detect(c, lines, "official", "custom", inferaft_key="primary", qiniu_key="free") == []


@pytest.mark.parametrize(
    ("timestamp", "host"),
    [
        ("2027-01-01T00:00:00+08:00", "api.qnaigc.com"),
        ("2027-01-31T23:59:59+08:00", "api.qnaigc.com"),
        ("2027-02-01T00:00:00+08:00", "api.deepseek.com"),
    ],
)
def test_qiniu_free_period_beijing_time(qiniu_clock, monkeypatch, timestamp, host):
    now = datetime.fromisoformat(timestamp).timestamp()
    monkeypatch.setattr(qiniu_clock.time, "time", lambda: now)
    calls = []

    def reply(req):
        calls.append(req.url.host)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert detect(client, lines, "official", "test", qiniu_key="free") == []
    assert calls == [host]


@pytest.mark.parametrize(
    ("status", "code", "message", "delay"),
    [
        (429, "rate_limit_rpm_exceeded", "", 60),
        (429, "free_campaign_global_limit", "", 900),
        (429, "unknown", "Too many requests", 60),
        (429, "rate_limit_tpd_exceeded", "", 1800),
        (403, "free_campaign_daily_quota_exhausted", "", 1800),
        (402, "", "今日免费额度已用完，请明日再试", 1800),
        (429, "", "Daily free token quota exceeded", 1800),
        (429, "", "You have reached your daily token limit", 1800),
        (200, "free_campaign_global_limit", "", 900),
        (403, "invalid_key", "", 0),
        (402, "quota_exceeded", "Insufficient balance", 0),
        (503, "", "unavailable", 0),
    ],
)
def test_qiniu_fallback_cooldown_and_restart(tmp_path, monkeypatch, qiniu_clock, status, code, message, delay):
    start = datetime.fromisoformat("2026-12-31T23:30:00+08:00").timestamp()
    now = start
    monkeypatch.setattr(qiniu_clock.time, "time", lambda: now)
    path = tmp_path / "jobs.qiniu.cooldown"
    calls = []

    def reply(req):
        calls.append(req.url.host)
        if req.url.host == "inferaft.com":
            return httpx.Response(503)
        if len(calls) == 2:
            return httpx.Response(status, json={"error": {"code": code, "message": message}})
        return completion()

    def run(client):
        cooldown = qiniu_clock.QiniuCooldown(path)
        assert detect(client, lines, "official", "test", "完整分 P", "primary", "free", cooldown) == []

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        run(client)
        assert calls == ["inferaft.com", "api.qnaigc.com", "api.deepseek.com"]
        if delay:
            assert path.read_text() == str(int(start + delay))
            now = start + delay - 1
            run(client)
            assert calls[3:] == ["inferaft.com", "api.deepseek.com"]
        now = start + delay
        run(client)
        assert calls[-2:] == ["inferaft.com", "api.qnaigc.com"]


def test_qiniu_shared_cooldown_only_extends(tmp_path, qiniu_clock):
    path = tmp_path / "jobs.qiniu.cooldown"
    cooldown = qiniu_clock.QiniuCooldown(path)
    now = qiniu_clock.time.time()
    both = Barrier(2)

    def observe(code):
        both.wait(timeout=3)
        cooldown.observe(httpx.Response(429, json={"error": {"code": code}}, headers={"Retry-After": "2"}))

    with ThreadPoolExecutor(2) as workers:
        list(workers.map(observe, ["free_campaign_global_limit", "rate_limit_rpm_exceeded"]))
    assert cooldown.until == now + 900
    cooldown.observe(httpx.Response(429, text="other"))
    assert qiniu_clock.QiniuCooldown(path).until == now + 900


def test_qiniu_retry_after_http_date_and_logs(qiniu_clock, caplog):
    from email.utils import formatdate

    now = qiniu_clock.time.time()
    response = httpx.Response(
        429,
        json={"error": {"code": "free_campaign_global_limit", "message": "private-body"}},
        headers={"Retry-After": formatdate(now + 1200, usegmt=True)},
    )
    cooldown = qiniu_clock.QiniuCooldown()
    cooldown.observe(response)
    assert cooldown.until == now + 1200
    assert "活动全局限制" in caplog.text and "private-body" not in caplog.text


def test_inferaft_shared_limit_restart_and_single_probe(tmp_path, monkeypatch, caplog):
    from sponsor import detection

    now = detection.QINIU_FREE_END - 3600
    monkeypatch.setattr(detection.time, "time", lambda: now)
    path = tmp_path / "jobs.inferaft.cooldown"
    cooldown = detection.InferaftCooldown(path)
    release, probing = Event(), Event()
    hosts = []

    def reply(req):
        hosts.append(req.url.host)
        if len(hosts) == 1:
            return httpx.Response(429, headers={"Retry-After": "127"}, text="保密响应")
        if req.url.host == "inferaft.com" and not probing.is_set():
            probing.set()
            assert release.wait(3)
        return completion()

    def run(live):
        return detect(
            client,
            lines,
            "official",
            "test",
            inferaft_key="primary",
            qiniu_key="free",
            qiniu_cooldown=detection.QiniuCooldown(),
            inferaft_cooldown=cooldown,
            realtime=live,
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client, ThreadPoolExecutor(2) as pool:
        assert run(False) == []
        assert path.read_text() == str(int(now + 127))
        cooldown = detection.InferaftCooldown(path)
        now += 126
        assert run(True) == run(False) == []
        assert hosts == ["inferaft.com"] + ["api.qnaigc.com"] * 3
        now += 1
        probe = pool.submit(run, False)
        try:
            assert probing.wait(2)
            assert run(True) == []
            assert hosts[-2:] == ["inferaft.com", "api.qnaigc.com"]
        finally:
            release.set()
        assert probe.result(timeout=3) == []
        assert run(True) == []
        assert hosts[-1] == "inferaft.com"
    assert "保密响应" not in caplog.text


def test_realtime_timeout_does_not_block_batch_or_override_429(monkeypatch):
    from sponsor import detection

    now = detection.QINIU_FREE_END - 3600
    monkeypatch.setattr(detection.time, "time", lambda: now)
    cooldown = detection.InferaftCooldown()
    calls = []

    def reply(req):
        timeout = req.extensions["timeout"]
        calls.append((req.url.host, timeout["connect"], timeout["read"]))
        if len(calls) == 1:
            raise httpx.ReadTimeout("超时")
        if len(calls) == 4:
            return httpx.Response(429)
        return completion()

    def run(live):
        return detect(
            client,
            lines,
            "official",
            "test",
            inferaft_key="primary",
            qiniu_key="free",
            qiniu_cooldown=detection.QiniuCooldown(),
            inferaft_cooldown=cooldown,
            realtime=live,
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert run(True) == run(True) == run(False) == []
        now += 59
        assert run(False) == run(True) == []
        now += 1
        assert run(True) == []
    assert calls == [
        ("inferaft.com", 2, 5),
        ("api.qnaigc.com", 2, 5),
        ("api.qnaigc.com", 2, 5),
        ("inferaft.com", 5, 20),
        ("api.qnaigc.com", 5, 20),
        ("api.qnaigc.com", 5, 20),
        ("api.qnaigc.com", 2, 5),
        ("inferaft.com", 2, 5),
    ]


def test_inferaft_late_429_cannot_shorten_cooldown(tmp_path, monkeypatch):
    from sponsor import detection

    now = detection.QINIU_FREE_END - 3600
    monkeypatch.setattr(detection.time, "time", lambda: now)
    path = tmp_path / "jobs.inferaft.cooldown"
    cooldown = detection.InferaftCooldown(path)
    both = Barrier(2)
    longer_returned = Event()

    def reply(req):
        if req.url.host == "api.deepseek.com":
            return completion()
        both.wait(timeout=3)
        if req.extensions["timeout"]["read"] == 5:
            assert longer_returned.wait(3)
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(429, headers={"Retry-After": "180"})

    def run(live):
        return detect(
            client,
            lines,
            "official",
            "test",
            inferaft_key="primary",
            inferaft_cooldown=cooldown,
            realtime=live,
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client, ThreadPoolExecutor(2) as pool:
        first = pool.submit(run, True)
        try:
            assert run(False) == []
        finally:
            longer_returned.set()
        assert first.result(timeout=3) == []
    assert int(path.read_text()) == now + 180
