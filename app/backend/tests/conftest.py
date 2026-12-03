import os
import sys

# Config de prueba ANTES de importar la app
os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/finanzas_test")
os.environ["ALLOWED_EMAIL"] = "test@example.com"
os.environ["FABRIC_EVENTSTREAM_CONNECTION_STRING"] = "PENDIENTE"
os.environ["COOKIE_SECURE"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import db  # noqa: E402
import main  # noqa: E402


def limpiar():
    with db.conexion(admin=True) as conn:
        conn.execute("TRUNCATE gastos, eventos_fabric, uso_ia, suscripciones, usuarios RESTART IDENTITY CASCADE")
        conn.commit()


def sesion(email: str, nombre: str = "", campana: str | None = None) -> dict:
    """Crea (o recupera) el usuario como lo haría el login y devuelve el dict de sesión."""
    u = db.registrar_acceso(email, nombre, campana, permitir_nuevos=True)
    return {"usuario_id": str(u["usuario_id"]), "email": u["email"], "rol": u["rol"], "nombre": u["nombre"]}


def como(user: dict) -> None:
    main.app.dependency_overrides[main.usuario_actual] = lambda: user


@pytest.fixture()
def admin_sesion():
    limpiar()
    return sesion("test@example.com", "Admin Test")


@pytest.fixture()
def client(admin_sesion):
    como(admin_sesion)
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


@pytest.fixture()
def otro():
    """Segundo usuario (rol usuario). Usar como(otro) para cambiar la sesión del client."""
    return sesion("otra@example.com", "Otra Persona", campana="lanzamiento-2026")


@pytest.fixture()
def anonimo():
    main.app.dependency_overrides.clear()
    return TestClient(main.app)


def eventos():
    with db.conexion() as conn:
        return conn.execute("SELECT * FROM eventos_fabric ORDER BY id").fetchall()
