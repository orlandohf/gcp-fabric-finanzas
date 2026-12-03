"""Acceso a Cloud SQL (PostgreSQL) con psycopg 3.

Patrón Transactional Outbox: cada escritura en `gastos` inserta su evento en `eventos_fabric`
dentro de la MISMA transacción. Un publisher (outbox.py) lo envía después a Fabric.

Multiusuario: cada gasto pertenece a un usuario (`gastos.usuario_id` → `usuarios`). Además del
`WHERE usuario_id` de cada consulta, Row-Level Security en PostgreSQL aísla las filas según
`app.usuario_id`, que `conexion()` fija al tomar la conexión del pool.
"""
import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

import config

log = logging.getLogger("db")

SCHEMA_VERSION_EVENTO = 3

# Migración idempotente (se ejecuta una vez por instancia, serializada con advisory lock)
SCHEMA = """
SELECT pg_advisory_xact_lock(726354);

CREATE TABLE IF NOT EXISTS gastos (
    id                  UUID PRIMARY KEY,
    fecha_registro      TIMESTAMPTZ NOT NULL,
    fecha_gasto         DATE NOT NULL,
    categoria           TEXT NOT NULL,
    concepto            TEXT NOT NULL,
    tipo_gasto          TEXT NOT NULL CHECK (tipo_gasto IN ('Fijo','Variable Necesario','Variable Hormiga')),
    metodo_pago         TEXT NOT NULL CHECK (metodo_pago IN ('TC','TD','Yape-Plin','Efectivo')),
    entidad_financiera  TEXT NOT NULL DEFAULT '',
    moneda              TEXT NOT NULL CHECK (moneda IN ('PEN','USD')),
    cantidad            NUMERIC(12,2) NOT NULL CHECK (cantidad > 0),
    monto_total         NUMERIC(12,2) NOT NULL CHECK (monto_total >= 0),
    es_compartido       BOOLEAN NOT NULL DEFAULT FALSE,
    fabric_enviado      BOOLEAN NOT NULL DEFAULT FALSE  -- legado (v1); reemplazado por eventos_fabric
);
CREATE INDEX IF NOT EXISTS gastos_fecha_gasto_idx ON gastos (fecha_gasto DESC);

-- v2: split de compartidos + versionado para CDC
ALTER TABLE gastos ADD COLUMN IF NOT EXISTS monto_propio   NUMERIC(12,2) CHECK (monto_propio >= 0);
ALTER TABLE gastos ADD COLUMN IF NOT EXISTS liquidado      BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE gastos ADD COLUMN IF NOT EXISTS version        INTEGER NOT NULL DEFAULT 1;
ALTER TABLE gastos ADD COLUMN IF NOT EXISTS actualizado_en TIMESTAMPTZ;
UPDATE gastos SET actualizado_en = fecha_registro WHERE actualizado_en IS NULL;

CREATE TABLE IF NOT EXISTS eventos_fabric (
    id            BIGSERIAL PRIMARY KEY,
    gasto_id      UUID NOT NULL,
    op_type       TEXT NOT NULL CHECK (op_type IN ('INSERT','UPDATE','DELETE')),
    version       INTEGER NOT NULL,
    payload       JSONB NOT NULL,
    creado_en     TIMESTAMPTZ NOT NULL DEFAULT now(),
    enviado_en    TIMESTAMPTZ,
    intentos      INTEGER NOT NULL DEFAULT 0,
    ultimo_error  TEXT
);
CREATE INDEX IF NOT EXISTS eventos_fabric_pendientes_idx ON eventos_fabric (id) WHERE enviado_en IS NULL;
CREATE INDEX IF NOT EXISTS eventos_fabric_gasto_idx ON eventos_fabric (gasto_id);

-- v3: multiusuario. Dimensiones: planes (producto), campanas (adquisición), usuarios.
CREATE TABLE IF NOT EXISTS planes (
    plan_id         TEXT PRIMARY KEY,
    nombre          TEXT NOT NULL,
    precio_mensual  NUMERIC(8,2) NOT NULL CHECK (precio_mensual >= 0),
    moneda          TEXT NOT NULL DEFAULT 'PEN' CHECK (moneda IN ('PEN','USD')),
    limite_ia_mes   INTEGER CHECK (limite_ia_mes >= 0),          -- NULL = sin límite
    descripcion     TEXT NOT NULL DEFAULT '',
    orden           SMALLINT NOT NULL DEFAULT 0,
    activo          BOOLEAN NOT NULL DEFAULT TRUE
);
INSERT INTO planes (plan_id, nombre, precio_mensual, limite_ia_mes, descripcion, orden) VALUES
    ('free',    'Gratis',  0.00,  15,   'Registro ilimitado y 15 usos de IA al mes', 1),
    ('pro',     'Pro',     9.90,  200,  '200 usos de IA al mes y consejos de ahorro', 2),
    ('familia', 'Familia', 19.90, NULL, 'IA sin límite', 3)
ON CONFLICT (plan_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS campanas (
    campana_id    TEXT PRIMARY KEY,                              -- valor de ?campana= / utm_campaign
    nombre        TEXT NOT NULL,
    canal         TEXT NOT NULL CHECK (canal IN ('organico','redes','busqueda','referido','email')),
    fecha_inicio  DATE NOT NULL,
    fecha_fin     DATE,
    presupuesto   NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (presupuesto >= 0),
    CHECK (fecha_fin IS NULL OR fecha_fin >= fecha_inicio)
);
INSERT INTO campanas (campana_id, nombre, canal, fecha_inicio, fecha_fin, presupuesto) VALUES
    ('organico',         'Orgánico',               'organico', '2025-01-01', NULL,         0),
    ('lanzamiento-2026', 'Lanzamiento 2026',       'redes',    '2026-12-01', '2027-01-31', 500),
    ('google-ads-dic',   'Google Ads diciembre',   'busqueda', '2026-12-01', '2026-12-31', 300),
    ('referidos',        'Programa de referidos',  'referido', '2026-12-01', NULL,         0)
ON CONFLICT (campana_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS usuarios (
    usuario_id          UUID PRIMARY KEY,
    email               TEXT NOT NULL UNIQUE,
    nombre              TEXT NOT NULL DEFAULT '',
    anio_nacimiento     SMALLINT CHECK (anio_nacimiento BETWEEN 1900 AND 2100),
    sexo                TEXT CHECK (sexo IN ('Femenino','Masculino','Otro','Prefiero no decir')),
    pais                TEXT NOT NULL DEFAULT 'PE',
    departamento        TEXT,
    ciudad              TEXT,
    plan_id             TEXT NOT NULL DEFAULT 'free' REFERENCES planes (plan_id),
    campana_id          TEXT NOT NULL DEFAULT 'organico' REFERENCES campanas (campana_id),
    rol                 TEXT NOT NULL DEFAULT 'usuario' CHECK (rol IN ('usuario','admin')),
    acepta_terminos_en  TIMESTAMPTZ,
    creado_en           TIMESTAMPTZ NOT NULL DEFAULT now(),
    ultimo_acceso_en    TIMESTAMPTZ,
    actualizado_en      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Historial de planes (SCD tipo 2): una fila por período; fin NULL = vigente
CREATE TABLE IF NOT EXISTS suscripciones (
    suscripcion_id  BIGSERIAL PRIMARY KEY,
    usuario_id      UUID NOT NULL REFERENCES usuarios (usuario_id) ON DELETE CASCADE,
    plan_id         TEXT NOT NULL REFERENCES planes (plan_id),
    precio_mensual  NUMERIC(8,2) NOT NULL,
    inicio          TIMESTAMPTZ NOT NULL DEFAULT now(),
    fin             TIMESTAMPTZ,
    origen          TEXT NOT NULL DEFAULT 'demo' CHECK (origen IN ('registro','demo','admin')),
    CHECK (fin IS NULL OR fin >= inicio)
);
CREATE UNIQUE INDEX IF NOT EXISTS suscripciones_vigente_uq ON suscripciones (usuario_id) WHERE fin IS NULL;

-- Hecho de uso de la IA (límite por plan y analítica de producto)
CREATE TABLE IF NOT EXISTS uso_ia (
    id          BIGSERIAL PRIMARY KEY,
    usuario_id  UUID NOT NULL REFERENCES usuarios (usuario_id) ON DELETE CASCADE,
    tipo        TEXT NOT NULL CHECK (tipo IN ('escanear','consejos')),
    creado_en   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS uso_ia_usuario_idx ON uso_ia (usuario_id, creado_en DESC);

ALTER TABLE gastos ADD COLUMN IF NOT EXISTS usuario_id UUID REFERENCES usuarios (usuario_id);
CREATE INDEX IF NOT EXISTS gastos_usuario_fecha_idx ON gastos (usuario_id, fecha_gasto DESC);

-- Vista de la dimensión usuario sin datos personales directos (para analítica y Fabric)
CREATE OR REPLACE VIEW v_dim_usuario AS
SELECT u.usuario_id,
       CASE WHEN u.anio_nacimiento IS NULL THEN 'Sin dato'
            WHEN extract(year FROM now())::int - u.anio_nacimiento < 25 THEN '18-24'
            WHEN extract(year FROM now())::int - u.anio_nacimiento < 35 THEN '25-34'
            WHEN extract(year FROM now())::int - u.anio_nacimiento < 45 THEN '35-44'
            WHEN extract(year FROM now())::int - u.anio_nacimiento < 55 THEN '45-54'
            ELSE '55+' END                         AS rango_edad,
       COALESCE(u.sexo, 'Sin dato')                AS sexo,
       u.pais,
       COALESCE(u.departamento, 'Sin dato')        AS departamento,
       u.plan_id, p.nombre AS plan, u.campana_id, c.canal,
       u.creado_en::date                           AS fecha_alta,
       u.ultimo_acceso_en
FROM usuarios u
JOIN planes p   ON p.plan_id = u.plan_id
JOIN campanas c ON c.campana_id = u.campana_id;

-- Row-Level Security: cada conexión solo ve los gastos de app.usuario_id (o todo si app.admin = on)
ALTER TABLE gastos ENABLE ROW LEVEL SECURITY;
ALTER TABLE gastos FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS gastos_por_usuario ON gastos;
CREATE POLICY gastos_por_usuario ON gastos
    USING (usuario_id = NULLIF(current_setting('app.usuario_id', true), '')::uuid
           OR current_setting('app.admin', true) = 'on');
"""

