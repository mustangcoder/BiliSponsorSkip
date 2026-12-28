import itertools

import httpx
import numpy as np
import pytest

from sponsor.media import SourceError, audio, cuts, resolve


def test_contiguous_and_bounded():
    for seconds in (1, 26, 27, 99, 420):
        samples = np.zeros(seconds * 16000, dtype="<i2")
        spans = list(cuts(samples))
        assert spans[0][0] == 0 and spans[-1][1] == len(samples)
        assert all(a[1] == b[0] for a, b in itertools.pairwise(spans))
        assert all(0 < b - a <= 26 * 16000 for a, b in spans)


@pytest.mark.parametrize("video", ["BV1pXUrzZETB", "av114006568209439"])
def test_pages_and_cdn_fallback(video, tmp_path):
    seen = []

    def reply(req):
        seen.append(req.url.host)
        if req.url.path.endswith("pagelist"):
            assert ("aid" if video.startswith("av") else "bvid") in req.url.params
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [{"cid": 10, "page": 1, "duration": 30}, {"cid": 22, "page": 2, "duration": 50}],
                },
            )
        if req.url.path.endswith("playurl"):
            assert req.url.params["cid"] == "22"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {
                            "audio": [
                                {
                                    "bandwidth": 10,
                                    "baseUrl": "https://cdn.bilivideo.com/a",
                                    "backupUrl": ["https://127.0.0.1/b", "https://next.bilivideo.com/c"],
                                }
                            ]
                        }
                    },
                },
            )
        assert req.headers["range"] == "bytes=0-"
        if req.url.host == "cdn.bilivideo.com":
            return httpx.Response(403)
        assert req.url.host == "next.bilivideo.com"
        return httpx.Response(206, content=b"0000ftyp0000", headers={"Content-Range": "bytes 0-11/12"})

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        with pytest.raises(SourceError, match="page"):
            resolve(c, video, None, None)
        with pytest.raises(SourceError):
            resolve(c, video, "88", None)
        assert resolve(c, video, None, 2) == ("22", 50)
        assert resolve(c, video, "22", None) == ("22", 50)
        audio(c, video, "22", tmp_path / "in.m4a")
        assert (tmp_path / "in.m4a").read_bytes() == b"0000ftyp0000"
    assert "127.0.0.1" not in seen


def test_media_redirect_is_validated_on_every_hop(tmp_path):
    calls = []

    def reply(req):
        host = req.url.host
        calls.append(host)
        if host == "api.bilibili.com":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {
                            "audio": [
                                {
                                    "bandwidth": 10,
                                    "baseUrl": "https://first.bilivideo.com/a",
                                    "backupUrl": ["https://backup.mcdn.bilivideo.cn:8082/b"],
                                }
                            ]
                        }
                    },
                },
            )
        if host == "first.bilivideo.com":
            return httpx.Response(302, headers={"Location": "https://localhost/secret"})
        if host == "backup.mcdn.bilivideo.cn":
            return httpx.Response(302, headers={"Location": "https://last.bilivideo.com/a"})
        assert host == "last.bilivideo.com"
        return httpx.Response(200, content=b"0000ftyp0000")

    with httpx.Client(transport=httpx.MockTransport(reply)) as c:
        audio(c, "BV1pXUrzZETB", "44675957702", tmp_path / "a")
    assert calls == [
        "api.bilibili.com",
        "first.bilivideo.com",
        "backup.mcdn.bilivideo.cn",
        "last.bilivideo.com",
    ]
