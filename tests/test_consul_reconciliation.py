"""RED contracts for retrying and reconciling each MS2 Consul registration."""

import asyncio
import copy
import json
import random
import socket

from fastapi.testclient import TestClient
import httpx
import pytest

from src import main
from src.config.config import Settings
from src.consul.client import ConsulClient


CONSUL_URL = "https://consul.test:8501"
WAIT_SECONDS = 0.5
TRAEFIK_CATALOG_TAGS = [
    "traefik.enable=true",
    "traefik.http.routers.extract-service.rule=Host(`traefik-internal`) && Method(`POST`) && Path(`/extract`)",
    "traefik.http.routers.extract-service.entrypoints=internal",
    "traefik.http.routers.extract-service.priority=1000",
    "traefik.http.routers.extract-service.service=extract-service",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.path=/ready",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.interval=10s",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.timeout=2s",
]


class ControlledSleep:
    """Gate async waits so retry and reconciliation tests do not sleep in real time."""

    def __init__(self):
        self.delays = asyncio.Queue()
        self.releases = asyncio.Queue()
        self.cancelled = asyncio.Event()

    async def __call__(self, delay):
        await self.delays.put(delay)
        try:
            await self.releases.get()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def next_delay(self):
        return await asyncio.wait_for(self.delays.get(), timeout=WAIT_SECONDS)

    def release(self):
        self.releases.put_nowait(None)


def _configure_consul(monkeypatch, handler, *, transport_factory=None):
    settings = Settings(
        consul_enabled=True,
        consul_url=CONSUL_URL,
        consul_token="test-ms2-runtime-token",
        consul_ca_file="/tmp/consul-ca.pem",
        consul_timeout_seconds=1.0,
        ms2_advertise_address="172.23.0.81",
    )
    monkeypatch.setattr(main, "settings", settings)
    clients = []

    def create_client(config):
        transport = (
            transport_factory(handler)
            if transport_factory is not None
            else httpx.MockTransport(handler)
        )
        client = ConsulClient(config, transport=transport)
        clients.append(client)
        return client

    monkeypatch.setattr(main, "ConsulClient", create_client)
    return clients


@pytest.mark.asyncio
async def test_retries_outage_with_bounded_exponential_jitter_and_resets_after_success(
    monkeypatch,
):
    sleeper = ControlledSleep()
    monkeypatch.setattr(main.asyncio, "sleep", sleeper)
    jitter_ranges = []

    def deterministic_jitter(lower, upper):
        jitter_ranges.append((lower, upper))
        return (lower + upper) / 2

    monkeypatch.setattr(random, "uniform", deterministic_jitter)
    operations = asyncio.Queue()
    registration_succeeded = asyncio.Event()
    failures_left = 7
    fail_once_after_registration = False
    registry = {}
    registration_ids = []

    async def handler(request):
        nonlocal failures_left, fail_once_after_registration
        if request.url.path.startswith("/v1/agent/service/deregister/"):
            await operations.put((request.method, request.url.path, 200))
            return httpx.Response(200)
        if request.url.path not in {
            "/v1/agent/services",
            "/v1/agent/service/register",
        }:
            return httpx.Response(404)

        if failures_left:
            failures_left -= 1
            await operations.put((request.method, request.url.path, 503))
            return httpx.Response(503)
        if fail_once_after_registration:
            fail_once_after_registration = False
            await operations.put((request.method, request.url.path, 503))
            return httpx.Response(503)

        if request.method == "GET":
            await operations.put((request.method, request.url.path, 200))
            return httpx.Response(200, json=registry)

        body = json.loads(request.content)
        registration_ids.append(body["ID"])
        registry[body["ID"]] = {
            "ID": body["ID"],
            "Service": body["Name"],
            "Address": body["Address"],
            "Port": body["Port"],
        }
        fail_once_after_registration = True
        registration_succeeded.set()
        await operations.put((request.method, request.url.path, 200))
        return httpx.Response(200)

    _configure_consul(monkeypatch, handler)
    delays = []
    async with main.lifespan(main.app):
        for attempt in range(7):
            method, path, status = await asyncio.wait_for(
                operations.get(), timeout=WAIT_SECONDS
            )
            assert status == 503
            delay = await sleeper.next_delay()
            delays.append(delay)
            assert 1 <= delay <= 30
            if 0 < attempt < 5:
                assert delay >= min(30, delays[-2] * 1.5)
            if attempt == 0:
                assert main.app.state.ready
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://ms2.test",
                ) as app_client:
                    assert (await app_client.get("/health")).status_code == 200
                    assert (await app_client.get("/ready")).status_code == 200
            sleeper.release()

        await asyncio.wait_for(
            registration_succeeded.wait(),
            timeout=WAIT_SECONDS,
        )
        assert registration_ids
        assert len(set(registration_ids)) == 1
        while True:
            method, path, status = await asyncio.wait_for(
                operations.get(), timeout=WAIT_SECONDS
            )
            if method == "PUT" and path == "/v1/agent/service/register":
                assert status == 200
                break
        periodic_delay = await sleeper.next_delay()
        assert periodic_delay > 0
        sleeper.release()

        method, path, status = await asyncio.wait_for(
            operations.get(), timeout=WAIT_SECONDS
        )
        assert status == 503
        reset_delay = await sleeper.next_delay()
        assert reset_delay == pytest.approx(delays[0])
        assert len(jitter_ranges) >= 8
        assert all(lower < upper for lower, upper in jitter_ranges[:7])