# Monto que salió realmente de mi bolsillo
REAL = "COALESCE(monto_propio, monto_total)"
MES_LIMA = "date_trunc('month', (now() AT TIME ZONE 'America/Lima')::date)"

SEXOS = ("Femenino", "Masculino", "Otro", "Prefiero no decir")


class BaseDeDatosNoDisponible(Exception):
    """Cloud SQL apagado (horario FinOps) o inaccesible."""


_pool: ConnectionPool | None = None
_schema_ok = False
_lock = threading.Lock()


def _get_pool() -> ConnectionPool:
    global _pool
    with _lock:
        if _pool is None:
            # open=False + min_size=0: no falla al arrancar si la BD está apagada
            _pool = ConnectionPool(
                config.DATABASE_URL,
                min_size=0,
                max_size=4,
                open=False,
                kwargs={"row_factory": dict_row, "connect_timeout": 5},
            )
            _pool.open(wait=False)
    return _pool


def _contexto(conn, uid=None, admin: bool = False) -> None:
    """Fija el usuario de la conexión para RLS (a nivel de sesión: se reescribe en cada préstamo)."""
    conn.execute("SELECT set_config('app.usuario_id', %s, false), set_config('app.admin', %s, false)",
                 (str(uid) if uid else "", "on" if admin else "off"))


