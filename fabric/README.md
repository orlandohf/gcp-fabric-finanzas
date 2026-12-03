# Microsoft Fabric — Mis Gastos (TEST y PRD)

Capacidad: **Fabric Trial** (los IDs reales viven fuera del repositorio)

## Flujo de datos
```
Cloud Run (outbox) ──Kafka──▶ Eventstream es_finanzas_gcp ──(ProcessedIngestion, streaming)──▶ Eventhouse eh_finanzas
                                                              ├─ Bronze  raw_gastos            (01_bronze.kql)
                                                              ├─ Silver  gastos_silver         (02_silver.kql, update policy)
                                                              └─ Gold    gastos_ultima_version + fn_*   (03_gold.kql)
                                                                          └─ OneLake availability → Lakehouse (Delta) → Power BI Direct Lake
```

## Entornos
| | TEST | PRD |
|---|---|---|
| Workspace | `<workspace-test>` | `<workspace-prd>` |
| Eventhouse / KQL DB | `eh_finanzas` · `https://<cluster>.kusto.fabric.microsoft.com` | `eh_finanzas` · `https://<cluster>.kusto.fabric.microsoft.com` |
| Eventstream | `es_finanzas_gcp` (fuente Custom Endpoint `cloudrun-gastos`) | `es_finanzas_gcp` (clonado de TEST vía API) |
| ¿Quién envía datos? | Eventos sintéticos / pruebas manuales | Cloud Run producción (`FABRIC_ENTORNO=prd`) |
| ¿Quién cambia los ítems? | Tú, en el portal | **Solo** el pipeline (CI/CD) |

## Lecciones aprendidas (no repetir)
- El destino Eventhouse del Eventstream crea `raw_gastos` con **fechas como `string`** y columnas de sistema
  (`EventProcessedUtcTime`, `PartitionId`, `EventEnqueuedUtcTime`). Bronze se respeta tal cual; Silver tipa.
- `raw_gastos` recibe **ingesta en streaming** → la **update policy no puede hacer `join`/`lookup` a otras tablas ni usar
  `ingestion_time()`** (falla con un genérico `Request is invalid`). Por eso Silver usa `now()` y la conversión USD→PEN
  vive en Gold (`fn_gastos_actuales`).
- En KQL el literal `1` es `long`: castear con `toint()` cuando la columna destino es `int` (la update policy exige esquema exacto).
- `.create-or-alter materialized-view ... backfill` falla si la vista ya existe → usar `.create ifnotexists`.
- Consultar la vista materializada **por nombre** (no `materialized_view()`) para incluir el delta aún no materializado.

## Ejecutar los scripts KQL
Orden: `01_bronze.kql` → `02_silver.kql` → `03_gold.kql` → `99_verificacion.kql`. Todos son **idempotentes**
(verificado re-ejecutándolos completos en TEST y PRD). Cada comando de control empieza con `.` y se envía por separado
a `POST {queryUri}/v1/rest/mgmt` con un token de `https://kusto.kusto.windows.net`.

## Desplegar los scripts KQL (sin service principal)
```powershell
# 1. Copiar fabric/entornos.local.json.example a fabric/entornos.local.json y completar los queryUri (no se versiona)
# 2. Con az login en el tenant de Fabric:
powershell -ExecutionPolicy Bypass -File fabricscriptsdesplegar_kql.ps1 -Entorno test
powershell -ExecutionPolicy Bypass -File fabricscriptsdesplegar_kql.ps1 -Entorno prd     # pide confirmar escribiendo PRD
powershell -ExecutionPolicy Bypass -File fabricscriptsdesplegar_kql.ps1 -Entorno prd -SoloVerificar
```
El script separa cada `.kql` en comandos de control, los envía en orden a `/v1/rest/mgmt` y termina con una verificación
(Bronze, Silver y gastos vigentes).

## Promoción TEST → PRD en el portal (sin service principal)
1. **Git integration** en `<workspace-test>`: *Configuración del área de trabajo › Integración de Git › GitHub* (con un
   token personal de GitHub de alcance *Contents: read/write* sobre este repo), rama `fabric-dev`, carpeta `fabric/workspace`.
   Cada cambio hecho en el portal se guarda con *Control de código fuente › Confirmar*.
2. **Deployment pipeline** con dos etapas: *Test* = `<workspace-test>`, *Production* = `<workspace-prd>`.
   Promover con **implementación selectiva**: solo la base KQL / Eventhouse. **No** promover el Eventstream: su destino
   apunta al Eventhouse de su propio entorno y su Custom Endpoint tiene otra cadena de conexión.

## CI/CD automático (futuro, requiere service principal)
Requiere un **service principal** de Entra ID con rol en ambos workspaces y el tenant setting
"Service principals can use Fabric APIs". Con eso, GitHub Actions:
1. en PR: valida los `.kql` contra TEST;
2. en merge a `main`: aplica `fabric/kql/0*.kql` en TEST y, tras **aprobación manual** (environment `fabric-prd`), en PRD;
   y despliega los ítems (Eventstream, etc.) con `fabric-cicd` + `parameter.yml` para los IDs por entorno.

## Multiusuario (contrato v3) y `dim_usuario`

Desde 2026-12-02 cada evento trae `usuario_id` (seudónimo). Pasos en TEST y luego en PRD:

1. Vuelve a correr `01_bronze.kql`, `02_silver.kql` y `03_gold.kql` (son idempotentes). Agregan la columna `usuario_id`
   en Bronze y Silver (al final, en el mismo orden que la *update policy*), la tabla `dim_usuario` y las funciones
   `fn_gastos_actuales_v3()` y `fn_gasto_por_segmento(segmento, dias)`.
2. Si el destino Eventhouse del Eventstream tiene un esquema fijo, edítalo para que incluya `usuario_id`. Sin eso el
   campo se descarta (no falla, pero llega vacío).
3. `dim_usuario` se carga por lote desde `gs://<proyecto>-finanzas-export/dim_usuario/v_dim_usuario.csv`, que Cloud
   Scheduler reemplaza cada día a las 06:30 (Lima). El CSV **no tiene encabezado**; las columnas siguen el orden de la
   tabla. Opciones: shortcut de OneLake a GCS + notebook que hace `overwrite`, o un pipeline con *Copy*.
4. La vista materializada `gastos_ultima_version` sigue con el esquema v2 (`arg_max(*)` fija las columnas al crearse).
   Para análisis por usuario usa `fn_gastos_actuales_v3()`. Recrearla con `usuario_id` es un ejercicio de P6.

Ejemplo: `fn_gasto_por_segmento("rango_edad", 30)`.
