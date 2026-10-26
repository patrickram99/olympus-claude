# -*- coding: utf-8 -*-
"""
Forecast ML (propensión LightGBM) + break-even de UN programa (curso en venta).

Entrena un modelo de propensión a nivel de lead con el histórico MADURO de toda
la base (features censuradas a una ventana de observación — sin leakage),
puntúa el pipeline abierto del producto (matriculados esperados = Σ P(matrícula)),
suma los leads futuros esperados (mediana diaria × TC Wilson), proyecta ventas e
ingresos al deadline (fecha de inicio), calcula el punto de break-even y
recomienda CONTINUAR / RIESGO / CANCELAR + leads/semana a solicitar.

Uso:
  python scripts/forecast_programa.py --codigo imbpepkeyacc05261 --cpl 5.0 --docente 5443
  python scripts/forecast_programa.py --codigo 408 --cpl 5.0 --docente 5443 --fecha-inicio 2026-09-01

Datos que el usuario DEBE aportar (el script sale con código 3 si faltan):
  --cpl           costo por lead en PEN
  --docente       costo docente de la cohorte en PEN
  --fecha-inicio  solo si no se puede derivar de la BD ni del CodigoLanzamiento

Break-even: bruto - 11% comisiones - 10% admin = ticket neto; por venta se
descuentan CAC de asesor (calculado en runtime por jornada PT/FT) y CPL/TC;
el docente es el costo fijo: N_BE = ceil(docente / margen_por_venta).

Si el histórico no alcanza para entrenar (< 500 leads maduros o < 30 matrículas),
cae al fallback Wilson determinístico (mismo comportamiento que la era pre-ML).
"""
from __future__ import annotations

import argparse
import statistics
import sys
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import cli  # noqa: E402
from lib import db  # noqa: E402
from lib import queries  # noqa: E402
from lib import forecast_ml as fm  # noqa: E402
from lib.format import fmt_money, fmt_pct, output  # noqa: E402

TICKET_FLOOR_USD = 10.0
TICKET_CAP_USD = 5000.0
VENTANA_CAC_DIAS = 30
TRAIN_DESDE_DEFAULT = "2000-01-01"  # sin cota inferior (HistorialEstado nace dic-2025)

SQL_PRODUCTO = """
SELECT pr.Id, LTRIM(RTRIM(pr.Nombre)) AS Nombre, ISNULL(pr.CodigoLanzamiento,'') AS Codigo, pr.CostoBase,
       CONVERT(varchar(10), pr.FechaInicio, 23) AS FechaInicio,
       LTRIM(RTRIM(ISNULL(per.Nombres,'') + ' ' + ISNULL(per.Apellidos,''))) AS Desarrollador,
       pr.EstadoProductoTipoId
FROM adm.Producto pr
LEFT JOIN adm.Personal per ON per.Id = pr.PersonalCreacion AND per.Estado = 1
WHERE pr.Estado = 1 AND (pr.Id = ? OR pr.CodigoLanzamiento = ?)
"""

SQL_LEADS_DIARIOS = """
SELECT CAST(op.FechaCreacion AS date) AS Dia, COUNT(DISTINCT op.Id) AS N
FROM adm.Oportunidad op
WHERE op.Estado = 1 AND op.IdProducto = ?
GROUP BY CAST(op.FechaCreacion AS date)
ORDER BY Dia
"""

# Primera fila IdEstado=3 por oportunidad (P8: evita matrículas duplicadas)
SQL_VENTAS_DIARIAS = """
SELECT CAST(q.FMat AS date) AS Dia, COUNT(*) AS N
FROM (
  SELECT he.IdOportunidad, MIN(he.FechaCreacion) AS FMat
  FROM adm.HistorialEstado he
  INNER JOIN adm.Oportunidad op ON op.Id = he.IdOportunidad AND op.Estado = 1
  WHERE he.Estado = 1 AND he.IdEstado = 3 AND op.IdProducto = ?
  GROUP BY he.IdOportunidad
) q
GROUP BY CAST(q.FMat AS date)
ORDER BY Dia
"""

# CobranzaPlan.IdProducto es NULL en la BD: ir vía Oportunidad
SQL_TICKETS = """
SELECT cp.Total
FROM adm.CobranzaPlan cp
INNER JOIN adm.Oportunidad op ON op.Id = cp.IdOportunidad AND op.Estado = 1
WHERE cp.Estado = 1 AND op.IdProducto = ? AND cp.Total BETWEEN ? AND ?
"""