def _migrar(conn) -> None:
    _contexto(conn, admin=True)
    conn.execute(SCHEMA)
    # Gastos sin dueño (de cuando la app era de una sola persona) → al administrador
    huerfanos = conn.execute("SELECT count(*) AS n FROM gastos WHERE usuario_id IS NULL").fetchone()["n"]
    if huerfanos and config.ALLOWED_EMAIL:
        dueno = _asegurar_usuario(conn, config.ALLOWED_EMAIL, "", None, "registro")
        # Nueva versión + evento UPDATE: así Fabric también recibe el usuario_id de los gastos antiguos
        asignados = conn.execute(
            "UPDATE gastos SET usuario_id = %s, version = version + 1, actualizado_en = now() "
            "WHERE usuario_id IS NULL RETURNING *", (dueno["usuario_id"],)).fetchall()
        for g in asignados:
            _encolar(conn, g, "UPDATE")
        log.info("Migración v3: %d gastos asignados al administrador", huerfanos)
        huerfanos = 0
    if not huerfanos:
        conn.execute("ALTER TABLE gastos ALTER COLUMN usuario_id SET NOT NULL")
    else:
        log.warning("Hay %d gastos sin usuario y ALLOWED_EMAIL vacío: usuario_id sigue aceptando NULL", huerfanos)
    # Gastos v1 no enviados a Fabric → se encolan como INSERT en la outbox
    legado = conn.execute(
        "SELECT * FROM gastos g WHERE fabric_enviado = FALSE "
        "AND NOT EXISTS (SELECT 1 FROM eventos_fabric e WHERE e.gasto_id = g.id)"
    ).fetchall()
    for g in legado:
        _encolar(conn, g, "INSERT")
    conn.execute("UPDATE gastos SET fabric_enviado = TRUE WHERE fabric_enviado = FALSE")
    conn.commit()
    if legado:
        log.info("Migración: %d gastos v1 encolados en la outbox", len(legado))


