import { useEffect, useState } from "react";
import { cola } from "./cola.js";
import { api, fmt } from "./lib.js";
import Perfil from "./Perfil.jsx";

/** "Mi cuenta": perfil, plan (demo sin pasarela de pago), uso de IA y eliminación de la cuenta. */
export default function Cuenta({ user, onCambio, onAviso }) {
  const perfil = user.perfil;
  const [planes, setPlanes] = useState(null);
  const [cambiando, setCambiando] = useState("");
  const [confirmar, setConfirmar] = useState(false);

  useEffect(() => { api("/api/planes").then(setPlanes).catch(() => setPlanes([])); }, []);

  if (!perfil) return <p className="alert warn">Necesitas conexión para ver tu cuenta.</p>;
  const plan = perfil.plan;

  const elegirPlan = async (plan_id) => {
    setCambiando(plan_id);
    try {
      await api("/api/suscripcion", { method: "POST", body: JSON.stringify({ plan_id }) });
      onAviso({ tipo: "ok", texto: "Plan actualizado (demo: no se hizo ningún cobro)" });
      await onCambio();
    } catch (e) {
      onAviso({ tipo: "error", texto: e.message });
    } finally {
      setCambiando("");
    }
  };

  const borrarCuenta = async () => {
    try {
      await api("/api/cuenta", { method: "DELETE" });
      await cola.vaciar(user.usuario_id).catch(() => {});
      location.href = "/";
    } catch (e) {
      onAviso({ tipo: "error", texto: e.message });
    }
  };

  return (
    <div className="cuenta">
      <section>
        <h3>Tu plan</h3>
        <p className="muted small">
          Usaste la IA {plan.uso_ia_mes} {plan.limite_ia_mes == null ? "veces este mes (sin límite)" : `de ${plan.limite_ia_mes} veces este mes`}.
        </p>
        {plan.limite_ia_mes != null && (
          <div className="barra-mini ancha" aria-hidden="true">
            <span style={{ width: `${Math.min(100, (plan.uso_ia_mes / Math.max(plan.limite_ia_mes, 1)) * 100)}%` }} />
          </div>
        )}
        <ul className="planes">
          {(planes || []).map((p) => (
            <li key={p.plan_id} className={p.plan_id === plan.plan_id ? "on" : ""}>
              <span>
                <strong>{p.nombre}</strong>
                <span className="muted small">{p.descripcion}</span>
              </span>
              <span className="plan-precio">
                <strong>{p.precio_mensual ? fmt(p.precio_mensual, p.moneda) : "Gratis"}</strong>
                {p.plan_id === plan.plan_id
                  ? <span className="tag ok">Actual</span>
                  : <button className="btn ghost small" disabled={!!cambiando} onClick={() => elegirPlan(p.plan_id)}>
                      {cambiando === p.plan_id ? "…" : "Elegir"}
                    </button>}
              </span>
            </li>
          ))}
        </ul>
        <p className="muted small">Versión de demostración: los planes no tienen pasarela de pago ni se cobra nada.</p>
      </section>

      <section>
        <h3>Tus datos</h3>
        <p className="muted small">{user.email}</p>
        <Perfil inicial={perfil} textoBoton="Guardar cambios"
          onGuardado={async () => { onAviso({ tipo: "ok", texto: "Datos guardados" }); await onCambio(); }} />
      </section>

      <section>
        <h3>Eliminar cuenta</h3>
        {!confirmar
          ? <button className="btn ghost block peligro" onClick={() => setConfirmar(true)}>Eliminar mi cuenta y mis gastos</button>
          : (
            <div className="alert">
              <p>Se borran tu perfil y todos tus gastos. No se puede deshacer.</p>
              <div className="acciones">
                <button className="btn ghost small" onClick={() => setConfirmar(false)}>Cancelar</button>
                <button className="btn primary small peligro-solido" onClick={borrarCuenta}>Sí, eliminar</button>
              </div>
            </div>
          )}
      </section>
    </div>
  );
}