# Efectividad de cobranza del producto (cobrado / comprometido de sus planes).
# El cobrado aplica el safeguard de pagos (--max-cuota): pagos > tope en
# oportunidades NO corporativas se excluyen (error de registro); las ventas
# corporativas están exentas (lib.queries.sql_pago_valido). Param: IdProducto.
def sql_efectividad(max_cuota: float | None = None) -> str:
    return f"""
SELECT SUM(cp.Total) AS Comprometido, ISNULL(SUM(pg.Pagado), 0) AS Cobrado
FROM adm.CobranzaPlan cp
INNER JOIN adm.Oportunidad op ON op.Id = cp.IdOportunidad AND op.Estado = 1
LEFT JOIN (SELECT pago.IdCobranzaPlan, SUM(pago.Monto) AS Pagado
           FROM adm.CobranzaPago pago
           INNER JOIN adm.CobranzaPlan cp2 ON cp2.Id = pago.IdCobranzaPlan
           WHERE pago.Estado = 1
             AND {queries.sql_pago_valido(max_cuota, id_oportunidad="cp2.IdOportunidad")}
           GROUP BY pago.IdCobranzaPlan) pg ON pg.IdCobranzaPlan = cp.Id
WHERE cp.Estado = 1 AND op.IdProducto = ?
"""

# Performance ALL-TIME de los RELANZAMIENTOS previos del mismo código de
# marketing (base sin sufijo MMYY+release). Antes se limitaba a los primeros
# 45 días de cada lanzamiento, pero el anclaje en el primer lead es frágil
# (goteos pre-campaña) y castigaba doble la TC — decisión 2026-08-24: cohorte
# completa, contando SOLO leads maduros (los jóvenes aún pueden convertir y
# no deben contar como fracasos).
# Params: [base%, prod_id, madurez_dias]. Los lanzamientos del código base se
# resuelven con IN sobre op.IdProducto (índice) y la primera matrícula va correlada
# por IdOportunidad (OUTER APPLY) en vez del set all-time de HistorialEstado (P21).
SQL_RELANZAMIENTOS = """
SELECT COUNT(DISTINCT op.Id) AS Leads,
       COUNT(DISTINCT CASE WHEN w.FMat IS NOT NULL THEN op.Id END) AS Ventas,
       COUNT(DISTINCT op.IdProducto) AS Lanzamientos
FROM adm.Oportunidad op
OUTER APPLY (SELECT MIN(hm.FechaCreacion) AS FMat FROM adm.HistorialEstado hm
             WHERE hm.IdOportunidad = op.Id AND hm.Estado = 1 AND hm.IdEstado = 3) w
WHERE op.Estado = 1
  AND op.IdProducto IN (SELECT pr.Id FROM adm.Producto pr
                        WHERE pr.Estado = 1 AND LOWER(ISNULL(pr.CodigoLanzamiento,'')) LIKE ?)
  AND op.IdProducto <> ?
  AND op.FechaCreacion < DATEADD(day, -?, GETDATE())
"""

# TC del producto objetivo sobre sus leads maduros
SQL_TC_PRODUCTO = """
SELECT COUNT(DISTINCT op.Id) AS Leads,
       COUNT(DISTINCT CASE WHEN w.FMat IS NOT NULL THEN op.Id END) AS Ventas
FROM adm.Oportunidad op
OUTER APPLY (SELECT MIN(hm.FechaCreacion) AS FMat FROM adm.HistorialEstado hm
             WHERE hm.IdOportunidad = op.Id AND hm.Estado = 1 AND hm.IdEstado = 3) w
WHERE op.Estado = 1 AND op.IdProducto = ?
  AND op.FechaCreacion < DATEADD(day, -?, GETDATE())
"""

# Estado ACTUAL del funnel del producto (última fila de HistorialEstado por oportunidad)
SQL_FUNNEL_ESTADO = """
SELECT q.IdEstado, COUNT(*) AS N
FROM (
  SELECT he.IdOportunidad, he.IdEstado,
         ROW_NUMBER() OVER (PARTITION BY he.IdOportunidad
                            ORDER BY he.FechaCreacion DESC, he.Id DESC) AS rn
  FROM adm.HistorialEstado he
  INNER JOIN adm.Oportunidad op ON op.Id = he.IdOportunidad AND op.Estado = 1
  WHERE he.Estado = 1 AND op.IdProducto = ?
) q
WHERE q.rn = 1
GROUP BY q.IdEstado
"""

