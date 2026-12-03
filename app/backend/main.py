import base64
import binascii
import logging
import os
import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.sessions import SessionMiddleware

import config
import db
import ia
import outbox

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

app = FastAPI(title="Finanzas personales", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SESSION_SECRET,
    https_only=config.COOKIE_SECURE,
    same_site="lax",
    max_age=60 * 60 * 24 * 30,
)

oauth = OAuth()
oauth.register(
    name="google",
    client_id=config.GOOGLE_OAUTH_CLIENT_ID,
    client_secret=config.GOOGLE_OAUTH_CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)


# ---------- Errores ----------
@app.exception_handler(db.BaseDeDatosNoDisponible)
def _bd_no_disponible(_req, _exc):
    return JSONResponse(
        status_code=503,
        content={"detail": "La base de datos no está disponible en este momento. Intenta en unos minutos.",
                 "codigo": "bd_descanso"},
    )


@app.exception_handler(ia.ErrorIA)
def _error_ia(_req, _exc):
    return JSONResponse(status_code=502, content={"detail": "La IA no pudo procesar la solicitud. Intenta de nuevo."})


@app.exception_handler(db.IdAjeno)
def _id_ajeno(_req, _exc):
    return JSONResponse(status_code=409, content={"detail": "Ese id de gasto ya está en uso."})


# ---------- Auth ----------
def usuario_actual(request: Request) -> dict:
    """Sesión con usuario_id (multiusuario). Las sesiones antiguas sin usuario_id deben volver a entrar."""
    user = request.session.get("user")
    if not user or not user.get("usuario_id"):
        raise HTTPException(status_code=401, detail="No autenticado")
    return user


def admin_actual(user: Annotated[dict, Depends(usuario_actual)]) -> dict:
    if user.get("rol") != "admin":
        raise HTTPException(status_code=403, detail="Solo para administradores")
    return user


Usuario = Annotated[dict, Depends(usuario_actual)]
Admin = Annotated[dict, Depends(admin_actual)]


def uid(user: dict) -> uuid.UUID:
    return uuid.UUID(user["usuario_id"])


@app.get("/auth/login")
async def login(request: Request):
    if not config.configurado(config.GOOGLE_OAUTH_CLIENT_ID):
        raise HTTPException(503, "OAuth aún no configurado")
    # Campaña de adquisición (?campana= o ?utm_campaign=), se guarda al crear el usuario
    campana = request.query_params.get("campana") or request.query_params.get("utm_campaign")
    if campana:
        request.session["campana"] = campana[:60]
    redirect_uri = request.url_for("auth_callback")
    return await oauth.google.authorize_redirect(request, str(redirect_uri), prompt="select_account")


@app.get("/auth/callback", name="auth_callback")
async def auth_callback(request: Request):
    try:
        token = await oauth.google.authorize_access_token(request)
    except OAuthError as e:
        log.warning("OAuth error: %s", e)
        return RedirectResponse("/?error=oauth")
    info = token.get("userinfo") or {}
    email = (info.get("email") or "").lower()
    if not info.get("email_verified") or not email:
        request.session.clear()
        return RedirectResponse("/?error=denegado")
    try:
        u = db.registrar_acceso(email, info.get("name", ""), request.session.pop("campana", None),
                                permitir_nuevos=config.REGISTRO_ABIERTO)
    except db.BaseDeDatosNoDisponible:
        return RedirectResponse("/?error=bd")
    if u is None:
        log.warning("Registro cerrado: acceso denegado a una cuenta nueva")
        request.session.clear()
        return RedirectResponse("/?error=denegado")
    request.session["user"] = {"usuario_id": str(u["usuario_id"]), "email": email, "rol": u["rol"],
                               "nombre": u["nombre"] or info.get("name", ""), "foto": info.get("picture", "")}
    return RedirectResponse("/")


@app.get("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")


# ---------- Modelos ----------
class GastoIn(BaseModel):
    id: uuid.UUID | None = Field(default=None, description="Generado por el cliente (idempotencia de la cola offline)")
    fecha_gasto: date
    categoria: str = Field(min_length=1, max_length=60)
    concepto: str = Field(min_length=1, max_length=200)
    tipo_gasto: Literal["Fijo", "Variable Necesario", "Variable Hormiga"]
    metodo_pago: Literal["TC", "TD", "Yape-Plin", "Efectivo"]
    entidad_financiera: str = Field(default="", max_length=60)
    moneda: Literal["PEN", "USD"]
    cantidad: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    monto_total: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    es_compartido: bool = False
    monto_propio: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2,
                                         description="Parte que pagué yo (solo si es compartido)")

    @model_validator(mode="after")
    def _validar_split(self):
        if not self.es_compartido:
            self.monto_propio = None
        elif self.monto_propio is None:
            self.monto_propio = (self.monto_total / 2).quantize(Decimal("0.01"), ROUND_HALF_UP)
        elif self.monto_propio > self.monto_total:
            raise ValueError("Tu parte no puede ser mayor que el monto total")
        return self


