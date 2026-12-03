# Exportación diaria de la dimensión usuario (vista v_dim_usuario, sin correo ni año exacto) a GCS.
# Fabric la lee por lote (shortcut de OneLake a GCS o pipeline) y la cruza con los eventos por usuario_id.
# Un solo archivo que se reemplaza cada día: la dimensión es SCD1 (estado actual).
resource "google_storage_bucket" "export" {
  name                        = "${var.project_id}-finanzas-export"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Las versiones reemplazadas se guardan 30 días (sirve para comparar cargas o volver atrás)
  versioning {
    enabled = true
  }
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }

  labels     = { app = "finanzas" }
  depends_on = [google_project_service.apis]
}

# La exportación la escribe la cuenta de servicio de la instancia de Cloud SQL
resource "google_storage_bucket_iam_member" "export_sql_writer" {
  bucket = google_storage_bucket.export.name
  role   = "roles/storage.objectAdmin" # crear y reemplazar el archivo diario
  member = "serviceAccount:${google_sql_database_instance.pg.service_account_email_address}"
}

resource "google_cloud_scheduler_job" "export_dim_usuario" {
  name        = "cloudsql-export-dim-usuario"
  description = "Exporta v_dim_usuario de finanzas_db a GCS (CSV) para Fabric"
  region      = var.region
  schedule    = var.export_dim_cron
  time_zone   = var.schedule_timezone

  attempt_deadline = "60s"
  retry_config {
    retry_count = 2
  }

  http_target {
    http_method = "POST"
    uri         = "${local.sql_instance_api}/export"
    headers     = { "Content-Type" = "application/json" }
    body = base64encode(jsonencode({
      exportContext = {
        fileType  = "CSV"
        uri       = "gs://${google_storage_bucket.export.name}/dim_usuario/v_dim_usuario.csv"
        databases = [var.db_name]
        csvExportOptions = {
          # Orden de columnas = tabla dim_usuario del Eventhouse (el CSV de PostgreSQL no lleva encabezado)
          selectQuery = "SELECT usuario_id, rango_edad, sexo, pais, departamento, plan_id, plan, campana_id, canal, fecha_alta, ultimo_acceso_en FROM v_dim_usuario"
        }
      }
    }))

    oauth_token {
      service_account_email = google_service_account.sql_scheduler.email # roles/cloudsql.editor incluye export
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_project_iam_member.sql_scheduler_editor, google_storage_bucket_iam_member.export_sql_writer]
}