# TC agregada de la familia (fallback cuando el producto no tiene muestra propia)
SQL_TC_FAMILIA = """
SELECT COUNT(DISTINCT op.Id) AS Leads,
       COUNT(DISTINCT CASE WHEN w.FMat IS NOT NULL THEN op.Id END) AS Ventas
FROM adm.Oportunidad op
OUTER APPLY (SELECT MIN(hm.FechaCreacion) AS FMat FROM adm.HistorialEstado hm
             WHERE hm.IdOportunidad = op.Id AND hm.Estado = 1 AND hm.IdEstado = 3) w
WHERE op.Estado = 1
  AND op.IdProducto IN (SELECT pr.Id FROM adm.Producto pr
                        WHERE pr.Estado = 1 AND LOWER(ISNULL(pr.CodigoLanzamiento,'')) LIKE ?)
  AND op.FechaCreacion < DATEADD(day, -?, GETDATE())
"""

# ---- Dataset de ENTRENAMIENTO: leads maduros de toda la base (menos el producto
# objetivo). Features de comportamiento CENSURADAS a min(creación + ventana,
# fecha de matrícula): el modelo nunca ve el desenlace (anti-leakage).
# Params: [W, W, W, W, prod_id, desde, madurez_dias]
SQL_TRAIN = """
SELECT
  ISNULL(pr.CodigoLanzamiento,'') AS Codigo,
  ISNULL(op.Origen,'(null)')      AS Origen,
  ISNULL(pa.Nombre,'(sin pais)')  AS Pais,
  MONTH(op.FechaCreacion)         AS MesCreacion,
  DATEDIFF(day, op.FechaCreacion, pr.FechaInicio) AS DiasHastaInicio,
  ISNULL(pr.CostoBase, 0)         AS PrecioUsd,
  CASE WHEN op.IdPersonal IS NULL THEN 0 ELSE 1 END AS TieneAsesor,
  ISNULL(beh.LlamC, 0)   AS LlamContestadas,
  ISNULL(beh.LlamNC, 0)  AS LlamNoContestadas,
  ISNULL(beh.NEstados, 0) AS NEstados,
  ISNULL(ult.IdEstado, 1) AS UltimoEstado,
  CASE WHEN w.FMat IS NOT NULL THEN 1 ELSE 0 END AS Label
FROM adm.Oportunidad op
INNER JOIN adm.Producto pr ON pr.Id = op.IdProducto AND pr.Estado = 1
LEFT JOIN adm.PotencialCliente pc ON pc.Id = op.IdPotencialCliente AND pc.Estado = 1
LEFT JOIN adm.Persona per ON per.Id = pc.IdPersona AND per.Estado = 1
LEFT JOIN mdm.Pais pa ON pa.Id = per.IdPais
LEFT JOIN (SELECT IdOportunidad, MIN(FechaCreacion) AS FMat
           FROM adm.HistorialEstado WHERE Estado = 1 AND IdEstado = 3
           GROUP BY IdOportunidad) w ON w.IdOportunidad = op.Id
OUTER APPLY (
  SELECT MAX(he.CantidadLlamadasContestadas)   AS LlamC,
         MAX(he.CantidadLlamadasNoContestadas) AS LlamNC,
         COUNT(*) AS NEstados
  FROM adm.HistorialEstado he
  WHERE he.Estado = 1 AND he.IdOportunidad = op.Id AND he.IdEstado <> 3
    AND he.FechaCreacion < CASE WHEN w.FMat IS NOT NULL
                                 AND w.FMat < DATEADD(day, ?, op.FechaCreacion)
                                THEN w.FMat
                                ELSE DATEADD(day, ?, op.FechaCreacion) END
) beh
OUTER APPLY (
  SELECT TOP 1 he.IdEstado
  FROM adm.HistorialEstado he
  WHERE he.Estado = 1 AND he.IdOportunidad = op.Id AND he.IdEstado <> 3
    AND he.FechaCreacion < CASE WHEN w.FMat IS NOT NULL
                                 AND w.FMat < DATEADD(day, ?, op.FechaCreacion)
                                THEN w.FMat
                                ELSE DATEADD(day, ?, op.FechaCreacion) END
  ORDER BY he.FechaCreacion DESC, he.Id DESC
) ult
WHERE op.Estado = 1
  AND op.IdProducto <> ?
  AND op.FechaCreacion >= ?
  AND op.FechaCreacion < DATEADD(day, -?, GETDATE())
"""

