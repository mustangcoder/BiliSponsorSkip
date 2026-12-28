import itertools
import json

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