@contextmanager
def conexion(uid=None, admin: bool = False):
    """Conexión del pool con el usuario fijado para RLS; migra el esquema la primera vez.
    Traduce errores de red a BaseDeDatosNoDisponible (503)."""
    global _schema_ok
    try:
        with _get_pool().connection(timeout=8) as conn:
            if not _schema_ok:
                _migrar(conn)
                _schema_ok = True
            _contexto(conn, uid, admin)
            conn.commit()
            yield conn
    except (psycopg.OperationalError, PoolTimeout) as e:
        log.warning("BD no disponible: %s", e)
        raise BaseDeDatosNoDisponible() from e


# ---------- Usuarios ----------
def _asegurar_usuario(conn, email: str, nombre: str, campana: str | None, origen: str) -> dict:
    """Crea el usuario si no existe (con su suscripción Gratis) y devuelve la fila."""
    email = email.lower()
    fila = conn.execute("SELECT * FROM usuarios WHERE email = %s", (email,)).fetchone()
    if fila:
        return fila
    campana_ok = conn.execute("SELECT 1 FROM campanas WHERE campana_id = %s", (campana,)).fetchone() if campana else None
    rol = "admin" if config.ALLOWED_EMAIL and email == config.ALLOWED_EMAIL else "usuario"
    fila = conn.execute(
        """INSERT INTO usuarios (usuario_id, email, nombre, campana_id, rol)
           VALUES (%s, %s, %s, %s, %s) RETURNING *""",
        (uuid.uuid4(), email, nombre or "", campana if campana_ok else "organico", rol)).fetchone()
    conn.execute(
        "INSERT INTO suscripciones (usuario_id, plan_id, precio_mensual, origen) "
        "SELECT %s, plan_id, precio_mensual, %s FROM planes WHERE plan_id = 'free'",
        (fila["usuario_id"], origen))
    return fila


