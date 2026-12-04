"""Secure asynchronous HTTP client for the Consul Agent API."""

from urllib.parse import urlsplit

import httpx

from src.config.config import Settings


class ConsulClientError(Exception):
    """Sanitized error raised for Consul client failures."""


class ConsulClient:
    """Reusable HTTPX client scoped to the configured Consul server."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not settings.consul_enabled:
            raise ConsulClientError("Consul integration is disabled")

        self._base_url = httpx.URL(settings.consul_url)
        self._client: httpx.AsyncClient | None = None

        try:
            self._client = httpx.AsyncClient(
                base_url=settings.consul_url,
                headers={"X-Consul-Token": settings.consul_token},
                verify=settings.consul_ca_file,
                timeout=settings.consul_timeout_seconds,
                follow_redirects=False,
                transport=transport,
            )
        except Exception:
            raise ConsulClientError("Unable to initialize Consul HTTP client") from None

    @staticmethod
    def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
        return url.scheme, url.host, url.port

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: object | None = None,
    ) -> httpx.Response:
        """Send a request only to the configured Consul origin."""
        if self._client is None:
            raise ConsulClientError("Consul HTTP client is closed")

        candidate = urlsplit(path)
        if candidate.scheme or candidate.netloc:
            raise ConsulClientError("Consul request path must be relative")

        try:
            request = self._client.build_request(method, path, json=json)
            if self._origin(request.url) != self._origin(self._base_url):
                raise ConsulClientError("Consul request destination is not allowed")
            return await self._client.send(request)
        except httpx.HTTPError:
            raise ConsulClientError("Consul request failed") from None

    async def aclose(self) -> None:
        """Close the reusable HTTPX client."""
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    async def __aenter__(self) -> "ConsulClient":
        if self._client is None:
            raise ConsulClientError("Consul HTTP client is closed")
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={str(self._base_url)!r})"
