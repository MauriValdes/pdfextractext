"""Contexto y middleware ASGI para X-Correlation-ID en MS2."""

import hashlib
import logging
import re
import uuid
from contextvars import ContextVar

from starlette.types import ASGIApp, Receive, Scope, Send


CORRELATION_HEADER = b"x-correlation-id"
CORRELATION_HEADER_CANONICAL = b"X-Correlation-ID"
_VALID_CORRELATION_ID = re.compile(rb"[A-Za-z0-9._:-]{1,128}\Z")

_correlation_id: ContextVar[str | None] = ContextVar(
    "ms2_correlation_id",
    default=None,
)
_logger = logging.getLogger(__name__)


def get_correlation_id() -> str | None:
    """Devuelve el ID efectivo del contexto async actual, si existe."""
    return _correlation_id.get()


def get_correlation_id_hash() -> str | None:
    """Devuelve el SHA-256 hexadecimal del ID efectivo del contexto actual."""
    value = get_correlation_id()
    if value is None:
        return None
    return correlation_id_hash(value)


def correlation_id_hash(value: str) -> str:
    """Calcula el SHA-256 hexadecimal de un ID efectivo."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _effective_correlation_id(raw_headers: list[tuple[bytes, bytes]]) -> str:
    supplied = [
        value
        for name, value in raw_headers
        if name.lower() == CORRELATION_HEADER
    ]
    if len(supplied) == 1:
        # OWS HTTP exterior es exclusivamente SP y HTAB. No usar str.strip(),
        # que también eliminaría otros caracteres Unicode/controles.
        value = supplied[0].strip(b" \t")
        if _VALID_CORRELATION_ID.fullmatch(value):
            return value.decode("ascii")
    return str(uuid.uuid4())


class CorrelationIdMiddleware:
    """Resuelve la correlación por request y la refleja en toda respuesta."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers", []))
        effective_id = _effective_correlation_id(raw_headers)
        effective_id_bytes = effective_id.encode("ascii")
        correlation_hash = correlation_id_hash(effective_id)
        context_token = _correlation_id.set(effective_id)
        try:
            # ServerErrorMiddleware está fuera de los middleware de usuario;
            # el scope permite responder tras restaurar el ContextVar.
            scope.setdefault("state", {})["correlation_id"] = effective_id

            # La app ve una única instancia normalizada; el valor rechazado
            # no se propaga ni queda disponible mediante Request.
            scope["headers"] = [
                (name, value)
                for name, value in raw_headers
                if name.lower() != CORRELATION_HEADER
            ] + [(CORRELATION_HEADER_CANONICAL, effective_id_bytes)]

            async def send_with_correlation(message) -> None:
                if message["type"] == "http.response.start":
                    headers = [
                        (name, value)
                        for name, value in message.get("headers", [])
                        if name.lower() != CORRELATION_HEADER
                    ]
                    headers.append(
                        (CORRELATION_HEADER_CANONICAL, effective_id_bytes)
                    )
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, receive, send_with_correlation)
        finally:
            # El evento registra solo el hash, incluso si hubo excepción o
            # cancelación. El contexto se restaura siempre al token anterior.
            try:
                _logger.info(
                    "HTTP request completed",
                    extra={"correlation_id_hash": correlation_hash},
                )
            finally:
                _correlation_id.reset(context_token)
