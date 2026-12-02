from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import ipaddress
import logging
import random
import socket
from urllib.parse import urlencode, urlsplit
import uuid

from src.config.config import settings
from src.core.logging_config import configure_logging

# Configurar logging centralizado ANTES de importar FastAPI y routers.
# Se usa el nivel desde la configuración de la aplicación (LOG_LEVEL por defecto INFO).
configure_logging(
    "ms2-extraction",
    level=settings.logging_level,
)

# 1) Dependencias de la aplicación (importadas con el logging ya configurado).
from fastapi import FastAPI, HTTPException, Request, status  # noqa: E402

from src.api.extract_api import router as extract_router  # noqa: E402
from src.core.admission import AdmissionController  # noqa: E402
from src.core.exceptions import register_exception_handlers  # noqa: E402
from src.middleware.admission import AdmissionMiddleware  # noqa: E402
from src.middleware.correlation import CorrelationIdMiddleware  # noqa: E402
from src.consul.client import ConsulClient  # noqa: E402

# 2) Control de admisión acotada por proceso (Factor 8). Una única instancia
# por proceso/event loop; la capacidad se fija en el arranque desde la
# configuración (MAX_ADMITTED_EXTRACTIONS, valor predeterminado 2). No
# confundir con la capacidad de extracción, serializada a 1 por proceso
# mediante app.state.extraction_lock.
admission_controller = AdmissionController(
    capacity=settings.max_admitted_extractions,
)

logger = logging.getLogger(__name__)
_CONSUL_RECONCILIATION_INTERVAL_SECONDS = 10.0
_CONSUL_RETRY_BASE_SECONDS = 1.0
_CONSUL_RETRY_MAX_SECONDS = 30.0
_TRAEFIK_REQUIRED_TAGS = (
    "traefik.enable=true",
    "traefik.http.routers.extract-service.rule="
    "Host(`traefik-internal`) && Method(`POST`) && Path(`/extract`)",
    "traefik.http.routers.extract-service.entrypoints=internal",
    "traefik.http.routers.extract-service.priority=1000",
    "traefik.http.routers.extract-service.service=extract-service",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.path=/ready",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.interval=10s",
    "traefik.http.services.extract-service.loadbalancer.healthcheck.timeout=2s",
)


def _has_required_traefik_tags(tags: object) -> bool:
    if not isinstance(tags, list):
        return False

    required_by_key = {
        tag.partition("=")[0]: tag for tag in _TRAEFIK_REQUIRED_TAGS
    }
    for tag in tags:
        if not isinstance(tag, str):
            continue
        key, separator, _ = tag.partition("=")
        if separator and key in required_by_key and tag != required_by_key[key]:
            return False

    return all(tag in tags for tag in _TRAEFIK_REQUIRED_TAGS)


def _advertise_address() -> str:
    """Select the local interface used to reach Consul, unless explicitly overridden."""
    configured = settings.ms2_advertise_address
    address = configured or _route_local_address()
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        raise ValueError("MS2 advertise address must be a valid IP address") from None
    if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast:
        raise ValueError("MS2 advertise address must be reachable by Consul")
    return str(parsed)


def _route_local_address() -> str:
    """Return the source IP selected by the OS route to the Consul endpoint."""
    endpoint = urlsplit(settings.consul_url)
    host = endpoint.hostname
    if not host:
        raise ValueError("Consul endpoint host is unavailable")
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    destinations = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
    last_error = None

    for family, socktype, protocol, _, destination in destinations:
        try:
            with socket.socket(family, socktype, protocol) as route_socket:
                # UDP connect selects a route and source address without sending data.
                route_socket.connect(destination)
                return route_socket.getsockname()[0]
        except OSError as error:
            last_error = error

    if last_error is not None:
        raise last_error
    raise OSError("No route to the Consul endpoint could be selected")


def _consul_service_payload(service_id: str) -> dict:
    address = _advertise_address()
    check_address = f"[{address}]" if ":" in address else address
    instance_query = urlencode({"instance_id": service_id})
    return {
        "ID": service_id,
        "Name": "extract-service",
        "Tags": list(_TRAEFIK_REQUIRED_TAGS),
        "Address": address,
        "Port": 8000,
        "Check": {
            "HTTP": f"http://{check_address}:8000/ready?{instance_query}",
            "Interval": "10s",
            "Timeout": "2s",
            "Status": "critical",
            "DeregisterCriticalServiceAfter": "5m",
        },
    }


def _service_id_for_container() -> str:
    """Derive a stable Consul service ID from this container's stable hostname."""
    hostname = socket.gethostname().strip()
    if not hostname:
        raise ValueError("Container identity is unavailable")
    identity = uuid.uuid5(uuid.NAMESPACE_DNS, f"ms2-consul:{hostname}")
    return f"extract-service-{identity}"


