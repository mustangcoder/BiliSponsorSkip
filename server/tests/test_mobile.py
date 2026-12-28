import hashlib

import httpx
from fastapi.testclient import TestClient

from sponsor.mobile import create_mobile

invite = "a" * 64
token = "b" * 64
auth = {"Authorization": "Bearer " + token}
pair = {**auth, "X-Enrollment": invite}
body = {"videoId": "BV1JhME6VECa", "cid": "39791692966"}


def test_bind_only_once_and_hide_private_routes(tmp_path):
    path = tmp_path / "device"

    def reply(req):
        assert req.url.path == "/v1/jobs"
        assert "x-enrollment" not in req.headers
        assert req.headers["authorization"] == "Bearer backend"
        return httpx.Response(200, json={"status": "queued"})

    for first in [True, False]:
        with (
            httpx.Client(
                transport=httpx.MockTransport(reply),
                base_url="https://localhost",
                headers={"Authorization": "Bearer backend"},
            ) as upstream,
            TestClient(create_mobile(upstream, path, hashlib.sha256(invite.encode()).hexdigest())) as phone,
        ):
            assert phone.post("/internal/claim", headers=pair).status_code == 404
            assert phone.get("/v1/jobs/test/transcript", headers=pair).status_code == 404
            assert phone.post("/v1/jobs", json=body).status_code == 401
            if first:
                assert phone.post("/v1/jobs", headers=auth, json=body).status_code == 401
                assert phone.post("/v1/pair", headers=pair).status_code == 204
                assert phone.post("/v1/jobs", headers=pair, json=body).status_code == 200
            assert phone.post("/v1/jobs", headers=auth, json=body).status_code == 200
            assert (
                phone.post(
                    "/v1/jobs", headers={**pair, "Authorization": "Bearer " + "f" * 64}, json=body
                ).status_code
                == 403
            )
            assert token not in path.read_text()


def test_community_stops_on_demand_ai(tmp_path, monkeypatch):
    from sponsor.api import create_app

    for key, value in {
        "CLIENT_TOKEN": "a" * 32,
        "WORKER_TOKEN": "c" * 32,
        "DEEPSEEK_API_KEY": "key",
        "DB_PATH": str(tmp_path / "queue"),
        "COMMUNITY_FIRST": "1",
    }.items():
        monkeypatch.setenv(key, value)

    def reply(req):
        if req.url.host == "api.bilibili.com":
            return httpx.Response(
                200, json={"code": 0, "data": [{"cid": 39791692966, "page": 1, "duration": 866}]}
            )
        return httpx.Response(
            200,
            json=[
                {
                    "videoID": body["videoId"],
                    "segments": [
                        {
                            "category": "sponsor",
                            "actionType": "skip",
                            "segment": [259.596, 331.8],
                            "cid": body["cid"],
                        }
                    ],
                }
            ],
        )

    app = create_app(schedule=False)
    app.state.http.close()
    app.state.http = httpx.Client(transport=httpx.MockTransport(reply))
    with TestClient(app) as c:
        r = c.post("/v1/jobs", headers={"Authorization": "Bearer " + "a" * 32}, json=body).json()
        assert r["source"] == "community" and r["status"] == "ready" and r["segments"][0]["startMs"] == 259596
        assert app.state.queue.next_job() is None
