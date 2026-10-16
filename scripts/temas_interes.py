#!/usr/bin/env python3
"""
Temas/cursos que los alumnos quieren explorar, según las encuestas de módulo.
Insumo CUALITATIVO para investigación de mercado y diseño de nuevos cursos
(no es remarketing: no se seleccionan nombres ni datos de contacto).

Fuentes (texto libre):
  - final      adm.EncuestaFinalRespuestas.TemasExplorar   (Q14 "¿Qué temas o cursos deseas explorar?")
  - inicial    adm.EncuestaInicialRespuestas.TemaInteres
  - intermedia adm.EncuestaIntermediaRespuestas.TemaSugerido
OJO: a 2026-08-19 solo la encuesta FINAL tiene datos; los formularios vigentes de
inicial/intermedia no incluyen la pregunta (columnas existen pero vacías). Se
soportan igual para cuando se agregue.

El texto libre trae ~45% de ruido ("SN", "-", "Ninguno", "Por ahora no"...). El
script lo filtra con reglas conservadoras (_es_ruido) y reporta a stderr cuánto
descartó y por qué; nada se oculta en silencio. Respuestas de 40+ caracteres
nunca se descartan. --incluir-ruido conserva todo y agrega la columna Ruido.

Contexto de curso: cadena IdModulo -> EstructuraCurricularModulo ->
EstructuraCurricular -> Producto es N:N (un módulo vive en varios productos),
así que los cursos padre se muestran concatenados por CodigoLanzamiento
(dedup ANTES de agregar, para no inflar filas). adm.Modulo no tiene área.

Flujo esperado: correr el script, leer las respuestas limpias y agruparlas
cualitativamente en temas (eso lo hace Claude en contexto, no el script).

Uso:
  python scripts/temas_interes.py                            # todas las fuentes, detalle limpio
  python scripts/temas_interes.py --fuente final             # solo encuesta final
  python scripts/temas_interes.py --nivel resumen            # volumen por módulo (¿de dónde vienen?)
  python scripts/temas_interes.py --desde 2026-07-01         # respuestas recientes
  python scripts/temas_interes.py --incluir-ruido            # auditar el filtro
  python scripts/temas_interes.py --fmt csv -o temas.csv     # exportar para leer por partes
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import cli, db
from lib.format import output

# (tabla, columna de texto) por fuente
FUENTES = {
    "final": ("adm.EncuestaFinalRespuestas", "TemasExplorar"),
    "inicial": ("adm.EncuestaInicialRespuestas", "TemaInteres"),
    "intermedia": ("adm.EncuestaIntermediaRespuestas", "TemaSugerido"),
}

# Cursos padre por módulo, dedup antes de STRING_AGG (many-to-many módulo↔producto).
SQL_CURSOS = """
SELECT IdModulo, STRING_AGG(Codigo, ', ') AS Cursos
FROM (SELECT DISTINCT ecm.IdModulo, p.CodigoLanzamiento AS Codigo
      FROM adm.EstructuraCurricularModulo ecm
      JOIN adm.EstructuraCurricular ec ON ec.Id = ecm.IdEstructuraCurricular AND ec.Estado = 1
      JOIN adm.Producto p ON p.Id = ec.IdProducto AND p.Estado = 1
      WHERE ecm.Estado = 1 AND p.CodigoLanzamiento IS NOT NULL) d