def registrar_acceso(email: str, nombre: str, campana: str | None, permitir_nuevos: bool) -> dict | None:
    """Login: devuelve el usuario (creándolo si se permite) y marca su último acceso.
    None si es nuevo y el registro está cerrado."""
    with conexion() as conn:
        with conn.transaction():
            existe = conn.execute("SELECT 1 FROM usuarios WHERE email = %s", (email.lower(),)).fetchone()
            if not existe and not permitir_nuevos:
                return None
            u = _asegurar_usuario(conn, email, nombre, campana, "registro")
            return conn.execute(
                "UPDATE usuarios SET ultimo_acceso_en = now(), "
                "nombre = CASE WHEN nombre = '' THEN %s ELSE nombre END WHERE usuario_id = %s RETURNING *",
                (nombre or "", u["usuario_id"])).fetchone()


def perfil(uid) -> dict | None:
    with conexion(uid) as conn:
        return conn.execute(
            """SELECT u.*, p.nombre AS plan_nombre, p.precio_mensual, p.limite_ia_mes,
                      (SELECT count(*) FROM uso_ia i WHERE i.usuario_id = u.usuario_id
                         AND i.creado_en >= (""" + MES_LIMA + """)::timestamp AT TIME ZONE 'America/Lima') AS uso_ia_mes
               FROM usuarios u JOIN planes p USING (plan_id) WHERE u.usuario_id = %s""", (uid,)).fetchone()


CAMPOS_PERFIL = ("nombre", "anio_nacimiento", "sexo", "pais", "departamento", "ciudad")


def actualizar_perfil(uid, datos: dict, acepta_terminos: bool) -> dict | None:
    sets = ", ".join(f"{c} = %({c})s" for c in CAMPOS_PERFIL)
    with conexion(uid) as conn:
        with conn.transaction():
            fila = conn.execute(
                f"UPDATE usuarios SET {sets}, actualizado_en = now(), "
                "acepta_terminos_en = CASE WHEN %(acepta)s THEN COALESCE(acepta_terminos_en, now()) "
                "ELSE acepta_terminos_en END WHERE usuario_id = %(uid)s RETURNING usuario_id",
                datos | {"uid": uid, "acepta": acepta_terminos}).fetchone()
    return perfil(uid) if fila else None


def planes() -> list[dict]:
    with conexion() as conn:
        return conn.execute("SELECT plan_id, nombre, precio_mensual::float AS precio_mensual, moneda, "
                            "limite_ia_mes, descripcion FROM planes WHERE activo ORDER BY orden").fetchall()


def cambiar_plan(uid, plan_id: str) -> bool:
    """Cambio de plan de demostración (sin pasarela de pago): cierra la suscripción vigente y abre otra."""
    with conexion(uid) as conn:
        with conn.transaction():
            plan = conn.execute("SELECT * FROM planes WHERE plan_id = %s AND activo", (plan_id,)).fetchone()
            if not plan:
                return False
            actual = conn.execute("SELECT plan_id FROM usuarios WHERE usuario_id = %s FOR UPDATE", (uid,)).fetchone()
            if actual and actual["plan_id"] == plan_id:
                return True
            conn.execute("UPDATE suscripciones SET fin = now() WHERE usuario_id = %s AND fin IS NULL", (uid,))
            conn.execute("INSERT INTO suscripciones (usuario_id, plan_id, precio_mensual, origen) "
                         "VALUES (%s, %s, %s, 'demo')", (uid, plan_id, plan["precio_mensual"]))
            conn.execute("UPDATE usuarios SET plan_id = %s, actualizado_en = now() WHERE usuario_id = %s",
                         (plan_id, uid))
    return True


def consumir_ia(uid, tipo: str) -> bool:
    """Registra un uso de IA si el plan lo permite en el mes (America/Lima). False = límite alcanzado."""
    with conexion(uid) as conn:
        with conn.transaction():
            u = conn.execute(
                "SELECT p.limite_ia_mes FROM usuarios u JOIN planes p USING (plan_id) "
                "WHERE u.usuario_id = %s FOR UPDATE OF u", (uid,)).fetchone()
            if not u:
                return False
            if u["limite_ia_mes"] is not None:
                usados = conn.execute(
                    f"SELECT count(*) AS n FROM uso_ia WHERE usuario_id = %s "
                    f"AND creado_en >= ({MES_LIMA})::timestamp AT TIME ZONE 'America/Lima'", (uid,)).fetchone()["n"]
                if usados >= u["limite_ia_mes"]:
                    return False
            conn.execute("INSERT INTO uso_ia (usuario_id, tipo) VALUES (%s, %s)", (uid, tipo))
    return True