ANIO_ACTUAL = date.today().year


class PerfilIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    anio_nacimiento: int = Field(ge=1920, le=ANIO_ACTUAL - 13, description="Edad mínima 13 años")
    sexo: Literal["Femenino", "Masculino", "Otro", "Prefiero no decir"]
    pais: str = Field(default="PE", min_length=2, max_length=2)
    departamento: str = Field(min_length=1, max_length=40)
    ciudad: str = Field(default="", max_length=60)
    acepta_terminos: bool


class PlanIn(BaseModel):
    plan_id: str = Field(min_length=1, max_length=20)


class LiquidarIn(BaseModel):
    liquidado: bool = True


def _salida(g: dict, pendiente: bool) -> dict:
    """Vista pública del gasto (sin metadatos del contrato de eventos)."""
    datos = db.evento(g, "INSERT")
    for interno in ("op_type", "schema_version"):
        datos.pop(interno)
    return datos | {"fabric_pendiente": pendiente}


def _campos(gasto: GastoIn) -> dict:
    return gasto.model_dump(exclude={"id"})


# ---------- API ----------
@app.get("/api/health")  # /healthz está reservado por el frontend de Cloud Run
def health():
    return {"ok": True}


def _perfil_publico(p: dict) -> dict:
    completo = all(p.get(c) for c in ("anio_nacimiento", "sexo", "departamento", "acepta_terminos_en"))
    return {
        "nombre": p["nombre"], "anio_nacimiento": p["anio_nacimiento"], "sexo": p["sexo"], "pais": p["pais"],
        "departamento": p["departamento"], "ciudad": p["ciudad"] or "", "rol": p["rol"],
        "plan": {"plan_id": p["plan_id"], "nombre": p["plan_nombre"], "precio_mensual": float(p["precio_mensual"]),
                 "limite_ia_mes": p["limite_ia_mes"], "uso_ia_mes": p["uso_ia_mes"]},
        "campana_id": p["campana_id"], "creado_en": p["creado_en"].isoformat(),
        "perfil_completo": completo,
    }


@app.get("/api/me")
def me(user: Usuario, request: Request):
    """Sesión + perfil. Si la BD no responde se devuelve solo la sesión (la app sigue en modo offline)."""
    try:
        p = db.perfil(uid(user))
    except db.BaseDeDatosNoDisponible:
        return user | {"bd_disponible": False}
    if p is None:  # cuenta eliminada
        request.session.clear()
        raise HTTPException(401, "No autenticado")
    return user | {"bd_disponible": True, "perfil": _perfil_publico(p)}


@app.put("/api/perfil")
def guardar_perfil(datos: PerfilIn, user: Usuario, request: Request):
    if not datos.acepta_terminos:
        raise HTTPException(422, "Debes aceptar los términos y la política de privacidad")
    valores = datos.model_dump(exclude={"acepta_terminos"}) | {"pais": datos.pais.upper()}
    p = db.actualizar_perfil(uid(user), valores, acepta_terminos=True)
    if p is None:
        raise HTTPException(404, "Usuario no encontrado")
    request.session["user"] = user | {"nombre": p["nombre"]}
    return _perfil_publico(p)


@app.get("/api/planes")
def listar_planes(user: Usuario):
    return db.planes()


@app.post("/api/suscripcion")
def cambiar_plan(body: PlanIn, user: Usuario):
    """Demo sin pasarela de pago: el cambio es inmediato y queda en el historial de suscripciones."""
    if not db.cambiar_plan(uid(user), body.plan_id):
        raise HTTPException(404, "Plan no encontrado")
    return _perfil_publico(db.perfil(uid(user)))


@app.delete("/api/cuenta", status_code=204)
def eliminar_cuenta(user: Usuario, request: Request):
    db.eliminar_cuenta(uid(user))
    request.session.clear()
    outbox.publicar_pendientes()


@app.get("/api/admin/metricas")
def metricas(admin: Admin):
    return db.metricas_admin()


@app.get("/api/gastos")
def listar(user: Usuario, tareas: BackgroundTasks):
    filas = db.listar_gastos(uid(user))
    if any(g["fabric_pendiente"] for g in filas):
        tareas.add_task(outbox.publicar_en_segundo_plano)  # auto-retry
    return [_salida(g, g["fabric_pendiente"]) for g in filas]


@app.post("/api/gastos", status_code=201)
def crear(gasto: GastoIn, user: Usuario):
    registro = _campos(gasto) | {"id": gasto.id or uuid.uuid4(), "fecha_registro": datetime.now(config.TZ)}
    fila, _creado = db.crear_gasto(uid(user), registro)   # (a) PostgreSQL + evento en outbox (misma transacción)
    outbox.publicar_pendientes()               # (b) Fabric, incluye reintento de pendientes viejos
    return _salida(fila, db.fabric_pendiente(fila["id"]))