GROUP BY IdModulo
"""

# --- Filtro de ruido -------------------------------------------------------
# Fullmatch anclado sobre el texto normalizado (nunca substring): respuestas
# vacías de contenido. Los grupos "por ahora / de momento / no tengo" admiten
# colas cortas tipo "no, gracias".
_SIN_INTERES = re.compile(
    r"(?:"
    r"n ?a|no|si|ok|sn|nope?|prueba|test|x+|(?:asd)+f?"
    r"|[-.x_*]+"
    r"|(?:no )?aplica"
    r"|ningun[oa]s?(?: otros?| en particular| por (?:ahora|el momento)| gracias)?"
    r"|nada(?: mas| en particular| por (?:ahora|el momento))?"
    r"|no tengo(?: ninguno| nada| ideas?| alguno| en mente)?"
    r"|todo (?:bien|ok|excelente|perfecto)"
    r"|(?:ya )?estoy bien"
    r"|sin comentarios?"
    r"|no lo he pensado"
    r"|pensare en algunos?"
    r"|(?:por ahora|por el momento|de momento)"
    r"(?:(?: no)?(?: tengo)?(?: ninguno?(?: otro)?| nada)?"
    r"| todo (?:ok|bien)| est[ao] bien| estoy bien)(?: gracias)?"
    r"|bueno|aun pendiente"
    r"|ahora (?:no(?: lo se)?|ningun[oa]?)"
    r"|aun no(?: lo se| se| tengo)?"
    r"|todavia no(?: lo se| se| tengo)?"
    r"|no (?:lo )?se(?: aun| todavia)?"
    r"|(?:muchas )?gracias"
    r"|no por (?:ahora|el momento)"
    r")"
)
# Prefijos de desinterés: solo descartan respuestas CORTAS (< 40 chars).
_PREFIJOS_NO = ("por ahora no", "por el momento no", "de momento no",
                "no tengo", "ningun", "nada por")


def _norm(t: str) -> str:
    """Minúsculas, sin acentos, espacios colapsados; '/' cuenta como separador."""
    t = unicodedata.normalize("NFKD", t.replace("/", " "))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t.lower()).strip()


def _es_ruido(texto: str) -> str | None:
    """Razón de descarte ('corta' | 'sin-interes') o None si es señal."""
    norm = _norm(texto)
    if len(norm) <= 3:
        return "corta"
    if len(norm) >= 40:  # respuestas largas nunca se descartan
        return None
    sin_punt = re.sub(r"[\s.!¡…,:;-]+$", "", norm)
    if not sin_punt:  # solo puntuación ("…..", "---")
        return "corta"
    if _SIN_INTERES.fullmatch(sin_punt):
        return "sin-interes"
    if any(norm.startswith(p) for p in _PREFIJOS_NO):
        return "sin-interes"
    return None


def _fetch(fuente: str, desde: str | None, hasta: str | None,
           modulo: str | None) -> list[dict]:
    tabla, col = FUENTES[fuente]
    conds = ["e.Estado = 1", f"e.{col} IS NOT NULL",
             f"LEN(LTRIM(RTRIM(e.{col}))) > 0"]
    params: list = []
    if desde:
        conds.append("e.FechaCreacion >= ?")
        params.append(desde)
    if hasta:
        conds.append("e.FechaCreacion < DATEADD(DAY, 1, CAST(? AS DATE))")
        params.append(hasta)
    if modulo:
        conds.append("m.Codigo LIKE ?")
        params.append(f"%{modulo}%")
    sql = f"""
    SELECT e.IdModulo, e.FechaCreacion,
           m.Codigo AS CodModulo, m.Nombre AS Modulo,
           CAST(e.{col} AS nvarchar(max)) AS Tema
    FROM {tabla} e
    JOIN adm.Modulo m ON m.Id = e.IdModulo
    WHERE {' AND '.join(conds)}
    ORDER BY e.FechaCreacion DESC
    """
    return db.query(sql, params)


def main():
    ap = argparse.ArgumentParser(
        description="Temas/cursos de interés declarados en las encuestas (insumo para nuevos cursos)")
    ap.add_argument("--fuente", choices=[*FUENTES, "todas"], default="todas",
                    help="Encuesta a consultar (default: todas; hoy solo 'final' tiene datos)")
    cli.add_desde(ap)
    ap.add_argument("--hasta", type=cli.iso_date,
                    help="Respuestas con FechaCreacion <= YYYY-MM-DD (inclusive)")
    ap.add_argument("--nivel", choices=["detalle", "resumen"], default="detalle",
                    help="detalle (default): 1 fila por respuesta limpia · "
                         "resumen: volumen por módulo (Respuestas/ConTema)")
    ap.add_argument("--incluir-ruido", action="store_true",
                    help="No filtra; agrega columna Ruido con la razón de descarte")
    ap.add_argument("--modulo", help="Filtra por código de módulo (LIKE parcial)")
    ap.add_argument("--fmt", choices=["table", "csv", "json"], default="table")
    ap.add_argument("-o", "--output")
    args = ap.parse_args()

    fuentes = list(FUENTES) if args.fuente == "todas" else [args.fuente]

    cursos = {int(r["IdModulo"]): r["Cursos"] for r in db.query(SQL_CURSOS)}

    rows: list[dict] = []
    stats: dict[str, dict[str, int]] = {}
    resumen: dict[tuple, dict] = {}
    for fuente in fuentes:
        data = _fetch(fuente, args.desde, args.hasta, args.modulo)
        st = stats[fuente] = {"activas": len(data), "corta": 0, "sin-interes": 0}
        for r in data:
            tema = (r["Tema"] or "").strip()
            ruido = _es_ruido(tema)
            if ruido:
                st[ruido] += 1
            key = (fuente, r["CodModulo"])
            agg = resumen.setdefault(key, {
                "Fuente": fuente, "CodModulo": r["CodModulo"],
                "Modulo": (r["Modulo"] or "").strip(),
                "Cursos": cursos.get(int(r["IdModulo"]), "(sin curso)"),
                "Respuestas": 0, "ConTema": 0,
            })
            agg["Respuestas"] += 1
            if not ruido:
                agg["ConTema"] += 1
            if args.nivel == "detalle" and (args.incluir_ruido or not ruido):
                row = {
                    "Fuente": fuente,
                    "Fecha": str(r["FechaCreacion"])[:10],
                    "CodModulo": r["CodModulo"],
                    "Modulo": (r["Modulo"] or "").strip(),
                    "Cursos": cursos.get(int(r["IdModulo"]), "(sin curso)"),
                    "Tema": tema,
                }
                if args.incluir_ruido:
                    row["Ruido"] = ruido or ""
                rows.append(row)

    if args.nivel == "resumen":
        rows = sorted(resumen.values(),
                      key=lambda x: (x["Fuente"], -x["ConTema"], -x["Respuestas"]))
        for r in rows:
            r["PctConTema"] = f"{100.0 * r['ConTema'] / r['Respuestas']:.0f}%"
        if rows:
            tn = sum(r["Respuestas"] for r in rows)
            tc = sum(r["ConTema"] for r in rows)
            rows.append({"Fuente": "TOTAL", "CodModulo": "", "Modulo": "", "Cursos": "",
                         "Respuestas": tn, "ConTema": tc,
                         "PctConTema": f"{100.0 * tc / tn:.0f}%" if tn else "0%"})

    # --- banner / desglose del filtro a stderr ---
    ventana = f"{args.desde or 'inicio'} → {args.hasta or 'hoy'}"
    print(f"\n>>> Temas de interés · fuente={args.fuente} · nivel={args.nivel} · {ventana}",
          file=sys.stderr)
    for fuente in fuentes:
        st = stats[fuente]
        vistas = st["activas"] - (0 if args.incluir_ruido else st["corta"] + st["sin-interes"])
        print(f">>>   {fuente}: activas {st['activas']} · cortas {st['corta']} · "
              f"sin-interés {st['sin-interes']} → mostradas {vistas}", file=sys.stderr)
        limpias = st["activas"] - st["corta"] - st["sin-interes"]
        if limpias == 0 and fuente in ("inicial", "intermedia"):
            print(f">>>   (el formulario vigente de la encuesta {fuente} no incluye "
                  f"la pregunta de tema de interés)", file=sys.stderr)
    print(">>> Texto libre: agrupar los temas cualitativamente al leer (el script no categoriza).\n",
          file=sys.stderr)

    if not rows:
        print("Sin respuestas con tema para el filtro dado.", file=sys.stderr)
        sys.exit(1)
    output(rows, fmt=args.fmt, out_path=args.output)


if __name__ == "__main__":
    main()
