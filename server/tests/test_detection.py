import itertools
import json
from concurrent.futures import ThreadPoolExecutor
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