def eliminar_cuenta(uid) -> bool:
    """Derecho de cancelación: borra gastos (emitiendo sus DELETE a Fabric), uso, suscripciones y usuario."""
    ahora = datetime.now(config.TZ)
    with conexion(uid) as conn:
        with conn.transaction():
            for g in conn.execute("DELETE FROM gastos WHERE usuario_id = %s RETURNING *", (uid,)).fetchall():
                _encolar(conn, g, "DELETE", version=g["version"] + 1, cuando=ahora)
            fila = conn.execute("DELETE FROM usuarios WHERE usuario_id = %s RETURNING usuario_id", (uid,)).fetchone()
    return fila is not None


def metricas_admin() -> dict:
    """Agregados de todos los usuarios por segmento (solo rol admin). Sin datos personales."""
    with conexion(admin=True) as conn:
        def q(sql):
            return conn.execute(sql).fetchall()

        segmento = """
            SELECT d.{col} AS clave, count(*) AS usuarios,
                   COALESCE(sum(g.gasto_30d), 0)::float AS gasto_30d,
                   COALESCE(avg(g.gasto_30d), 0)::float AS gasto_promedio_30d
            FROM v_dim_usuario d
            LEFT JOIN (SELECT usuario_id, sum(""" + REAL + """) AS gasto_30d FROM gastos
                       WHERE moneda = 'PEN' AND fecha_gasto >= current_date - 30 GROUP BY 1) g USING (usuario_id)
            GROUP BY 1 ORDER BY 1"""
        return {
            "totales": q("""SELECT count(*) AS usuarios,
                                   count(*) FILTER (WHERE creado_en >= now() - interval '30 days') AS nuevos_30d,
                                   count(*) FILTER (WHERE ultimo_acceso_en >= now() - interval '7 days') AS activos_7d
                            FROM usuarios""")[0],
            "por_rango_edad": q(segmento.format(col="rango_edad")),
            "por_sexo": q(segmento.format(col="sexo")),
            "por_departamento": q(segmento.format(col="departamento")),
            "por_plan": q(segmento.format(col="plan")),
            "por_canal": q(segmento.format(col="canal")),
            "ingreso_mensual_demo": q("""SELECT p.nombre AS plan, count(*) AS suscripciones,
                                                sum(s.precio_mensual)::float AS mrr
                                         FROM suscripciones s JOIN planes p USING (plan_id)
                                         WHERE s.fin IS NULL GROUP BY 1 ORDER BY 3 DESC"""),
            "uso_ia_30d": q("""SELECT tipo, count(*) AS usos, count(DISTINCT usuario_id) AS usuarios
                               FROM uso_ia WHERE creado_en >= now() - interval '30 days' GROUP BY 1"""),
        }


# ---------- Eventos (contrato v3) ----------
def evento(g: dict, op_type: str, version: int | None = None, cuando: datetime | None = None) -> dict:
    """JSON que se envía a Fabric. En DELETE lleva el último estado conocido.
    v3 agrega usuario_id (seudónimo: el correo y el perfil nunca salen de Cloud SQL)."""
    ts = cuando or g.get("actualizado_en") or g["fecha_registro"]
    return {
        "id": str(g["id"]),
        "usuario_id": str(g["usuario_id"]) if g.get("usuario_id") else None,
        "op_type": op_type,
        "version": version or g.get("version") or 1,
        "version_timestamp": ts.astimezone(config.TZ).isoformat(),
        "schema_version": SCHEMA_VERSION_EVENTO,
        "fecha_registro": g["fecha_registro"].astimezone(config.TZ).isoformat(),
        "fecha_gasto": g["fecha_gasto"].isoformat(),
        "categoria": g["categoria"],
        "concepto": g["concepto"],
        "tipo_gasto": g["tipo_gasto"],
        "metodo_pago": g["metodo_pago"],
        "entidad_financiera": g["entidad_financiera"],
        "moneda": g["moneda"],
        "cantidad": float(g["cantidad"]),
        "monto_total": float(g["monto_total"]),
        "monto_propio": float(g["monto_propio"]) if g.get("monto_propio") is not None else None,
        "es_compartido": g["es_compartido"],
        "liquidado": bool(g.get("liquidado")),
    }


