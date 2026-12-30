import json

import httpx
import pytest

from dashboard import metadata


@pytest.fixture
def feed(tmp_path, monkeypatch):
    source = tmp_path / "snapshot.json"
    cache = tmp_path / "titles.json"
    videos = [f"BV{i:010d}" for i in range(5)]
    source.write_text(
        json.dumps(
            {
                "requests": [{"video": videos[0]}],
                "jobs": [
                    {"video": videos[1], "ads": [], "title": "只有标题"},
                    {"video": videos[2], "ads": [], "title": "完整", "author": "作者"},
                    {"video": videos[3], "ads": [], "unavailable": 1},
                    {"video": videos[4], "ads": []},
                    {"video": videos[0], "ads": []},
                ],
            }
        )
    )
    monkeypatch.setattr(metadata, "source", source)
    monkeypatch.setattr(metadata, "cache", cache)
    monkeypatch.setattr(metadata.time, "sleep", lambda _: None)
    return videos, cache


def ok(video):
    return httpx.Response(
        200,
        json={
            "code": 0,
            "data": {
                "bvid": video,
                "title": "补齐",
                "owner": {"mid": 123, "name": "UP"},
                "pubdate": 100,
            },
        },
        request=httpx.Request("GET", "https://example.org"),
    )


def test_isolated_block_and_persistent_rotation(feed, monkeypatch):
    videos, cache = feed
    calls = []
    now = 1000
    monkeypatch.setattr(metadata.time, "time", lambda: now)

    def get(self, url, params, **kw):
        v = params["bvid"]
        calls.append(v)
        return httpx.Response(412) if len(calls) <= 2 else ok(v)

    monkeypatch.setattr(httpx.Client, "get", get)
    metadata.update()
    assert calls == videos[:2]
    metadata.update()
    assert len(calls) == 2
    now += 1000
    metadata.update()
    assert calls[2:] == [videos[4], videos[0], videos[1]]
    assert set(json.loads(cache.read_text())) == {videos[0], videos[1], videos[4]}
    metadata.update()
    assert len(calls) == 5


@pytest.mark.parametrize("error", [412, 503, "bad_json", "timeout"])
def test_bad_entry_does_not_block_next(feed, monkeypatch, error):
    videos, cache = feed
    calls = []

    def get(self, url, params, **kw):
        v = params["bvid"]
        calls.append(v)
        if v != videos[0]:
            return ok(v)
        if error == "timeout":
            raise httpx.ReadTimeout("deadline")
        return httpx.Response(
            200 if error == "bad_json" else error, text="invalid", request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx.Client, "get", get)
    metadata.update()
    assert calls == [videos[0], videos[1], videos[4]]
    assert videos[1] in json.loads(cache.read_text())


def test_rate_limit_respects_retry_after(feed, monkeypatch):
    now = 1000
    monkeypatch.setattr(metadata.time, "time", lambda: now)
    calls = []

    def get(self, url, params, **kw):
        calls.append(params["bvid"])
        return httpx.Response(429, headers={"Retry-After": "1800"})

    monkeypatch.setattr(httpx.Client, "get", get)
    metadata.update()
    now += 1200
    metadata.update()
    assert len(calls) == 1