# ---- Dataset de SCORING: leads ABIERTOS (estado actual 1/4/5/6, sin matrícula)
# del producto objetivo, con las mismas features censuradas a la ventana.
# Params: [W, W, prod_id]
SQL_SCORE = """
SELECT
  op.Id,
  ISNULL(pr.CodigoLanzamiento,'') AS Codigo,
  ISNULL(op.Origen,'(null)')      AS Origen,
  ISNULL(pa.Nombre,'(sin pais)')  AS Pais,
  MONTH(op.FechaCreacion)         AS MesCreacion,
  DATEDIFF(day, op.FechaCreacion, pr.FechaInicio) AS DiasHastaInicio,
  ISNULL(pr.CostoBase, 0)         AS PrecioUsd,
  CASE WHEN op.IdPersonal IS NULL THEN 0 ELSE 1 END AS TieneAsesor,
  ISNULL(beh.LlamC, 0)   AS LlamContestadas,
  ISNULL(beh.LlamNC, 0)  AS LlamNoContestadas,
  ISNULL(beh.NEstados, 0) AS NEstados,
  ISNULL(ult.IdEstado, 1) AS UltimoEstado
FROM adm.Oportunidad op
INNER JOIN adm.Producto pr ON pr.Id = op.IdProducto AND pr.Estado = 1
LEFT JOIN adm.PotencialCliente pc ON pc.Id = op.IdPotencialCliente AND pc.Estado = 1
LEFT JOIN adm.Persona per ON per.Id = pc.IdPersona AND per.Estado = 1
LEFT JOIN mdm.Pais pa ON pa.Id = per.IdPais
-- primera matrícula correlada por IdOportunidad (P21), NULL si no hay
OUTER APPLY (SELECT MIN(hm.FechaCreacion) AS FMat FROM adm.HistorialEstado hm
             WHERE hm.IdOportunidad = op.Id AND hm.Estado = 1 AND hm.IdEstado = 3) w
OUTER APPLY (
  SELECT MAX(he.CantidadLlamadasContestadas)   AS LlamC,
         MAX(he.CantidadLlamadasNoContestadas) AS LlamNC,
         COUNT(*) AS NEstados
  FROM adm.HistorialEstado he
  WHERE he.Estado = 1 AND he.IdOportunidad = op.Id AND he.IdEstado <> 3
    AND he.FechaCreacion < DATEADD(day, ?, op.FechaCreacion)
) beh
OUTER APPLY (
  SELECT TOP 1 he.IdEstado
  FROM adm.HistorialEstado he
  WHERE he.Estado = 1 AND he.IdOportunidad = op.Id AND he.IdEstado <> 3
    AND he.FechaCreacion < DATEADD(day, ?, op.FechaCreacion)
  ORDER BY he.FechaCreacion DESC, he.Id DESC
) ult
OUTER APPLY (
  SELECT TOP 1 he.IdEstado
  FROM adm.HistorialEstado he
  WHERE he.Estado = 1 AND he.IdOportunidad = op.Id
  ORDER BY he.FechaCreacion DESC, he.Id DESC
) act
WHERE op.Estado = 1 AND op.IdProducto = ?
  AND w.FMat IS NULL
  AND ISNULL(act.IdEstado, 1) IN (1, 4, 5, 6)
"""


def resolver_producto(codigo: str) -> dict:
    pid = int(codigo) if codigo.isdigit() else -1
    row = db.query_one(SQL_PRODUCTO, [pid, codigo])
    if not row:
        print(f"ERROR: no se encontró producto activo con código/Id '{codigo}'. "
              f"Usa scripts/product_search.py para buscarlo.", file=sys.stderr)
        sys.exit(1)
    return row


