"""Multiusuario: perfil, aislamiento (WHERE + RLS), planes, límite de IA, cuenta y métricas de admin."""
import base64
import uuid
from datetime import date

import db
import ia
from conftest import como, eventos
from test_gastos import gasto

PERFIL = {"nombre": "Ana", "anio_nacimiento": date.today().year - 30, "sexo": "Femenino",
          "pais": "pe", "departamento": "Arequipa", "ciudad": "Cayma", "acepta_terminos": True}
IMAGEN = {"imagen_base64": base64.b64encode(b"img").decode(), "mime_type": "image/png"}


def test_me_nuevo_usuario_perfil_incompleto_y_plan_gratis(client, otro):
    como(otro)
    me = client.get("/api/me").json()
    assert me["bd_disponible"] is True
    p = me["perfil"]
    assert p["perfil_completo"] is False and p["rol"] == "usuario"
    assert p["plan"]["plan_id"] == "free" and p["plan"]["limite_ia_mes"] == 15
    assert p["campana_id"] == "lanzamiento-2026"


def test_admin_es_el_correo_configurado(client):
    assert client.get("/api/me").json()["perfil"]["rol"] == "admin"


def test_guardar_perfil(client, otro):
    como(otro)
    r = client.put("/api/perfil", json=PERFIL)
    assert r.status_code == 200
    p = r.json()
    assert p["perfil_completo"] is True and p["pais"] == "PE" and p["departamento"] == "Arequipa"


def test_perfil_invalido_422(client):
    assert client.put("/api/perfil", json=PERFIL | {"anio_nacimiento": date.today().year - 5}).status_code == 422
    assert client.put("/api/perfil", json=PERFIL | {"sexo": "Z"}).status_code == 422
    assert client.put("/api/perfil", json=PERFIL | {"acepta_terminos": False}).status_code == 422


def test_campana_desconocida_queda_como_organico(client):
    from conftest import sesion
    s = sesion("nuevo@example.com", campana="no-existe")
    como(s)
    assert client.get("/api/me").json()["perfil"]["campana_id"] == "organico"


def test_gastos_aislados_entre_usuarios(client, admin_sesion, otro):
    gid = client.post("/api/gastos", json=gasto(monto_total=50)).json()["id"]

    como(otro)
    assert client.get("/api/gastos").json() == []
    assert client.get("/api/kpis/mes").json()["PEN"]["total"] == 0
    assert client.put(f"/api/gastos/{gid}", json=gasto()).status_code == 404
    assert client.delete(f"/api/gastos/{gid}").status_code == 404
    # Reusar el id de otro usuario no pisa su gasto
    assert client.post("/api/gastos", json=gasto(id=gid, monto_total=1)).status_code == 409
    client.post("/api/gastos", json=gasto(monto_total=7))
    assert client.get("/api/kpis/mes").json()["PEN"]["total"] == 7

    como(admin_sesion)
    lista = client.get("/api/gastos").json()
    assert [g["monto_total"] for g in lista] == [50]
    assert lista[0]["usuario_id"] == admin_sesion["usuario_id"]


def test_rls_filtra_aunque_falte_el_where(client, otro):
    """Defensa en profundidad: un rol sin privilegios que consulta sin WHERE solo ve lo suyo."""
    client.post("/api/gastos", json=gasto())
    como(otro)
    client.post("/api/gastos", json=gasto())
    with db.conexion() as conn:
        conn.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rls_prueba') "
                     "THEN CREATE ROLE rls_prueba; END IF; END $$")
        conn.execute("GRANT SELECT ON gastos TO rls_prueba")
        conn.execute("SET ROLE rls_prueba")
        conn.execute("SELECT set_config('app.usuario_id', %s, false), set_config('app.admin', 'off', false)",
                     (otro["usuario_id"],))
        visibles = conn.execute("SELECT usuario_id FROM gastos").fetchall()
        conn.execute("SELECT set_config('app.admin', 'on', false)")
        todos = conn.execute("SELECT usuario_id FROM gastos").fetchall()
        conn.execute("RESET ROLE")
        conn.rollback()
    assert [str(v["usuario_id"]) for v in visibles] == [otro["usuario_id"]]
    assert len(todos) == 2