@app.put("/api/gastos/{gasto_id}")
def editar(gasto_id: uuid.UUID, gasto: GastoIn, user: Usuario):
    fila = db.actualizar_gasto(uid(user), gasto_id, _campos(gasto))
    if not fila:
        raise HTTPException(404, "Gasto no encontrado")
    outbox.publicar_pendientes()
    return _salida(fila, db.fabric_pendiente(gasto_id))


@app.delete("/api/gastos/{gasto_id}", status_code=204)
def eliminar(gasto_id: uuid.UUID, user: Usuario):
    if not db.eliminar_gasto(uid(user), gasto_id):
        raise HTTPException(404, "Gasto no encontrado")
    outbox.publicar_pendientes()


@app.get("/api/kpis/mes")
def kpis_mes(user: Usuario):
    vacio = {"n": 0, "total": 0.0, "hormiga": 0.0, "por_cobrar": 0.0}
    por_moneda = {k["moneda"]: k for k in db.kpis_mes(uid(user))}
    return {m: por_moneda.get(m, vacio | {"moneda": m}) for m in ("PEN", "USD")}


@app.get("/api/por-cobrar")
def listar_por_cobrar(user: Usuario):
    return [_salida(g, False) | {"pendiente": g["pendiente"]} for g in db.por_cobrar(uid(user))]


@app.post("/api/gastos/{gasto_id}/liquidar")
def liquidar(gasto_id: uuid.UUID, body: LiquidarIn, user: Usuario):
    fila = db.marcar_liquidado(uid(user), gasto_id, body.liquidado)
    if not fila:
        raise HTTPException(404, "Gasto compartido no encontrado")
    outbox.publicar_pendientes()
    return _salida(fila, db.fabric_pendiente(gasto_id))


@app.post("/api/fabric/reenviar")
def reenviar(user: Usuario):
    return outbox.publicar_pendientes()


def _consumir_ia(user: dict, tipo: str) -> None:
    if not db.consumir_ia(uid(user), tipo):
        raise HTTPException(429, "Llegaste al límite de IA de tu plan este mes. Cambia de plan en Mi cuenta.")


# ---------- IA (Gemini) ----------
MIME_PERMITIDOS = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
MAX_IMAGEN = 7 * 1024 * 1024


class ImagenIn(BaseModel):
    imagen_base64: str = Field(max_length=10_000_000)
    mime_type: str = "image/jpeg"


@app.post("/api/ia/escanear")
def escanear(img: ImagenIn, user: Usuario):
    if img.mime_type not in MIME_PERMITIDOS:
        raise HTTPException(415, "Formato de imagen no soportado")
    try:
        datos = base64.b64decode(img.imagen_base64.split(",")[-1], validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "Imagen inválida")
    if len(datos) > MAX_IMAGEN:
        raise HTTPException(413, "Imagen demasiado grande")
    _consumir_ia(user, "escanear")
    return ia.escanear(datos, img.mime_type)


@app.get("/api/resumen")
def resumen(user: Usuario, dias: int = 30):
    return db.resumen(uid(user), max(7, min(dias, 365)))


@app.post("/api/ia/consejos")
def consejos(user: Usuario, dias: int = 30):
    dias = max(7, min(dias, 365))
    datos = db.resumen(uid(user), dias)
    if not datos["totales"]:
        return {"resumen": "Aún no hay gastos en este período.", "alerta": "",
                "consejos": [{"titulo": "Empieza a registrar", "ahorro_estimado_mensual": 0,
                              "detalle": "Registra tus gastos unos días (usa el escaneo con IA para ir rápido) y vuelve a pedir el análisis."}]}
    _consumir_ia(user, "consejos")
    return ia.aconsejar(datos, dias)


# ---------- Frontend (SPA + PWA) ----------
_assets = os.path.join(config.STATIC_DIR, "assets")
if os.path.isdir(_assets):
    app.mount("/assets", StaticFiles(directory=_assets), name="assets")

# Archivos de la raíz del build (service worker, manifest, íconos) — lista blanca
_RAIZ = {"sw.js", "manifest.webmanifest", "registerSW.js", "favicon.svg", "favicon.ico",
         "pwa-64x64.png", "pwa-192x192.png", "pwa-512x512.png", "maskable-icon-512x512.png",
         "apple-touch-icon-180x180.png"}


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path in _RAIZ or path.startswith("workbox-"):
        archivo = os.path.join(config.STATIC_DIR, os.path.basename(path))
        if os.path.isfile(archivo):
            # El service worker nunca debe quedar cacheado por el navegador
            headers = {"Cache-Control": "no-cache"} if path in ("sw.js", "registerSW.js") else None
            media = "application/manifest+json" if path.endswith(".webmanifest") else None
            return FileResponse(archivo, headers=headers, media_type=media)
        raise HTTPException(404)
    if path.startswith("api/"):
        raise HTTPException(404)
    index = os.path.join(config.STATIC_DIR, "index.html")
    if os.path.isfile(index):
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return JSONResponse({"detail": "Frontend no compilado"}, status_code=404)