@pytest.mark.asyncio
async def test_periodic_reconciliation_repairs_missing_or_divergent_record_without_rewriting_correct_one(
    monkeypatch,
):
    sleeper = ControlledSleep()
    monkeypatch.setattr(main.asyncio, "sleep", sleeper)
    registry = {}
    snapshots = asyncio.Queue()
    writes = asyncio.Queue()
    registrations = []

    async def handler(request):
        if request.url.path == "/v1/agent/services":
            await snapshots.put(copy.deepcopy(registry))
            return httpx.Response(200, json=registry)
        if request.url.path == "/v1/agent/service/register":
            body = json.loads(request.content)
            registrations.append(body)
            registry[body["ID"]] = {
                "ID": body["ID"],
                "Service": body["Name"],
                "Address": body["Address"],
                "Port": body["Port"],
                "Tags": body.get("Tags", []),
            }
            await writes.put(body)
            return httpx.Response(200)
        if "/v1/agent/service/deregister/" in request.url.path:
            return httpx.Response(200)
        return httpx.Response(404)

    _configure_consul(monkeypatch, handler)

    async def next_snapshot_containing(service_id):
        while True:
            snapshot = await asyncio.wait_for(
                snapshots.get(),
                timeout=WAIT_SECONDS,
            )
            if service_id in snapshot:
                return snapshot

    async with main.lifespan(main.app):
        initial = await asyncio.wait_for(writes.get(), timeout=WAIT_SECONDS)
        service_id = initial["ID"]

        registry[service_id]["Tags"] = TRAEFIK_CATALOG_TAGS.copy()
        await sleeper.next_delay()
        sleeper.release()
        await next_snapshot_containing(service_id)
        await sleeper.next_delay()
        assert len(registrations) == 1

        registry[service_id]["Address"] = "172.23.0.99"
        sleeper.release()
        await asyncio.wait_for(snapshots.get(), timeout=WAIT_SECONDS)
        divergent_repair = await asyncio.wait_for(
            writes.get(),
            timeout=WAIT_SECONDS,
        )
        assert divergent_repair["ID"] == service_id
        assert divergent_repair["Address"] == "172.23.0.81"

        await sleeper.next_delay()
        registry[service_id]["Tags"] = [
            tag
            for tag in TRAEFIK_CATALOG_TAGS
            if not tag.endswith(".priority=1000")
            and not tag.endswith(".interval=10s")
        ] + [
            "traefik.http.routers.extract-service.priority=10",
            "traefik.http.services.extract-service.loadbalancer.healthcheck.interval=60s",
        ]
        sleeper.release()
        await asyncio.wait_for(snapshots.get(), timeout=WAIT_SECONDS)
        tag_repair = await asyncio.wait_for(writes.get(), timeout=WAIT_SECONDS)
        assert tag_repair["ID"] == service_id
        assert tag_repair["Tags"] == TRAEFIK_CATALOG_TAGS

        await sleeper.next_delay()
        registry.pop(service_id)
        sleeper.release()
        await asyncio.wait_for(snapshots.get(), timeout=WAIT_SECONDS)
        missing_repair = await asyncio.wait_for(
            writes.get(),
            timeout=WAIT_SECONDS,
        )
        assert missing_repair["ID"] == service_id
        assert len({registration["ID"] for registration in registrations}) == 1


