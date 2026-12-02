"""Lifecycle integration tests for the optional Consul client in MS2."""

from fastapi.testclient import TestClient
import httpx
import pytest

from src.config.config import Settings
from src import main


class ConsulClientSpy:
    instances = []

    def __init__(self, settings):
        self.settings = settings
        self.request_calls = []
        self.close_calls = 0
        self.instances.append(self)

    async def request(self, method, path, *, json=None):
        self.request_calls.append((method, path, json))
        return httpx.Response(200)

    async def aclose(self):
        self.close_calls += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.aclose()


@pytest.fixture
def consul_client_factory(monkeypatch):
    ConsulClientSpy.instances = []

    def create(settings):
        return ConsulClientSpy(settings)

    # RED before the lifecycle integration imports/uses this factory.
    monkeypatch.setattr(main, "ConsulClient", create, raising=False)
    return ConsulClientSpy.instances


def configure_consul(monkeypatch, *, enabled):
    values = {
        "consul_enabled": enabled,
        "consul_url": "https://consul.test:8501" if enabled else None,
        "consul_token": "test-acl-token" if enabled else None,
        "consul_ca_file": "/tmp/consul-ca.pem" if enabled else None,
    }
    monkeypatch.setattr(main, "settings", Settings(**values))
    if enabled:
        # These lifecycle tests use a simulated Consul endpoint and do not
        # exercise route selection; keep their advertised address deterministic.
        monkeypatch.setattr(main, "_advertise_address", lambda: "172.23.0.99")


def test_disabled_consul_does_not_construct_a_client(monkeypatch, consul_client_factory):
    configure_consul(monkeypatch, enabled=False)

    with TestClient(main.app):
        assert consul_client_factory == []


def test_enabled_consul_creates_one_client_available_for_app_operations(
    monkeypatch, consul_client_factory
):
    configure_consul(monkeypatch, enabled=True)

    with TestClient(main.app):
        assert len(consul_client_factory) == 1
        client = consul_client_factory[0]
        assert getattr(main.app.state, "consul_client", None) is client
        assert main.app.state.consul_client is client


def test_consul_client_is_reused_and_closed_once_on_shutdown(
    monkeypatch, consul_client_factory
):
    configure_consul(monkeypatch, enabled=True)

    with TestClient(main.app):
        client = getattr(main.app.state, "consul_client", None)
        assert client is not None
        assert main.app.state.consul_client is client
        assert main.app.state.consul_client is client
        assert client.close_calls == 0

    assert len(consul_client_factory) == 1
    assert client.close_calls == 1


@pytest.mark.asyncio
async def test_consul_client_is_closed_when_lifespan_body_raises(
    monkeypatch, consul_client_factory
):
    configure_consul(monkeypatch, enabled=True)

    with pytest.raises(RuntimeError, match="startup task failed"):
        async with main.lifespan(main.app):
            client = getattr(main.app.state, "consul_client", None)
            assert client is not None
            raise RuntimeError("startup task failed")

    assert len(consul_client_factory) == 1
    assert client.close_calls == 1


def test_lifespan_registration_does_not_affect_health_or_readiness(
    monkeypatch, consul_client_factory
):
    configure_consul(monkeypatch, enabled=True)

    with TestClient(main.app) as client:
        consul_client = getattr(main.app.state, "consul_client", None)
        assert consul_client is not None
        calls_before_health = list(consul_client.request_calls)
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert consul_client.request_calls == calls_before_health

    paths = [path for _, path, _ in consul_client.request_calls]
    assert "/v1/agent/service/register" in paths
    assert any(path.startswith("/v1/agent/service/deregister/") for path in paths)


def test_standalone_readiness_and_admission_remain_operational(
    monkeypatch, consul_client_factory
):
    configure_consul(monkeypatch, enabled=False)

    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        permits = []
        try:
            for _ in range(main.admission_controller.capacity):
                permit = main.admission_controller.try_acquire()
                assert permit is not None
                permits.append(permit)

            assert client.get("/ready").status_code == 200
            assert client.get("/health").status_code == 200
        finally:
            for permit in permits:
                permit.release()

    assert consul_client_factory == []
