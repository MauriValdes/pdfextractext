"""RED contracts for MS2's per-replica Consul registration lifecycle."""

import asyncio
import ipaddress
import json
import socket
import threading
from urllib.parse import unquote

from fastapi.testclient import TestClient
import httpx
import pytest

from src import main
from src.config.config import Settings
from src.consul.client import ConsulClient


CONSUL_URL = "https://consul.test:8501"
CONSUL_TOKEN = "test-ms2-runtime-token"
CONSUL_CA_FILE = "/tmp/consul-ca.pem"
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


def _configure_consul(monkeypatch, handler, *, advertise_address=None):
    settings = Settings(
        consul_enabled=True,
        consul_url=CONSUL_URL,
        consul_token=CONSUL_TOKEN,
        consul_ca_file=CONSUL_CA_FILE,
        consul_timeout_seconds=1.0,
        ms2_advertise_address=advertise_address,
    )
    monkeypatch.setattr(main, "settings", settings)

    clients = []

    def create_client(config):
        client = ConsulClient(
            config,
            transport=httpx.MockTransport(handler),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(main, "ConsulClient", create_client)
    return clients


async def _wait_for(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=1.0)


@pytest.mark.asyncio
async def test_registers_each_replica_with_stable_unique_id_and_contractual_check(
    monkeypatch,
):
    registrations = []
    deregistrations = []
    registration_seen = asyncio.Event()

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        elif "/v1/agent/service/deregister/" in request.url.path:
            deregistrations.append(unquote(request.url.path.rsplit("/", 1)[-1]))
        return httpx.Response(200, json={})

    monkeypatch.setattr(socket, "gethostname", lambda: "extract-replica-41")
    _configure_consul(
        monkeypatch,
        handler,
        advertise_address="172.23.0.41",
    )
    async with main.lifespan(main.app):
        await _wait_for(registration_seen)
        assert main.app.state.ready
    registration_seen.clear()

    monkeypatch.setattr(socket, "gethostname", lambda: "extract-replica-42")
    _configure_consul(
        monkeypatch,
        handler,
        advertise_address="172.23.0.42",
    )
    async with main.lifespan(main.app):
        await _wait_for(registration_seen)
        assert main.app.state.ready

    assert len(registrations) == 2
    first, second = registrations
    assert first["ID"] and second["ID"] and first["ID"] != second["ID"]
    assert first["Name"] == second["Name"] == "extract-service"
    assert first["Tags"] == second["Tags"] == TRAEFIK_CATALOG_TAGS
    assert first["Address"] == "172.23.0.41"
    assert second["Address"] == "172.23.0.42"
    assert first["Port"] == second["Port"] == 8000

    for registration, address in zip(
        registrations,
        ("172.23.0.41", "172.23.0.42"),
        strict=True,
    ):
        check = registration["Check"]
        assert check["HTTP"] == (
            f"http://{address}:8000/ready?instance_id={registration['ID']}"
        )
        assert check["Interval"] == "10s"
        assert check["Timeout"] == "2s"
        assert check.get("Status", check.get("InitialStatus")) == "critical"
        assert check["DeregisterCriticalServiceAfter"] == "5m"

    assert deregistrations == [first["ID"], second["ID"]]


@pytest.mark.asyncio
async def test_identity_survives_same_container_restart_and_registration_updates_ip(
    monkeypatch,
):
    registrations = []
    registration_seen = asyncio.Event()

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        return httpx.Response(200, json={})

    monkeypatch.setattr(socket, "gethostname", lambda: "stable-container-id")
    _configure_consul(monkeypatch, handler, advertise_address="172.24.0.4")
    async with main.lifespan(main.app):
        await _wait_for(registration_seen)

    registration_seen.clear()
    _configure_consul(monkeypatch, handler, advertise_address="172.24.0.5")
    async with main.lifespan(main.app):
        await _wait_for(registration_seen)

    assert len(registrations) == 2
    assert registrations[0]["ID"] == registrations[1]["ID"]
    assert registrations[0]["Address"] == "172.24.0.4"
    assert registrations[1]["Address"] == "172.24.0.5"
    assert registrations[0]["Check"]["HTTP"].endswith(
        f"?instance_id={registrations[0]['ID']}"
    )


def test_recreated_container_cannot_make_old_healthcheck_pass_on_reused_ip(
    monkeypatch,
):
    registrations = []
    deregistrations = []
    registration_seen = threading.Event()
    container_hostname = "old-container-id"

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        elif "/v1/agent/service/deregister/" in request.url.path:
            deregistrations.append(unquote(request.url.path.rsplit("/", 1)[-1]))
            return httpx.Response(503)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        socket,
        "gethostname",
        lambda: container_hostname,
    )
    _configure_consul(monkeypatch, handler, advertise_address="172.24.0.4")
    with TestClient(main.app) as client:
        assert registration_seen.wait(timeout=1.0)
        old_registration = registrations[-1]
        assert client.get("/ready").status_code == 200

    container_hostname = "recreated-container-id"
    registration_seen.clear()
    _configure_consul(monkeypatch, handler, advertise_address="172.24.0.4")
    with TestClient(main.app) as client:
        assert registration_seen.wait(timeout=1.0)
        new_registration = registrations[-1]
        assert new_registration["Address"] == old_registration["Address"]
        assert new_registration["ID"] != old_registration["ID"]
        assert client.get("/ready").status_code == 200
        assert (
            client.get(
                "/ready",
                params={"instance_id": new_registration["ID"]},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/ready",
                params={"instance_id": old_registration["ID"]},
            ).status_code
            == 503
        )

    assert old_registration["Check"]["HTTP"].endswith(
        f"?instance_id={old_registration['ID']}"
    )
    assert deregistrations == [
        old_registration["ID"],
        new_registration["ID"],
    ]


