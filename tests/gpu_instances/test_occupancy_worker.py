import asyncio

import httpx
import pytest

from gpustack.gpu_instances import occupancy_worker as worker

_IP = "10.12.4.11"
_PORT = 10151
_SETTING = "GPUSTACK_OCCUPANCY_EXPORTERS"


def _gpu(slot, value, chip=0, worker_id=2):
    return (
        'gpustack:worker_node_gpu_utilization_rate{'
        f'gpu_chip_index="{chip}",gpu_index="{slot}",gpu_name="NVIDIA GeForce RTX 3090",'
        f'instance="{_IP}",worker_id="{worker_id}",worker_name="test"}} {value}\n'
    )


@pytest.fixture
def exporter(monkeypatch):
    monkeypatch.setenv(_SETTING, f"10.12.4.10:10151, {_IP}:{_PORT}")
    client = httpx.AsyncClient

    def install(handler):
        def make_client(**kwargs):
            assert kwargs["trust_env"] is False
            return client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", make_client)

    return install


@pytest.mark.parametrize(
    "ip,port",
    [
        ("worker.example", _PORT),
        ("127.0.0.1", _PORT),
        ("169.254.169.254", _PORT),
        ("100.100.100.200", _PORT),
        ("192.0.0.192", _PORT),
        ("0.1.2.3", _PORT),
        ("224.0.0.1", _PORT),
        ("255.255.255.255", _PORT),
        ("::ffff:10.12.4.11", _PORT),
        ("user:password@10.12.4.11", _PORT),
        ("10.12.4.11/path", _PORT),
        (_IP, 0),
        (_IP, 65536),
        (_IP, "10151"),
        (_IP, None),
        (None, _PORT),
    ],
)
def test_reject_unsafe_endpoints_even_when_listed(monkeypatch, ip, port):
    monkeypatch.setenv(_SETTING, f"{ip}:{port}")
    assert not worker.trusted_exporter(ip, port)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting", [None, "", "*", "10.12.4.11:1015", "10.12.4.110:10151"]
)
async def test_require_exact_pin(monkeypatch, exporter, setting):
    exporter(lambda _: pytest.fail("untrusted target was contacted"))
    if setting is None:
        monkeypatch.delenv(_SETTING)
    else:
        monkeypatch.setenv(_SETTING, setting)
    assert not worker.trusted_exporter(_IP, _PORT)
    assert await worker.read_worker(2, _IP, _PORT) == {}


@pytest.mark.asyncio
async def test_live_scrape_keeps_only_unambiguous_single_chip_readings(exporter):
    requests = []
    text = (
        "# TYPE gpustack:worker_node_gpu_utilization_rate gauge\n"
        'gpustack:worker_node_gram_utilization_rate{gpu_index="1"} 45\n'
        + _gpu(0, 0.0)
        + _gpu(1, 18.5)
        + _gpu(1, 42, worker_id=3)
        + _gpu(2, 100)
        + _gpu(3, "NaN")
        + _gpu(4, "+Inf")
        + _gpu(5, -1)
        + _gpu(6, 101)
        + _gpu(7, 22)
        + _gpu(7, 22)
        + _gpu(7, 22)
        + _gpu(8, 50)
        + _gpu(8, 27, chip=1)
        + _gpu(9, 75, chip=2)
        + _gpu(-1, 17)
        + _gpu(10, 38, worker_id=1)
    )

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=text)

    exporter(handler)
    assert await worker.read_worker(2, _IP, _PORT) == {0: 0, 1: 18.5, 2: 100}
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url) == f"http://{_IP}:{_PORT}/metrics"
    assert request.headers["accept-encoding"] == "identity"
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "http://127.0.0.1/"}),
        httpx.Response(500, text=_gpu(0, 70)),
        httpx.Response(200, text=_gpu(0, 1) + _gpu(1, "broken")),
        httpx.Response(200, content=b"\xff"),
        httpx.Response(200, text=_gpu(0, 1) + "#" * 300),
    ],
)
async def test_fail_closed(monkeypatch, exporter, response):
    monkeypatch.setattr(worker, "_MAX_BYTES", 400)
    requests = []

    def handler(request):
        requests.append(request)
        return response

    exporter(handler)
    assert await worker.read_worker(2, _IP, _PORT) == {}
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_scrape_timeout_and_cancellation(monkeypatch, exporter):
    async def hang(_):
        await asyncio.sleep(5)
        pytest.fail("no timeout")

    monkeypatch.setattr(worker, "_TIMEOUT", 0.05)
    exporter(hang)
    assert await worker.read_worker(2, _IP, _PORT) == {}

    async def cancel(_):
        raise asyncio.CancelledError()

    exporter(cancel)
    with pytest.raises(asyncio.CancelledError):
        await worker.read_worker(2, _IP, _PORT)
