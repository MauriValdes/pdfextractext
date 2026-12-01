"""Contrato de readiness local de MS2 (fase RED de Unidad 5.2)."""

import pytest
from fastapi.testclient import TestClient

from src.core.admission import AdmissionController
from src.main import admission_controller, app


@pytest.fixture(autouse=True)
def reset_admission_controller():
    """Evita que el estado global del controlador filtre entre pruebas."""
    admission_controller.reopen()
    try:
        yield
    finally:
        assert admission_controller.in_use == 0, "la prueba dejó permisos de admisión ocupados"
        admission_controller.reopen()


def test_ready_returns_200_after_application_initialization():
    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200


def test_ready_returns_503_when_application_is_not_prepared():
    # La app importa, pero sin un lifespan activo no ha completado su inicialización.
    client = TestClient(app)

    response = client.get("/ready")

    assert response.status_code == 503


def test_health_remains_live_before_and_after_application_initialization():
    unstarted_client = TestClient(app)
    unstarted_response = unstarted_client.get("/health")

    with TestClient(app) as client:
        initialized_response = client.get("/health")

    assert unstarted_response.status_code == 200
    assert unstarted_response.json() == {"status": "ok"}
    assert initialized_response.status_code == 200
    assert initialized_response.json() == {"status": "ok"}


def test_temporary_admission_saturation_does_not_change_readiness():
    assert isinstance(admission_controller, AdmissionController)

    with TestClient(app) as client:
        permits = []
        try:
            for _ in range(admission_controller.capacity):
                permit = admission_controller.try_acquire()
                assert permit is not None, "no se pudo ocupar toda la capacidad de admisión"
                permits.append(permit)

            assert admission_controller.in_use == admission_controller.capacity
            ready_while_saturated = client.get("/ready")
            health_while_saturated = client.get("/health")
        finally:
            for permit in permits:
                permit.release()

        ready_after_release = client.get("/ready")

    assert ready_while_saturated.status_code == 200
    assert health_while_saturated.status_code == 200
    assert health_while_saturated.json() == {"status": "ok"}
    assert ready_after_release.status_code == 200
