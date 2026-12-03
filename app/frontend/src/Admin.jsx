import { useEffect, useState } from "react";
import { api, fmt } from "./lib.js";

const SEGMENTOS = [
  ["por_rango_edad", "Rango de edad"],
  ["por_sexo", "Sexo"],
  ["por_departamento", "Departamento"],
  ["por_plan", "Plan"],
  ["por_canal", "Canal de adquisición"],
];

/** Panel del administrador: usuarios y gasto por segmento (agregados, sin datos personales). */
export default function Admin() {
  const [m, setM] = useState(null);
  const [error, setError] = useState("");
  const [seg, setSeg] = useState("por_rango_edad");

  useEffect(() => { api("/api/admin/metricas").then(setM).catch((e) => setError(e.message)); }, []);

  if (error) return <p className="alert warn">{error}</p>;
  if (!m) return <div className="card"><span className="skeleton linea" /><span className="skeleton linea corta mt" /></div>;

  const filas = m[seg];
  const maxUsuarios = Math.max(1, ...filas.map((f) => f.usuarios));
  const mrr = m.ingreso_mensual_demo.reduce((s, r) => s + (r.mrr || 0), 0);

  return (
    <>
      <section className="card">
        <h2>Usuarios</h2>
        <div className="stats">
          <div><span className="muted small">Total</span><strong>{m.totales.usuarios}</strong></div>
          <div><span className="muted small">Nuevos (30 d)</span><strong>{m.totales.nuevos_30d}</strong></div>
          <div><span className="muted small">Activos (7 d)</span><strong>{m.totales.activos_7d}</strong></div>
        </div>
      </section>

      <section className="card">
        <h2>Por segmento</h2>
        <select value={seg} onChange={(e) => setSeg(e.target.value)} aria-label="Segmento">
          {SEGMENTOS.map(([k, t]) => <option key={k} value={k}>{t}</option>)}
        </select>
        <table className="tabla mt">
          <thead><tr><th>{SEGMENTOS.find(([k]) => k === seg)[1]}</th><th>Usuarios</th><th>Gasto 30 d</th><th>Promedio</th></tr></thead>
          <tbody>
            {filas.map((f) => (
              <tr key={f.clave}>
                <td>
                  {f.clave}
                  <div className="barra-mini" aria-hidden="true"><span style={{ width: `${(f.usuarios / maxUsuarios) * 100}%` }} /></div>
                </td>
                <td>{f.usuarios}</td>
                <td>{fmt(f.gasto_30d)}</td>
                <td>{fmt(f.gasto_promedio_30d)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <p className="muted small mt">Gasto real en soles de los últimos 30 días.</p>
      </section>

      <section className="card">
        <h2>Planes (demo)</h2>
        <table className="tabla">
          <thead><tr><th>Plan</th><th>Suscripciones</th><th>Ingreso mensual</th></tr></thead>
          <tbody>
            {m.ingreso_mensual_demo.map((r) => (
              <tr key={r.plan}><td>{r.plan}</td><td>{r.suscripciones}</td><td>{fmt(r.mrr)}</td></tr>
            ))}
          </tbody>
          <tfoot><tr><td>Total</td><td /><td>{fmt(mrr)}</td></tr></tfoot>
        </table>
        <p className="muted small mt">
          IA en 30 días: {m.uso_ia_30d.map((u) => `${u.tipo} ${u.usos} usos (${u.usuarios} usuarios)`).join(" · ") || "sin uso"}
        </p>
      </section>
    </>
  );
}