def cac_runtime(p: fm.BreakevenParams) -> dict:
    """CAC por jornada con llamadas (delta clampado) y matrículas de los últimos 30 días."""
    asesores = {r["Id"]: r["Jornada"] for r in db.query(queries.SQL_ASESORES_ACTIVOS)}
    llamadas = db.query(queries.SQL_LLAMADAS_POR_ASESOR, [VENTANA_CAC_DIAS])
    matric = db.query(queries.SQL_MATRICULAS_POR_ASESOR, [VENTANA_CAC_DIAS])

    tot_llam = {31: 0, 32: 0}
    asesores_con_llam = {31: 0, 32: 0}
    for r in llamadas:
        j = asesores.get(r["IdPersonal"])
        if j in tot_llam:
            calls = (r["Contestadas"] or 0) + (r["NoContestadas"] or 0)
            if calls > 0:
                tot_llam[j] += calls
                asesores_con_llam[j] += 1
    tot_ventas = {31: 0, 32: 0}
    for r in matric:
        j = asesores.get(r["IdPersonal"])
        if j in tot_ventas:
            tot_ventas[j] += r["Matriculas"] or 0

    res = {}
    for j, sueldo, nombre in ((31, p.sueldo_ft_pen, "FT"), (32, p.sueldo_pt_pen, "PT")):
        llam_mes = tot_llam[j] / asesores_con_llam[j] if asesores_con_llam[j] else 0.0
        llam_x_venta = tot_llam[j] / tot_ventas[j] if tot_ventas[j] else 0.0
        res[nombre] = dict(
            llam_mes=llam_mes, llam_x_venta=llam_x_venta, ventas=tot_ventas[j],
            cac=fm.cac_por_jornada(sueldo, llam_mes, llam_x_venta),
        )
    res["blend"] = fm.cac_blend(res["FT"]["cac"], res["PT"]["cac"],
                                res["FT"]["ventas"], res["PT"]["ventas"])
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="Forecast ML (propensión LightGBM) + break-even de un programa")
    ap.add_argument("--codigo", required=True, help="CodigoLanzamiento o Id del producto")
    ap.add_argument("--cpl", type=float, default=None, help="Costo por lead en PEN")
    ap.add_argument("--docente", type=float, default=None, help="Costo docente de la cohorte en PEN")
    ap.add_argument("--fecha-inicio", default=None, help="YYYY-MM-DD (si la BD no la tiene)")
    ap.add_argument("--ventana-dias", type=int, default=fm.VENTANA_OBS_DIAS,
                    help="Ventana de observación de features por lead (default 14)")
    ap.add_argument("--madurez-dias", type=int, default=fm.MADUREZ_DIAS,
                    help="Edad mínima del lead de entrenamiento (default 60)")
    ap.add_argument("--madurez-tc-dias", type=int, default=25,
                    help="Edad mínima (días) para que un lead cuente en la TC "
                         "(default 25 = p90 del tiempo lead→matrícula en la base)")
    ap.add_argument("--train-desde", default=TRAIN_DESDE_DEFAULT,
                    help="Cota inferior YYYY-MM-DD del train (default: todo el histórico)")
    ap.add_argument("--usd-pen", type=float, default=fm.BreakevenParams.usd_pen)
    cli.add_max_cuota(ap)
    args = ap.parse_args()

    faltan_deps = fm.check_deps()
    if faltan_deps:
        print("ERROR: faltan las dependencias del forecast (capa opcional): "
              + ", ".join(faltan_deps)
              + ". Instala con: pip install -r requirements-forecast.txt", file=sys.stderr)
        sys.exit(2)

    prod = resolver_producto(args.codigo)
    deadline = fm.parse_deadline(prod["Codigo"], args.fecha_inicio or prod["FechaInicio"])

    # ---- datos obligatorios: si faltan, salir con código 3 y lista clara ----
    faltantes = []
    if args.cpl is None:
        faltantes.append("--cpl (costo por lead en PEN)")
    if args.docente is None:
        faltantes.append("--docente (costo docente de la cohorte en PEN)")
    if deadline is None:
        faltantes.append("--fecha-inicio (no derivable de FechaInicio ni del CodigoLanzamiento)")
    if faltantes:
        print("FALTAN_DATOS para calcular el forecast de este programa:", file=sys.stderr)
        for f in faltantes:
            print(f"  * {f}", file=sys.stderr)
        sys.exit(3)

    params = fm.BreakevenParams(usd_pen=args.usd_pen)
    hoy = date.today()
    sem_rest = fm.semanas_restantes(deadline, hoy)
    dias_rest = fm.dias_restantes(deadline, hoy)

    # ---- series diarias (totales + mediana de leads para el flujo futuro) ----
    leads_rows = db.query(SQL_LEADS_DIARIOS, [prod["Id"]])
    ventas_rows = db.query(SQL_VENTAS_DIARIAS, [prod["Id"]])
    leads_total = sum(r["N"] for r in leads_rows)
    ventas_total = sum(r["N"] for r in ventas_rows)

    def _dia(v):
        return v if isinstance(v, date) else v.date()

    l_counts = [float(r["N"]) for r in leads_rows if _dia(r["Dia"]) < hoy]
    leads_dia_mediana = fm.mediana_diaria(l_counts)
    leads_futuros = leads_dia_mediana * dias_rest

    # ---- ticket ----
    tickets = [float(r["Total"]) for r in db.query(
        SQL_TICKETS, [prod["Id"], TICKET_FLOOR_USD, TICKET_CAP_USD])]
    ticket_usd = statistics.fmean(tickets) if tickets else float(prod["CostoBase"] or 0)
    ticket_fuente = f"CobranzaPlan ({len(tickets)} planes)" if tickets else "CostoBase (sin planes aún)"

    # ---- efectividad de cobranza del producto (para ingresos cobrados) ----
    efect_row = db.query_one(sql_efectividad(args.max_cuota), [prod["Id"]])
    efectividad = None
    if efect_row and efect_row["Comprometido"]:
        efectividad = min(1.0, float(efect_row["Cobrado"]) / float(efect_row["Comprometido"]))

    # ---- TC media + piso sobre leads MADUROS (edad >= --madurez-tc-dias) ----
    # Alimenta el break-even y la conversión de los leads FUTUROS (el modelo
    # de propensión solo puntúa a los leads que ya existen). La MEDIA es la
    # estimación central; el PISO (Wilson LB 95%) es el escenario de stress —
    # ambos se reportan, la decisión se toma con la media.
    mad_tc = args.madurez_tc_dias
    import re as _re
    base = _re.sub(r"\d{5}$", "", (prod["Codigo"] or "").strip().lower()) or None
    rel = None
    if base:
        rel = db.query_one(SQL_RELANZAMIENTOS, [base + "%", prod["Id"], mad_tc])
        if rel and not rel["Lanzamientos"]:
            rel = None
    prod_mad = db.query_one(SQL_TC_PRODUCTO, [prod["Id"], mad_tc]) or {}
    leads_mad = int(prod_mad.get("Leads") or 0)
    ventas_mad = int(prod_mad.get("Ventas") or 0)
    familia = fm.parse_familia(prod["Codigo"])
    tc_familia = None
    if familia:
        fam = db.query_one(SQL_TC_FAMILIA, [f"%{familia.lower()}%", mad_tc])
        if fam and fam["Leads"]:
            tc_familia = (int(fam["Ventas"]), int(fam["Leads"]))
    if rel and (leads_mad + rel["Leads"]) >= 30 and (ventas_mad + rel["Ventas"]) > 0:
        tc_v, tc_l = ventas_mad + rel["Ventas"], leads_mad + rel["Leads"]
        tc_fuente = (f"relanzamientos {rel['Lanzamientos']}x all-time + actual "
                     f"({tc_v}/{tc_l} maduros ≥{mad_tc}d)")
    elif leads_mad >= 30 and ventas_mad > 0:
        tc_v, tc_l = ventas_mad, leads_mad
        tc_fuente = f"producto ({tc_v}/{tc_l} maduros ≥{mad_tc}d)"
    elif tc_familia:
        tc_v, tc_l = tc_familia
        tc_fuente = f"familia {familia} ({tc_v}/{tc_l} maduros ≥{mad_tc}d)"
    else:
        tc_v, tc_l = 0, 0
        tc_fuente = "sin muestra"
    tc_media = (tc_v / tc_l) if tc_l else 0.0
    tc_piso = fm.wilson_lb(tc_v, tc_l)

    # ---- estado actual del funnel ----
    funnel = {int(r["IdEstado"]): int(r["N"]) for r in db.query(SQL_FUNNEL_ESTADO, [prod["Id"]])}
    activos = sum(funnel.get(e, 0) for e in (1, 4, 5, 6))

    # ---- entrenamiento del modelo de propensión ----
    W = args.ventana_dias
    train_rows = db.query(SQL_TRAIN, [W, W, W, W, prod["Id"], args.train_desde,
                                      args.madurez_dias])
    n_train, n_pos = len(train_rows), sum(r["Label"] for r in train_rows)

    fit = None
    probs = None
    score_rows = []
    if n_train >= fm.MIN_TRAIN_LEADS and n_pos >= fm.MIN_TRAIN_POS:
        feats_train = [fm.extraer_features(r) for r in train_rows]
        encoder = fm.build_encoder(feats_train)
        X = fm.encode_rows(feats_train, encoder)
        y = np.array([r["Label"] for r in train_rows])
        fit = fm.train_propensity(X, y, encoder)

        score_rows = db.query(SQL_SCORE, [W, W, prod["Id"]])
        feats_score = [fm.extraer_features(r) for r in score_rows]
        Xs = fm.encode_rows(feats_score, encoder)
        probs = fm.predict_propensity(fit, Xs)
        proy = fm.proyectar_ventas_ml(probs, ventas_total, leads_futuros, tc_media)
    else:
        proy = fm.project_fallback_wilson(ventas_total, leads_total,
                                          leads_dia_mediana * 7, sem_rest, tc_familia)

    # ---- break-even + decisión (central con TC media; stress con TC piso) ----
    cac = cac_runtime(params)
    be = fm.compute_breakeven(ticket_usd, tc_media, args.cpl, args.docente, cac["blend"], params)
    be_piso = fm.compute_breakeven(ticket_usd, tc_piso, args.cpl, args.docente, cac["blend"], params)
    decision = fm.decidir(be.n_be, proy["mean"], proy["p95"])
    decision_piso = fm.decidir(be_piso.n_be, proy["mean"], proy["p95"])
    leads_sem = fm.leads_semanales_necesarios(be.n_be, ventas_total, tc_media, sem_rest)

    # ---- reporte ----
    print(f"\n## Forecast — {prod['Nombre']} ({prod['Codigo'] or prod['Id']})\n")
    output([
        {"Campo": "Desarrollador", "Valor": prod["Desarrollador"] or "(sin asignar)"},
        {"Campo": "Deadline (inicio)", "Valor": str(deadline)},
        {"Campo": "Semanas restantes", "Valor": sem_rest},
        {"Campo": "Leads históricos", "Valor": leads_total},
        {"Campo": "Ventas actuales", "Valor": ventas_total},
        {"Campo": "Funnel activo", "Valor": f"{activos:,} (Reg {funnel.get(1, 0):,} / "
                                            f"Cal {funnel.get(4, 0):,} / Pot {funnel.get(5, 0):,} / "
                                            f"Prom {funnel.get(6, 0):,})"},
        {"Campo": "Leads/día (mediana 14d)", "Valor": round(leads_dia_mediana, 1)},
        {"Campo": "Leads futuros esperados", "Valor": f"{leads_futuros:,.0f} hasta el deadline "
                                                      f"(~{leads_dia_mediana * 7:,.0f}/semana)"},
        {"Campo": "TC (leads maduros)", "Valor": f"media {fmt_pct(tc_media)} · piso Wilson "
                                                 f"{fmt_pct(tc_piso)} — {tc_fuente}"},
        {"Campo": "Ticket promedio venta", "Valor": f"USD {ticket_usd:,.2f} — {ticket_fuente} "
                                                    f"(precio al cliente)"},
    ])

    if fit is not None:
        calib = "isotónica (OOF)" if fit.calibrador is not None else "sin calibrar (pocas matrículas)"
        auc_txt = f"{fit.auc_oof:.3f}" if fit.auc_oof is not None else "n/a"
        top_feats = ", ".join(f"{n} {g:.0%}" for n, g in fm.importancias(fit))
        print(f"\n### Modelo de propensión (LightGBM)\n")
        output([
            {"Campo": "Train (leads maduros)", "Valor": f"{fit.n_train:,} ({fit.n_pos:,} matrículas, "
                                                        f"base {fit.n_pos / fit.n_train:.1%})"},
            {"Campo": "AUC out-of-fold", "Valor": auc_txt},
            {"Campo": "Calibración", "Valor": calib},
            {"Campo": "Ventana de features", "Valor": f"{W} días (censura anti-leakage)"},
            {"Campo": "Top features (gain)", "Valor": top_feats},
        ])
        print(f"\n### Pipeline abierto puntuado\n")
        output([{
            "Leads abiertos": len(score_rows),
            "Matrículas esperadas del pipeline": round(proy["pipeline_mean"], 1),
            "P(matrícula) promedio": f"{(probs.mean() if len(probs) else 0):.1%}",
            "Matrículas de leads futuros": round(proy["futuros_mean"], 1),
        }])
    else:
        print(f"\n(Modelo de propensión no entrenado: {n_train:,} leads maduros / "
              f"{n_pos:,} matrículas — mínimos {fm.MIN_TRAIN_LEADS}/{fm.MIN_TRAIN_POS}. "
              f"Proyección por fallback Wilson.)")

    print(f"\n### Proyección de ventas acumuladas al {deadline} — método {proy.get('metodo', 'ML')}\n")
    output([{
        "Pesimista (p05)": round(proy["p05"], 1),
        "Media": round(proy["mean"], 1),
        "Optimista (p95)": round(proy["p95"], 1),
        "N BE (TC media)": be.n_be if be.n_be is not None else "INVIABLE",
        "N BE (TC piso)": be_piso.n_be if be_piso.n_be is not None else "INVIABLE",
    }])

    print(f"\n### Ingresos proyectados al {deadline} (USD)\n")
    fila_ing = {
        "Comprometido p05": round(proy["p05"] * ticket_usd, 0),
        "Comprometido medio": round(proy["mean"] * ticket_usd, 0),
        "Comprometido p95": round(proy["p95"] * ticket_usd, 0),
    }
    if efectividad is not None:
        fila_ing["Cobrado esperado"] = round(proy["mean"] * ticket_usd * efectividad, 0)
        fila_ing["Efectividad cobranza"] = (f"{efectividad:.0%} (planes del producto; cobrado con "
                                            f"safeguard --max-cuota, corporativos exentos)")
    output([fila_ing])

    print("\n### Break-even (PEN) — TC media vs TC piso\n")
    ticket_pen = ticket_usd * params.usd_pen

    def _row(concepto, val_media, val_piso=None):
        return {"Concepto": concepto, "TC media": round(val_media, 2),
                "TC piso": round(val_piso if val_piso is not None else val_media, 2)}

    output([
        _row("Ticket promedio venta (precio al cliente)", ticket_pen),
        _row(f"(-) Comisiones {fmt_pct(params.comision_pct, 0)} (no afecta al ticket)",
             ticket_pen * params.comision_pct),
        _row(f"(-) Costos administrativos {fmt_pct(params.admin_pct, 0)}",
             ticket_pen * params.admin_pct),
        _row("(=) Ticket neto", be.ticket_neto_pen),
        _row(f"CAC asesor blend (FT {cac['FT']['cac']:.0f} / PT {cac['PT']['cac']:.0f})",
             be.cac_asesor_pen),
        _row("CPL por venta (CPL / TC)", be.cpl_por_venta_pen, be_piso.cpl_por_venta_pen),
        _row("Margen por venta", be.margen_por_venta_pen, be_piso.margen_por_venta_pen),
        _row("Costo docente (fijo)", args.docente),
    ])

    print(f"\n### DECISIÓN: **{decision}** (con TC media)\n")
    if decision == "CANCELAR":
        if be.n_be is None:
            print("Motivo: margen por venta ≤ 0 — cada venta pierde plata; generar más leads solo agranda la pérdida.")
        else:
            print(f"Motivo: ni el escenario optimista (p95 = {proy['p95']:.1f}) alcanza el break-even (N_BE = {be.n_be}) antes del {deadline}.")
        print(f"Pérdida evitada estimada: {fmt_money(args.docente)} de docente + CPL de leads futuros.")
    elif leads_sem is not None:
        faltan = max(0, (be.n_be or 0) - ventas_total)
        print(f"Ventas faltantes para break-even: {faltan}. "
              f"Leads a solicitar: **{leads_sem}/semana** durante {sem_rest} semanas "
              f"(TC media {fmt_pct(tc_media)}).")
        if decision == "RIESGO":
            print("RIESGO: solo el escenario optimista alcanza el break-even — vigilar semanalmente.")
    if decision_piso != decision:
        n_be_piso_txt = be_piso.n_be if be_piso.n_be is not None else "INVIABLE"
        print(f"\nStress con TC piso ({fmt_pct(tc_piso)}): N_BE = {n_be_piso_txt} → "
              f"**{decision_piso}**. Las decisiones difieren — el resultado depende de qué "
              f"tan cerca de la media histórica convierta esta cohorte; vigilar semanalmente.")
    print(f"\nSupuestos: TC cambio {params.usd_pen}, comisiones {fmt_pct(params.comision_pct)}, "
          f"admin {fmt_pct(params.admin_pct)}, CAC ventana {VENTANA_CAC_DIAS} días. "
          f"TC sobre leads maduros (≥{mad_tc} días; p90 del tiempo lead→matrícula = 25d). "
          f"La proyección asume flujo de leads 'business as usual' (mediana diaria de 14 días); "
          f"el modelo de propensión ve solo los primeros {W} días de vida de cada lead.")


if __name__ == "__main__":
    main()