def _encolar(conn, g: dict, op_type: str, version: int | None = None, cuando: datetime | None = None) -> None:
    ev = evento(g, op_type, version, cuando)
    conn.execute(
        "INSERT INTO eventos_fabric (gasto_id, op_type, version, payload) VALUES (%s, %s, %s, %s)",
        (g["id"], op_type, ev["version"], Jsonb(ev)),
    )


# ---------- Escrituras (gasto + evento en la misma transacción) ----------
CAMPOS = ("fecha_gasto", "categoria", "concepto", "tipo_gasto", "metodo_pago", "entidad_financiera",
          "moneda", "cantidad", "monto_total", "es_compartido", "monto_propio")


class IdAjeno(Exception):
    """El id del gasto ya existe y pertenece a otro usuario."""


def crear_gasto(uid, gasto: dict) -> tuple[dict, bool]:
    """Idempotente por id (la cola offline puede reintentar). Devuelve (fila, creado)."""
    cols = ("id", "usuario_id", "fecha_registro", "actualizado_en") + CAMPOS
    sql = (f"INSERT INTO gastos ({', '.join(cols)}) VALUES ({', '.join(f'%({c})s' for c in cols)}) "
           "ON CONFLICT (id) DO NOTHING RETURNING *")
    with conexion(uid) as conn:
        with conn.transaction():
            fila = conn.execute(sql, gasto | {"usuario_id": uid, "actualizado_en": gasto["fecha_registro"]}).fetchone()
            if fila is None:
                existente = obtener(conn, uid, gasto["id"])
                if existente is None:
                    raise IdAjeno()
                return existente, False
            _encolar(conn, fila, "INSERT")
        return fila, True


def actualizar_gasto(uid, gasto_id, datos: dict) -> dict | None:
    sets = ", ".join(f"{c} = %({c})s" for c in CAMPOS)
    sql = (f"UPDATE gastos SET {sets}, version = version + 1, actualizado_en = now() "
           "WHERE id = %(id)s AND usuario_id = %(uid)s RETURNING *")
    with conexion(uid) as conn:
        with conn.transaction():
            fila = conn.execute(sql, datos | {"id": gasto_id, "uid": uid}).fetchone()
            if fila:
                _encolar(conn, fila, "UPDATE")
        return fila


def marcar_liquidado(uid, gasto_id, liquidado: bool) -> dict | None:
    with conexion(uid) as conn:
        with conn.transaction():
            fila = conn.execute(
                "UPDATE gastos SET liquidado = %s, version = version + 1, actualizado_en = now() "
                "WHERE id = %s AND usuario_id = %s AND es_compartido RETURNING *",
                (liquidado, gasto_id, uid)).fetchone()
            if fila:
                _encolar(conn, fila, "UPDATE")
        return fila


def eliminar_gasto(uid, gasto_id) -> bool:
    with conexion(uid) as conn:
        with conn.transaction():
            fila = conn.execute("DELETE FROM gastos WHERE id = %s AND usuario_id = %s RETURNING *",
                                (gasto_id, uid)).fetchone()
            if fila:
                _encolar(conn, fila, "DELETE", version=fila["version"] + 1, cuando=datetime.now(config.TZ))
        return fila is not None


# ---------- Lecturas ----------
def obtener(conn, uid, gasto_id) -> dict | None:
    return conn.execute("SELECT * FROM gastos WHERE id = %s AND usuario_id = %s", (gasto_id, uid)).fetchone()