@pytest.mark.asyncio
async def test_uses_a_resolved_replica_ip_when_advertise_override_is_absent(
    monkeypatch,
):
    registrations = []
    registration_seen = asyncio.Event()
    route_queries = []
    route_socket_calls = []

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        return httpx.Response(200, json={})

    class RouteSocket:
        def __init__(self, family, socktype, protocol):
            route_socket_calls.append((family, socktype, protocol))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return None

        def connect(self, destination):
            self.destination = destination

        def getsockname(self):
            # This is the integration_ms2 address selected for the Consul route.
            return ("172.24.0.5", 49152)

    def resolve_consul(host, port, *, type):
        route_queries.append((host, port, type))
        return [
            (
                socket.AF_INET,
                socket.SOCK_DGRAM,
                socket.IPPROTO_UDP,
                "",
                ("172.24.0.2", port),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve_consul)
    monkeypatch.setattr(
        socket,
        "gethostname",
        lambda: "extract-replica-17",
    )
    monkeypatch.setattr(socket, "gethostbyname", lambda hostname: "172.25.0.4")
    monkeypatch.setattr(socket, "socket", RouteSocket)
    _configure_consul(monkeypatch, handler)

    async with main.lifespan(main.app):
        await _wait_for(registration_seen)

    address = ipaddress.ip_address(registrations[0]["Address"])
    assert isinstance(address, ipaddress.IPv4Address)
    assert str(address) == "172.24.0.5"
    assert route_queries == [("consul.test", 8501, socket.SOCK_DGRAM)]
    assert route_socket_calls == [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)]
    assert registrations[0]["Port"] == 8000


@pytest.mark.asyncio
async def test_ipv6_advertise_override_is_bracketed_in_ready_check_url(monkeypatch):
    registrations = []
    registration_seen = asyncio.Event()

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registrations.append(json.loads(request.content))
            registration_seen.set()
        return httpx.Response(200, json={})

    _configure_consul(
        monkeypatch,
        handler,
        advertise_address="fd00::41",
    )
    async with main.lifespan(main.app):
        await _wait_for(registration_seen)

    assert registrations[0]["Address"] == "fd00::41"
    assert registrations[0]["Check"]["HTTP"] == (
        f"http://[fd00::41]:8000/ready?instance_id={registrations[0]['ID']}"
    )


@pytest.mark.asyncio
async def test_registration_is_background_work_and_failure_does_not_block_readiness(
    monkeypatch,
):
    registration_started = asyncio.Event()
    allow_response = asyncio.Event()

    async def handler(request):
        if request.url.path == "/v1/agent/service/register":
            registration_started.set()
            await allow_response.wait()
            return httpx.Response(503, json={"error": "Consul unavailable"})
        return httpx.Response(200, json={})

    _configure_consul(
        monkeypatch,
        handler,
        advertise_address="172.23.0.51",
    )
    lifespan = main.lifespan(main.app)
    enter_task = asyncio.create_task(lifespan.__aenter__())
    try:
        await asyncio.wait_for(enter_task, timeout=1.0)
        await _wait_for(registration_started)
        assert main.app.state.ready
        assert not allow_response.is_set()
    finally:
        allow_response.set()
        if enter_task.done() and not enter_task.cancelled():
            await lifespan.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_shutdown_waits_for_own_registration_before_best_effort_deregister(
    monkeypatch,
):
    registration_started = asyncio.Event()
    registration_cancelled = asyncio.Event()
    operations = []
    registration_id = None

    async def handler(request):
        nonlocal registration_id
        if request.url.path == "/v1/agent/service/register":
            body = json.loads(request.content)
            registration_id = body["ID"]
            operations.append(("register-start", registration_id))
            registration_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                operations.append(("register-cancelled", registration_id))
                registration_cancelled.set()
                raise
        if "/v1/agent/service/deregister/" in request.url.path:
            deregistered_id = unquote(request.url.path.rsplit("/", 1)[-1])
            operations.append(("deregister", deregistered_id))
            assert registration_cancelled.is_set()
            return httpx.Response(500)
        return httpx.Response(200, json={})

    _configure_consul(
        monkeypatch,
        handler,
        advertise_address="172.23.0.61",
    )
    async with main.lifespan(main.app):
        await _wait_for(registration_started)

    assert registration_id
    assert operations[-1] == ("deregister", registration_id)
    assert ("register-cancelled", registration_id) in operations


def test_standalone_mode_preserves_readiness_and_admission_contract(monkeypatch):
    settings = Settings(consul_enabled=False, max_admitted_extractions=1)
    monkeypatch.setattr(main, "settings", settings)

    def unexpected_consul_client(*args, **kwargs):
        pytest.fail("Standalone MS2 must not construct a Consul client")

    monkeypatch.setattr(main, "ConsulClient", unexpected_consul_client)
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200

        permit = main.admission_controller.try_acquire()
        assert permit is not None
        try:
            assert client.get("/health").status_code == 200
            assert client.get("/ready").status_code == 200
        finally:
            permit.release()
