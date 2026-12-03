import { useState } from "react";
import { api } from "./lib.js";

export const DEPARTAMENTOS = [
  "Amazonas", "Áncash", "Apurímac", "Arequipa", "Ayacucho", "Cajamarca", "Callao", "Cusco", "Huancavelica",
  "Huánuco", "Ica", "Junín", "La Libertad", "Lambayeque", "Lima", "Loreto", "Madre de Dios", "Moquegua",
  "Pasco", "Piura", "Puno", "San Martín", "Tacna", "Tumbes", "Ucayali", "Fuera del Perú",
];
const SEXOS = ["Femenino", "Masculino", "Otro", "Prefiero no decir"];
const ANIO = new Date().getFullYear();

/** Formulario de perfil: se usa en el registro (primera vez) y en "Mi cuenta". */
export default function Perfil({ inicial = {}, nombreSugerido = "", textoBoton = "Guardar", onGuardado }) {
  const [f, setF] = useState({
    nombre: inicial.nombre || nombreSugerido || "",
    anio_nacimiento: inicial.anio_nacimiento || "",
    sexo: inicial.sexo || "",
    departamento: inicial.departamento || "",
    ciudad: inicial.ciudad || "",
    acepta_terminos: !!inicial.perfil_completo,
  });
  const [error, setError] = useState("");
  const [enviando, setEnviando] = useState(false);
  const set = (k) => (e) => setF((v) => ({ ...v, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value }));

  const validar = () => {
    const anio = Number(f.anio_nacimiento);
    if (!f.nombre.trim()) return "Escribe tu nombre.";
    if (!anio || anio < 1920 || anio > ANIO - 13) return "Revisa tu año de nacimiento (debes tener al menos 13 años).";
    if (!f.sexo) return "Elige una opción en sexo (puedes elegir \"Prefiero no decir\").";
    if (!f.departamento) return "Elige dónde vives.";
    if (!f.acepta_terminos) return "Debes aceptar el uso de tus datos para continuar.";
    return "";
  };

  const enviar = async (e) => {
    e.preventDefault();
    const problema = validar();
    if (problema) return setError(problema);
    setEnviando(true);
    setError("");
    try {
      const fuera = f.departamento === "Fuera del Perú";
      const p = await api("/api/perfil", {
        method: "PUT",
        body: JSON.stringify({ ...f, nombre: f.nombre.trim(), anio_nacimiento: Number(f.anio_nacimiento), pais: fuera ? "ZZ" : "PE" }),
      });
      onGuardado?.(p);
    } catch (err) {
      setError(err.status === undefined || err.status === 503 ? "Necesitas conexión para guardar tu perfil." : err.message);
    } finally {
      setEnviando(false);
    }
  };

  return (
    <form className="form-perfil" onSubmit={enviar} noValidate>
      <label className="campo">Nombre
        <input maxLength={80} value={f.nombre} onChange={set("nombre")} autoComplete="given-name" />
      </label>
      <label className="campo">Año de nacimiento
        <input type="number" inputMode="numeric" min={1920} max={ANIO - 13} value={f.anio_nacimiento}
          onChange={set("anio_nacimiento")} placeholder={`Ej. ${ANIO - 28}`} autoComplete="bday-year" />
      </label>
      <fieldset className="campo">
        <legend>Sexo</legend>
        <div className="segmentado sexos" role="group">
          {SEXOS.map((s) => (
            <button type="button" key={s} className={f.sexo === s ? "on" : ""} aria-pressed={f.sexo === s}
              onClick={() => setF((v) => ({ ...v, sexo: s }))}>{s === "Prefiero no decir" ? "No decir" : s}</button>
          ))}
        </div>
      </fieldset>
      <label className="campo">¿Dónde vives?
        <select value={f.departamento} onChange={set("departamento")}>
          <option value="">Elige tu departamento</option>
          {DEPARTAMENTOS.map((d) => <option key={d}>{d}</option>)}
        </select>
      </label>
      <label className="campo">Distrito o ciudad <span className="muted small">(opcional)</span>
        <input maxLength={60} value={f.ciudad} onChange={set("ciudad")} autoComplete="address-level2" />
      </label>
      <label className="check-fila">
        <input type="checkbox" checked={f.acepta_terminos} onChange={set("acepta_terminos")} />
        <span>
          Acepto que Mis Gastos guarde estos datos. Tu edad, sexo y ubicación solo se usan en estadísticas agregadas;
          a la analítica llega un identificador anónimo, nunca tu correo. Puedes borrar tu cuenta cuando quieras.
        </span>
      </label>
      {error && <p className="alert" role="alert">{error}</p>}
      <button className="btn primary block" disabled={enviando}>{enviando ? "Guardando…" : textoBoton}</button>
    </form>
  );
}