def fabric_pendiente(gasto_id) -> bool:
    with conexion() as conn:
        return conn.execute(
            "SELECT EXISTS (SELECT 1 FROM eventos_fabric WHERE gasto_id = %s AND enviado_en IS NULL) AS p",
            (gasto_id,)).fetchone()["p"]


def listar_gastos(uid, limite: int = 50) -> list[dict]:
    with conexion(uid) as conn:
        return conn.execute(
            """SELECT g.*, EXISTS (SELECT 1 FROM eventos_fabric e
                                   WHERE e.gasto_id = g.id AND e.enviado_en IS NULL) AS fabric_pendiente
               FROM gastos g WHERE g.usuario_id = %s
               ORDER BY fecha_gasto DESC, fecha_registro DESC LIMIT %s""", (uid, limite)
        ).fetchall()


def kpis_mes(uid) -> list[dict]:
    """KPIs exactos del mes en curso (America/Lima), sin depender de cuántos gastos haya."""
    with conexion(uid) as conn:
        return conn.execute(f"""
            SELECT moneda,
                   COUNT(*)                                                              AS n,
                   COALESCE(SUM({REAL}), 0)::float                                       AS total,
                   COALESCE(SUM({REAL}) FILTER (WHERE tipo_gasto = 'Variable Hormiga'), 0)::float AS hormiga,
                   COALESCE(SUM(monto_total - {REAL})
                            FILTER (WHERE es_compartido AND NOT liquidado), 0)::float    AS por_cobrar
            FROM gastos
            WHERE usuario_id = %s AND date_trunc('month', fecha_gasto) = {MES_LIMA}
            GROUP BY moneda""", (uid,)).fetchall()


def por_cobrar(uid) -> list[dict]:
    with conexion(uid) as conn:
        return conn.execute(f"""
            SELECT *, (monto_total - {REAL})::float AS pendiente
            FROM gastos
            WHERE usuario_id = %s AND es_compartido AND monto_total > {REAL}
            ORDER BY liquidado, fecha_gasto DESC
            LIMIT 100""", (uid,)).fetchall()


def resumen(uid, dias: int) -> dict:
    """Agregados del período (monto real = parte propia) para el panel y para la IA."""
    filtro = "usuario_id = %(uid)s AND fecha_gasto >= (now() AT TIME ZONE 'America/Lima')::date - %(dias)s::int"
    p = {"dias": dias, "uid": uid}

    with conexion(uid) as conn:
        def q(sql):
            return conn.execute(sql, p).fetchall()

        def agrupar(col):
            return q(f"""
                SELECT {col} AS clave, moneda, COUNT(*) AS n, SUM({REAL})::float AS total
                FROM gastos WHERE {filtro} GROUP BY 1, 2 ORDER BY total DESC""")

        totales = q(f"""
            SELECT moneda, COUNT(*) AS n, SUM({REAL})::float AS total,
                   SUM(CASE WHEN es_compartido THEN monto_total ELSE 0 END)::float AS compartido,
                   SUM(CASE WHEN es_compartido AND NOT liquidado THEN monto_total - {REAL} ELSE 0 END)::float AS por_cobrar
            FROM gastos WHERE {filtro} GROUP BY moneda""")
        por_mes = q(f"""
            SELECT to_char(fecha_gasto, 'YYYY-MM') AS mes, moneda, SUM({REAL})::float AS total
            FROM gastos WHERE {filtro} GROUP BY 1, 2 ORDER BY 1""")
        top_hormiga = q(f"""
            SELECT lower(concepto) AS concepto, COUNT(*) AS veces, SUM({REAL})::float AS total
            FROM gastos WHERE {filtro} AND tipo_gasto = 'Variable Hormiga' AND moneda = 'PEN'
            GROUP BY 1 ORDER BY total DESC LIMIT 8""")

        return {
            "dias": dias,
            "totales": totales,
            "por_categoria": agrupar("categoria"),
            "por_tipo": agrupar("tipo_gasto"),
            "por_metodo": agrupar("metodo_pago"),
            "por_mes": por_mes,
            "top_hormiga": top_hormiga,
        }
