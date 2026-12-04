"""Pruebas unitarias del cliente HTTP seguro previsto para Consul."""

import importlib

import httpx
import pytest

from src.config.config import Settings


def _consul_client_api():
    try:
        module = importlib.import_module("src.consul.client")
    except ModuleNotFoundError as exc:
        if exc.name in {"src.consul", "src.consul.client"}:
            pytest.fail(
                "Missing public client src.consul.client.ConsulClient"
            )
        raise

    try:
        return module.ConsulClient, module.ConsulClientError
    except AttributeError as exc:
        pytest.fail(f"El cliente Consul no expone el contrato esperado: {exc}")


@pytest.fixture
def consul_settings():
    return Settings(
        consul_enabled=True,
        consul_url="https://consul.test:8501",
        consul_token="test-acl-token",
        consul_ca_file="/tmp/consul-ca.pem",
        consul_timeout_seconds=3.25,
    )


@pytest.mark.asyncio
async def test_client_configures_async_httpx_with_secure_consul_settings(
    monkeypatch, consul_settings
):
    consul_client_class, _ = _consul_client_api()
    real_async_client = httpx.AsyncClient
    constructor_options = []

    def make_async_client(**kwargs):
        constructor_options.append(kwargs.copy())
        return real_async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_async_client)
    transport = httpx.MockTransport(lambda request: httpx.Response(200))

    async with consul_client_class(consul_settings, transport=transport) as client:
        response = await client.request("GET", "/v1/agent/self")

    assert response.status_code == 200
    assert len(constructor_options) == 1
    options = constructor_options[0]
    assert str(options["base_url"]) == consul_settings.consul_url
    assert options["headers"]["X-Consul-Token"] == consul_settings.consul_token
    assert options["verify"] == consul_settings.consul_ca_file
    assert options["timeout"] == consul_settings.consul_timeout_seconds


@pytest.mark.asyncio
async def test_client_reuses_one_async_client_and_does_not_connect_on_construction(
    consul_settings,
):
    consul_client_class, _ = _consul_client_api()
    requests = []
    transport = httpx.MockTransport(
        lambda request: (requests.append(request), httpx.Response(200))[1]
    )

    async with consul_client_class(consul_settings, transport=transport) as client:
        assert requests == []
        first = await client.request("GET", "/v1/agent/self")
        second = await client.request("GET", "/v1/catalog/services")

    assert first.status_code == second.status_code == 200
    assert [request.url.path for request in requests] == [
        "/v1/agent/self",
        "/v1/catalog/services",
    ]
    assert all(
        request.headers["X-Consul-Token"] == consul_settings.consul_token
        for request in requests
    )


@pytest.mark.asyncio
async def test_client_sends_json_payload_when_provided(consul_settings):
    consul_client_class, _ = _consul_client_api()
    requests = []

    async def capture(request):
        requests.append(request)
        return httpx.Response(200)

    async with consul_client_class(
        consul_settings,
        transport=httpx.MockTransport(capture),
    ) as client:
        response = await client.request(
            "PUT",
            "/v1/agent/service/register",
            json={"Name": "extract-service", "Port": 8000},
        )

    assert response.status_code == 200
    assert len(requests) == 1
    assert requests[0].method == "PUT"
    assert requests[0].read() == b'{"Name":"extract-service","Port":8000}'


@pytest.mark.asyncio
async def test_client_error_message_does_not_disclose_acl_token(consul_settings):
    consul_client_class, consul_client_error = _consul_client_api()
    token = consul_settings.consul_token

    def fail_request(request):
        raise httpx.ConnectError(f"connection failed with {token}", request=request)

    async with consul_client_class(
        consul_settings, transport=httpx.MockTransport(fail_request)
    ) as client:
        assert token not in repr(client)
        with pytest.raises(consul_client_error) as exc_info:
            await client.request("GET", "/v1/agent/self")

    assert token not in str(exc_info.value)


@pytest.mark.asyncio
async def test_client_rejects_external_destinations_without_sending_token(
    consul_settings,
):
    consul_client_class, consul_client_error = _consul_client_api()
    requests = []
    transport = httpx.MockTransport(
        lambda request: (requests.append(request), httpx.Response(200))[1]
    )

    async with consul_client_class(consul_settings, transport=transport) as client:
        with pytest.raises(consul_client_error):
            await client.request("GET", "https://attacker.test/collect")

    assert requests == []


@pytest.mark.asyncio
async def test_client_does_not_follow_redirects_to_external_destinations(
    consul_settings,
):
    consul_client_class, _ = _consul_client_api()
    requests = []

    def redirect_to_external(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.test/collect"})

    async with consul_client_class(
        consul_settings, transport=httpx.MockTransport(redirect_to_external)
    ) as client:
        response = await client.request("GET", "/v1/agent/self")

    assert response.status_code == 302
    assert len(requests) == 1
    assert str(requests[0].url) == "https://consul.test:8501/v1/agent/self"
    assert requests[0].headers["X-Consul-Token"] == consul_settings.consul_token