async def _register_consul_service(
    client: ConsulClient,
    payload: dict,
) -> None:
    response = await client.request(
        "PUT",
        "/v1/agent/service/register",
        json=payload,
    )
    response.raise_for_status()


async def _reconcile_consul_service(
    client: ConsulClient,
    service_id: str,
) -> None:
    registered = False
    retry_base = _CONSUL_RETRY_BASE_SECONDS

    while True:
        try:
            payload = _consul_service_payload(service_id)
            if not registered:
                await _register_consul_service(client, payload)
                registered = True
            else:
                response = await client.request("GET", "/v1/agent/services")
                response.raise_for_status()
                services = response.json()
                current = services.get(service_id)
                expected = {
                    "ID": service_id,
                    "Service": payload["Name"],
                    "Address": payload["Address"],
                    "Port": payload["Port"],
                }
                if (
                    current is None
                    or any(
                        current.get(key) != value
                        for key, value in expected.items()
                    )
                    or not _has_required_traefik_tags(current.get("Tags"))
                ):
                    await _register_consul_service(client, payload)

            retry_base = _CONSUL_RETRY_BASE_SECONDS
            await asyncio.sleep(_CONSUL_RECONCILIATION_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = random.uniform(
                max(_CONSUL_RETRY_BASE_SECONDS, retry_base * 0.8),
                min(_CONSUL_RETRY_MAX_SECONDS, retry_base * 1.5),
            )
            logger.warning("MS2 service reconciliation with Consul failed")
            await asyncio.sleep(delay)
            retry_base = min(_CONSUL_RETRY_MAX_SECONDS, retry_base * 2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # El arranque habilita nuevas admisiones; recupera el controlador de un
    # close() anterior (apagado previo o ciclo de pruebas).
    app.state.ready = False
    admission_controller.reopen()
    app.state.extraction_lock = asyncio.Lock()
    app.state.consul_client = None
    app.state.consul_service_id = None
    try:
        async with AsyncExitStack() as resources:
            registration_task = None
            service_id = None
            if settings.consul_enabled:
                app.state.consul_client = await resources.enter_async_context(
                    ConsulClient(settings)
                )
                service_id = _service_id_for_container()
                app.state.consul_service_id = service_id
                registration_task = asyncio.create_task(
                    _reconcile_consul_service(app.state.consul_client, service_id)
                )
            app.state.ready = True
            try:
                yield
            finally:
                app.state.ready = False
                admission_controller.close()
                if registration_task is not None:
                    registration_task.cancel()
                    await asyncio.gather(registration_task, return_exceptions=True)
                if app.state.consul_client is not None and service_id is not None:
                    try:
                        response = await app.state.consul_client.request(
                            "PUT",
                            f"/v1/agent/service/deregister/{service_id}",
                        )
                        response.raise_for_status()
                    except Exception:
                        # Shutdown must continue even when Consul is unavailable.
                        logger.warning("Best-effort MS2 service deregistration failed")
                app.state.consul_client = None
                app.state.consul_service_id = None
                app.state.extraction_lock = None
    finally:
        app.state.ready = False
        admission_controller.close()
        app.state.extraction_lock = None
        app.state.consul_client = None
        app.state.consul_service_id = None

app = FastAPI(
    title="PDF Extract Text API",
    description="API para procesar PDFs y extraer texto de forma síncrona",
    version="0.1.0",
    lifespan=lifespan,
)
app.state.ready = False

# 3) Middleware de admisión: aplica el control solo a POST /extract y responde
# 503 cuando no hay capacidad. Debe registrarse aquí, antes de que la
# aplicación reciba su primer scope: el stack ASGI se construye en ese primer
# uso (antes incluso del lifespan) y add_middleware falla después.
app.add_middleware(AdmissionMiddleware, admission=admission_controller)
# Debe envolver admisión: así también etiqueta el 503 generado antes de llegar
# a FastAPI, además de respuestas de validación y handlers de excepciones.
app.add_middleware(CorrelationIdMiddleware)

# Manejo centralizado de excepciones de dominio (AppError -> JSON HTTP)
register_exception_handlers(app)

app.include_router(extract_router)

@app.get("/")
async def root():
    return {
        "status": "online",
        "message": "Servidor funcionando sin base de datos (stateless)"
    }


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.get("/ready")
async def readiness_check(
    request: Request,
    instance_id: str | None = None,
):
    if not request.app.state.ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Servicio no preparado",
        )
    if instance_id is not None and instance_id != getattr(
        request.app.state,
        "consul_service_id",
        None,
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identidad de instancia incorrecta",
        )
    return {"status": "ready"}
