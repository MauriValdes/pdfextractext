"""Pruebas contractuales de X-Correlation-ID para el borde HTTP de MS2."""

import asyncio
import hashlib
import logging
import re
import threading
import uuid

import fitz
import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from src.core.exceptions import ExtractionError
from src.main import admission_controller, app
from src.schemas.extraction import ExtractionResponse
from src.services.extraction_service import ExtractionService


HEADER = "X-Correlation-ID"
UUID4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def raw_pdf_request(client, headers=None):
    request_headers = {"Content-Type": "application/pdf"}
    request_headers.update(headers or {})
    return client.post("/extract", content=b"%PDF-correlation-test", headers=request_headers)


def assert_single_response_id(response, expected=None):
    values = response.headers.get_list(HEADER.lower())
    assert len(values) == 1
    if expected is not None:
        assert values[0] == expected
    return values[0]


def assert_uuid4(value):
    assert UUID4_PATTERN.fullmatch(value)
    assert str(uuid.UUID(value)) == value


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def successful_extraction(monkeypatch):
    monkeypatch.setattr(
        ExtractionService,
        "extract",
        lambda *_args, **_kwargs: ExtractionResponse(
            content="texto", page_count=1
        ),
    )


@pytest.mark.parametrize(
    ("header_name", "raw_value", "expected"),
    [
        pytest.param(HEADER, "A", "A", id="minimo"),
        pytest.param("x-correlation-id", "aZ09._:-", "aZ09._:-", id="nombre-minusculas-y-gramatica"),
        pytest.param(HEADER, "  id-7\t", "id-7", id="trim-solo-ows-exterior"),
        pytest.param(HEADER, "a" * 128, "a" * 128, id="longitud-maxima"),
    ],
)
def test_valid_correlation_id_is_preserved_exactly(
    client, successful_extraction, header_name, raw_value, expected
):
    response = raw_pdf_request(client, {header_name: raw_value})

    assert response.status_code == 200
    assert_single_response_id(response, expected)


@pytest.mark.parametrize(
    ("headers", "case"),
    [
        pytest.param({}, "ausente", id="ausente"),
        pytest.param({HEADER: ""}, "vacio", id="vacio"),
        pytest.param({HEADER: " \t "}, "solo-ows", id="solo-ows"),
        pytest.param({HEADER: "a" * 129}, "demasiado-largo", id="129-caracteres"),
        pytest.param({HEADER: "id 7"}, "espacio-interior", id="espacio-interior"),
        pytest.param({HEADER: "id,other"}, "coma", id="coma"),
        pytest.param({HEADER: "señal"}, "unicode", id="unicode"),
        pytest.param({HEADER: "id\t7"}, "tab-interior", id="tab-interior"),
        pytest.param({HEADER: "id\n7"}, "control", id="control"),
    ],
)
def test_missing_or_invalid_correlation_id_is_replaced(
    client, successful_extraction, headers, case
):
    if case == "unicode":
        response = client.post(
            "/extract",
            content=b"%PDF-correlation-test",
            headers=[
                (b"content-type", b"application/pdf"),
                (b"x-correlation-id", "señal".encode("utf-8")),
            ],
        )
    else:
        response = raw_pdf_request(client, headers)

    assert response.status_code == 200, case
    effective_id = assert_single_response_id(response)
    assert_uuid4(effective_id)


def test_duplicate_correlation_headers_are_discarded(client, successful_extraction):
    response = client.post(
        "/extract",
        content=b"%PDF-correlation-test",
        headers=[
            ("Content-Type", "application/pdf"),
            (HEADER, "id-a"),
            ("x-correlation-id", "id-b"),
        ],
    )

    assert response.status_code == 200
    effective_id = assert_single_response_id(response)
    assert_uuid4(effective_id)
    assert effective_id not in {"id-a", "id-b"}


def test_rejected_raw_correlation_value_is_not_logged(
    client, caplog, successful_extraction
):
    rejected_value = "raw-invalid,id"
    response = raw_pdf_request(client, {HEADER: rejected_value})

    assert response.status_code == 200
    assert_uuid4(assert_single_response_id(response))
    assert rejected_value not in caplog.text


def test_validation_error_logs_hash_without_raw_correlation_id(client, caplog):
    correlation_id = "validation-log-id"
    response = client.post(
        "/extract",
        data={"file": "not-an-upload"},
        headers={HEADER: correlation_id},
    )

    expected_hash = hashlib.sha256(correlation_id.encode("utf-8")).hexdigest()
    assert response.status_code == 422
    assert_single_response_id(response, correlation_id)
    assert any(
        getattr(record, "correlation_id_hash", None) == expected_hash
        for record in caplog.records
    )
    assert correlation_id not in caplog.text


@pytest.mark.parametrize(
    ("filename", "content", "expected_status", "expected_event"),
    [
        (
            "private-customer-name.pdf",
            None,
            200,
            "extraction.completed",
        ),
        (
            "private-customer-name.pdf",
            b"%PDF-1.4 malformed private-parser-detail",
            422,
            "extraction.failed",
        ),
    ],
)
def test_extraction_events_are_structured_redacted_and_hash_correlated(
    client, caplog, filename, content, expected_status, expected_event
):
    correlation_id = "ms2-structured-extraction-event"
    expected_hash = hashlib.sha256(correlation_id.encode()).hexdigest()
    caplog.set_level(logging.INFO)
    if content is None:
        pdf = fitz.open()
        pdf.new_page().insert_text((72, 72), "synthetic test")
        content = pdf.tobytes()
        pdf.close()

    response = client.post(
        "/extract",
        files={"file": (filename, content, "application/pdf")},
        headers={HEADER: correlation_id},
    )

    extraction_records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == expected_event
    ]
    assert response.status_code == expected_status
    assert len(extraction_records) == 1
    assert extraction_records[0].correlation_id_hash == expected_hash
    assert filename not in caplog.text
    assert correlation_id not in caplog.text
    assert "private-parser-detail" not in caplog.text


