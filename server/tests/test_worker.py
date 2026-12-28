import httpx
import pytest

from sponsor.worker import work_once


def test_bad_audio_is_never_sent_to_asr():
    def reply(req):
        return httpx.Response(200, content=b"short", headers={"X-Lease": "a" * 32, "X-Duration-Ms": "10000"})

    with (
        httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(reply)) as c,
        pytest.raises(ValueError, match="PCM"),
    ):
        work_once(c, lambda pcm, ms: pytest.fail("非法分片不能进入模型"))


def test_fast_node_overlaps_network_with_inference():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from sponsor.worker import work_batch

    prefetched = threading.Event()
    requests = []
    completed = []

    def reply(req):
        if req.url.path == "/internal/claim":
            requests.append(req)
            if len(requests) > 1:
                prefetched.set()
            if len(requests) > 2:
                return httpx.Response(204)
            return httpx.Response(
                200,
                content=b"x" * 32000,
                headers={"X-Lease": str(len(requests)) * 32, "X-Duration-Ms": "1000"},
            )
        completed.append(req.url.path)
        return httpx.Response(204)

    def recognize(data, duration):
        assert prefetched.wait(2)
        assert len(requests) <= len(completed) + 2
        return []

    with (
        httpx.Client(base_url="https://unit.example", transport=httpx.MockTransport(reply)) as c,
        ThreadPoolExecutor(1) as pool,
    ):
        work_batch(c, recognize, pool)
    assert completed == ["/internal/complete/" + s * 32 for s in ("1", "2")]