@pytest.mark.asyncio
async def test_shutdown_cancels_reconciliation_then_deregisters_before_client_close(
    monkeypatch,
):
    sleeper = ControlledSleep()
    monkeypatch.setattr(main.asyncio, "sleep", sleeper)
    events = []
    registration_seen = asyncio.Event()
    service_id = None

    class TrackingTransport(httpx.MockTransport):
        async def aclose(self):
            events.append("client-close")
            await super().aclose()

    async def handler(request):
        nonlocal service_id
        if request.url.path == "/v1/agent/service/register":
            service_id = json.loads(request.content)["ID"]
            events.append("register")
            registration_seen.set()
            return httpx.Response(200)
        if request.url.path == "/v1/agent/services":
            return httpx.Response(200, json={})
        if request.url.path.startswith("/v1/agent/service/deregister/"):
            assert sleeper.cancelled.is_set()
            events.append("deregister")
            return httpx.Response(200)
        return httpx.Response(404)

    _configure_consul(
        monkeypatch,
        handler,
        transport_factory=TrackingTransport,
    )
    async with main.lifespan(main.app):
        await asyncio.wait_for(
            registration_seen.wait(),
            timeout=WAIT_SECONDS,
        )
        await sleeper.next_delay()

    assert service_id
    assert sleeper.cancelled.is_set()
    assert events.index("deregister") < events.index("client-close")


@pytest.mark.asyncio
async def test_temporary_consul_route_resolution_failure_retries_without_blocking_readiness(
    monkeypatch,
):
    sleeper = ControlledSleep()
    monkeypatch.setattr(main.asyncio, "sleep", sleeper)
    resolution_attempts = 0
    registrations = []
    registration_seen = asyncio.Event()

    def resolve_route():
        nonlocal resolution_attempts
        resolution_attempts += 1
        if resolution_attempts == 1:
            raise socket.gaierror("temporary Consul DNS failure")
        return "172.24.0.5"

    monkeypatch.setattr(main, "_advertise_address", resolve_route)

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        return httpx.Response(200, json={})

    _configure_consul(monkeypatch, handler)
    async with main.lifespan(main.app):
        assert main.app.state.ready
        delay = await sleeper.next_delay()
        assert 1 <= delay <= 30
        assert main.app.state.ready
        sleeper.release()
        await asyncio.wait_for(registration_seen.wait(), timeout=WAIT_SECONDS)

    assert resolution_attempts >= 2
    assert len(registrations) == 1
    assert registrations[0]["Address"] == "172.24.0.5"
    assert registrations[0]["ID"].startswith("extract-service-")


def test_standalone_readiness_and_admission_remain_independent_of_consul(monkeypatch):
    monkeypatch.setattr(
        main,
        "settings",
        Settings(consul_enabled=False, max_admitted_extractions=1),
    )

    def unexpected_consul_client(*args, **kwargs):
        pytest.fail("Standalone mode must not construct a Consul client")

    monkeypatch.setattr(main, "ConsulClient", unexpected_consul_client)
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        permit = main.admission_controller.try_acquire()
        assert permit is not None
        try:
            assert client.get("/ready").status_code == 200
        finally:
            permit.release()