@pytest.mark.parametrize(
    ("headers", "response_kind"),
    [
        pytest.param({HEADER: "success-id"}, "success", id="respuesta-exitosa"),
        pytest.param({HEADER: "application-error"}, "application", id="error-aplicacion"),
        pytest.param({HEADER: "validation-error"}, "validation", id="error-validacion"),
    ],
)
def test_correlation_response_header_on_success_and_application_errors(
    client, successful_extraction, headers, response_kind, monkeypatch
):
    if response_kind == "validation":
        response = client.post("/extract", data={"file": "not-an-upload"}, headers=headers)
        assert response.status_code == 422
    elif response_kind == "application":
        monkeypatch.setattr(
            ExtractionService,
            "extract",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ExtractionError()),
        )
        response = raw_pdf_request(client, headers)
        assert response.status_code == 422
    else:
        response = raw_pdf_request(client, headers)
        assert response.status_code == 200

    assert_single_response_id(response, headers[HEADER])


def test_correlation_response_header_on_admission_503(client):
    admission_controller.close()
    try:
        response = raw_pdf_request(client, {HEADER: "admission-id"})
    finally:
        admission_controller.reopen()

    assert response.status_code == 503
    assert_single_response_id(response, "admission-id")


def test_uncaught_500_preserves_standard_body_and_correlation_without_logging_raw_id(
    caplog,
):
    route_path = "/_test_uncaught_correlation_error"
    correlation_id = "uncaught-error-id"

    async def raise_uncaught_error(request: Request):
        raise RuntimeError(
            f"diagnostic includes request correlation {request.headers[HEADER]}"
        )

    app.add_api_route(route_path, raise_uncaught_error, methods=["GET"])
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get(
                route_path,
                headers={HEADER: correlation_id},
            )
    finally:
        app.router.routes[:] = [
            route
            for route in app.router.routes
            if getattr(route, "path", None) != route_path
        ]

    expected_hash = hashlib.sha256(correlation_id.encode("utf-8")).hexdigest()
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert_single_response_id(response, correlation_id)
    assert any(
        getattr(record, "correlation_id_hash", None) == expected_hash
        for record in caplog.records
    )
    assert correlation_id not in caplog.text


def test_application_error_logs_hash_and_restores_request_context(
    client, caplog, monkeypatch, successful_extraction
):
    monkeypatch.setattr(
        ExtractionService,
        "extract",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ExtractionError()),
    )
    error_response = raw_pdf_request(client, {HEADER: "exception-id"})
    next_response = client.get("/health", headers={HEADER: "after-error-id"})

    assert error_response.status_code == 422
    assert_single_response_id(error_response, "exception-id")
    assert next_response.status_code == 200
    expected_hash = hashlib.sha256(b"exception-id").hexdigest()
    next_hash = hashlib.sha256(b"after-error-id").hexdigest()
    logged_hashes = [
        getattr(record, "correlation_id_hash", None)
        for record in caplog.records
    ]
    assert expected_hash in logged_hashes
    assert next_hash in logged_hashes
    assert "exception-id" not in caplog.text
    assert "after-error-id" not in caplog.text


@pytest.mark.asyncio
async def test_concurrent_requests_have_isolated_context_and_hashed_logs(
    caplog, monkeypatch
):
    def controlled_extract(*_args, **_kwargs):
        return ExtractionResponse(content="texto", page_count=1)

    monkeypatch.setattr(ExtractionService, "extract", controlled_extract)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            requests = [
                asyncio.create_task(
                    raw_pdf_request(client, {HEADER: value})
                )
                for value in ("concurrent-a", "concurrent-b")
            ]
            responses = await asyncio.gather(*requests)

    assert [response.status_code for response in responses] == [200, 200]
    assert [
        assert_single_response_id(response)
        for response in responses
    ] == ["concurrent-a", "concurrent-b"]

    expected_hashes = {
        hashlib.sha256(value.encode("utf-8")).hexdigest()
        for value in ("concurrent-a", "concurrent-b")
    }
    correlation_hashes = {
        getattr(record, "correlation_id_hash", None)
        for record in caplog.records
        if getattr(record, "correlation_id_hash", None) is not None
    }
    assert expected_hashes <= correlation_hashes
    assert all(re.fullmatch(r"[0-9a-f]{64}", item) for item in correlation_hashes)
    assert "concurrent-a" not in caplog.text
    assert "concurrent-b" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_request_does_not_leak_context_to_next_request(
    caplog, monkeypatch
):
    extraction_started = threading.Event()
    release_extraction = threading.Event()

    def blocked_extract(*_args, **_kwargs):
        extraction_started.set()
        release_extraction.wait(timeout=3)
        return ExtractionResponse(content="texto", page_count=1)

    monkeypatch.setattr(ExtractionService, "extract", blocked_extract)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            cancelled = asyncio.create_task(
                raw_pdf_request(client, {HEADER: "cancelled-id"})
            )
            try:
                assert await asyncio.to_thread(extraction_started.wait, 2)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
            finally:
                release_extraction.set()

            next_response = await raw_pdf_request(client, {HEADER: "after-cancel-id"})

    assert next_response.status_code == 200
    assert_single_response_id(next_response, "after-cancel-id")
    expected_hash = hashlib.sha256(b"after-cancel-id").hexdigest()
    assert any(
        getattr(record, "correlation_id_hash", None) == expected_hash
        for record in caplog.records
    )
    assert "cancelled-id" not in caplog.text
    assert "after-cancel-id" not in caplog.text