def test_cambiar_plan_guarda_historial(client):
    planes = client.get("/api/planes").json()
    assert [p["plan_id"] for p in planes] == ["free", "pro", "familia"]
    r = client.post("/api/suscripcion", json={"plan_id": "pro"})
    assert r.status_code == 200 and r.json()["plan"]["plan_id"] == "pro"
    assert client.post("/api/suscripcion", json={"plan_id": "no-existe"}).status_code == 404
    with db.conexion(admin=True) as conn:
        subs = conn.execute("SELECT plan_id, fin FROM suscripciones ORDER BY suscripcion_id").fetchall()
    assert [s["plan_id"] for s in subs] == ["free", "pro"]
    assert subs[0]["fin"] is not None and subs[1]["fin"] is None


def test_limite_de_ia_por_plan(client, admin_sesion, monkeypatch):
    monkeypatch.setattr(ia, "escanear", lambda datos, mime: {"categoria": "Otros"})
    with db.conexion(admin=True) as conn:
        for _ in range(15):
            conn.execute("INSERT INTO uso_ia (usuario_id, tipo) VALUES (%s, 'escanear')", (admin_sesion["usuario_id"],))
        conn.commit()
    r = client.post("/api/ia/escanear", json=IMAGEN)
    assert r.status_code == 429
    client.post("/api/suscripcion", json={"plan_id": "pro"})
    assert client.post("/api/ia/escanear", json=IMAGEN).status_code == 200
    assert client.get("/api/me").json()["perfil"]["plan"]["uso_ia_mes"] == 16


def test_eliminar_cuenta_borra_y_avisa_a_fabric(client, otro):
    como(otro)
    gid = client.post("/api/gastos", json=gasto()).json()["id"]
    assert client.delete("/api/cuenta").status_code == 204
    assert [e["op_type"] for e in eventos() if str(e["gasto_id"]) == gid] == ["INSERT", "DELETE"]
    assert client.get("/api/me").status_code == 401
    with db.conexion(admin=True) as conn:
        assert conn.execute("SELECT count(*) AS n FROM usuarios WHERE email = 'otra@example.com'").fetchone()["n"] == 0


def test_metricas_admin_por_segmento(client, admin_sesion, otro):
    como(otro)
    client.put("/api/perfil", json=PERFIL)
    client.post("/api/gastos", json=gasto(monto_total=40))
    assert client.get("/api/admin/metricas").status_code == 403

    como(admin_sesion)
    m = client.get("/api/admin/metricas").json()
    assert m["totales"]["usuarios"] == 2
    edades = {r["clave"]: r for r in m["por_rango_edad"]}
    assert edades["25-34"]["usuarios"] == 1 and edades["25-34"]["gasto_30d"] == 40
    assert edades["Sin dato"]["usuarios"] == 1
    assert {r["clave"] for r in m["por_canal"]} == {"organico", "redes"}
    assert "email" not in str(m)


def test_migracion_asigna_gastos_sin_dueno_al_admin(client, admin_sesion):
    with db.conexion(admin=True) as conn:
        conn.execute("ALTER TABLE gastos ALTER COLUMN usuario_id DROP NOT NULL")
        conn.execute("""INSERT INTO gastos (id, fecha_registro, fecha_gasto, categoria, concepto, tipo_gasto,
                        metodo_pago, moneda, cantidad, monto_total, fabric_enviado)
                        VALUES (%s, now(), current_date, 'Otros', 'Legado', 'Fijo', 'TD', 'PEN', 1, 5, TRUE)""",
                     (uuid.uuid4(),))
        conn.commit()
    db._schema_ok = False
    with db.conexion(admin=True) as conn:
        fila = conn.execute("SELECT usuario_id FROM gastos WHERE concepto = 'Legado'").fetchone()
        nulo = conn.execute("SELECT is_nullable FROM information_schema.columns "
                            "WHERE table_name = 'gastos' AND column_name = 'usuario_id'").fetchone()
    assert str(fila["usuario_id"]) == admin_sesion["usuario_id"]
    assert nulo["is_nullable"] == "NO"
    ev = eventos()
    assert [e["op_type"] for e in ev] == ["UPDATE"]  # reemitido para que Fabric reciba el usuario_id
    assert ev[0]["payload"]["usuario_id"] == admin_sesion["usuario_id"] and ev[0]["version"] == 2
