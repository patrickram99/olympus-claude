# -*- coding: utf-8 -*-
"""
Forecast de matriculados/ingresos con modelo de propensión (LightGBM) + break-even.

Módulo PURO: sin IO ni BD — recibe filas de features y parámetros, devuelve
probabilidades, proyecciones y decisiones. Reemplaza al antiguo forecast GP
(lib/forecast_gp.py): en vez de extrapolar la serie diaria de ventas, entrena
un clasificador de propensión a nivel de LEAD con el histórico de toda la base
y agrega las probabilidades del pipeline abierto del producto.

Arquitectura del modelo:
  - Label: el lead terminó matriculado (primera fila IdEstado=3) — binario.
  - Población de entrenamiento: leads MADUROS (creados hace >= MADUREZ_DIAS,
    para que el desenlace esté resuelto), de TODOS los productos menos el
    objetivo (familia va como feature; entrenar cross-producto da el volumen).
  - Anti-leakage: las features de comportamiento (llamadas, cambios de estado,
    último estado) se CENSURAN a min(FechaCreacion + VENTANA_OBS_DIAS,
    fecha de matrícula) — el modelo solo ve lo observable temprano, nunca el
    desenlace. El scoring censura a la misma ventana.
  - LightGBM (árboles, categóricas nativas) + calibración isotónica sobre
    predicciones out-of-fold: las probabilidades se SUMAN (matriculados
    esperados = Σ p_i), así que deben estar calibradas, no solo bien rankeadas.
  - Incertidumbre: el pipeline es una suma de Bernoullis independientes
    (Poisson-binomial) → var = Σ p_i(1-p_i); los leads futuros aportan
    varianza binomial con la TC de la cascada Wilson. p05/p95 por aproximación
    normal.
  - Fallback: si el histórico no alcanza (MIN_TRAIN_LEADS / MIN_TRAIN_POS),
    se usa la proyección Wilson determinística (project_fallback_wilson).

El sistema multi-programa de Colab (Work\\Forecast\\notebooks\\) sigue siendo
GP — es una capa independiente y NO comparte código con este módulo.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np

# ------------------ Config ------------------
RNG_SEED = 42
VENTANA_OBS_DIAS = 14      # censura de features de comportamiento (días de vida del lead)
MADUREZ_DIAS = 60          # edad mínima del lead de entrenamiento (desenlace resuelto)
MIN_TRAIN_LEADS = 500      # mínimo de leads maduros para entrenar
MIN_TRAIN_POS = 30         # mínimo de matrículas en el train
MIN_ISOTONIC_POS = 100     # bajo esto la isotónica sobreajusta → sin calibrar
N_FOLDS = 3                # folds para predicciones out-of-fold (calibración + AUC)
MEDIANA_LEADS_DIAS = 14    # ventana de la mediana diaria de leads futuros
Z90 = 1.6448536269514722   # z de p05/p95

# Orden CANÓNICO de features — el encoder y las matrices lo respetan siempre.
FEATURES: list[tuple[str, str]] = [
    ("familia", "cat"),           # CEP/PEP/PAE/PAD del CodigoLanzamiento
    ("origen", "cat"),            # canal de captación (Oportunidad.Origen)
    ("pais", "cat"),              # país del lead (vía PotencialCliente→Persona)
    ("ultimo_estado", "cat"),     # último estado NO matrícula dentro de la ventana
    ("mes_creacion", "num"),
    ("dias_hasta_inicio", "num"), # FechaCreacion → Producto.FechaInicio (-999 si NULL)
    ("precio_usd", "num"),        # CostoBase del producto
    ("tiene_asesor", "num"),
    ("llam_contestadas", "num"),  # acumuladas dentro de la ventana censurada
    ("llam_no_contestadas", "num"),
    ("n_estados", "num"),         # cambios de estado dentro de la ventana
]
FEATURE_NAMES = [n for n, _ in FEATURES]
CAT_IDX = [i for i, (_, t) in enumerate(FEATURES) if t == "cat"]


def check_deps() -> list[str]:
    """Nombres de paquetes faltantes de la capa ML ([] si está todo)."""
    faltan = []
    for pkg in ("lightgbm", "sklearn"):
        try:
            __import__(pkg)
        except ImportError:
            faltan.append("scikit-learn" if pkg == "sklearn" else pkg)
    return faltan


# ------------------ Features: fila SQL → dict canónico ------------------
def extraer_features(row: dict) -> dict:
    """Normaliza una fila de la query de train/score al dict canónico de features."""
    return dict(
        familia=parse_familia(row.get("Codigo")) or "(otra)",
        origen=str(row.get("Origen") or "(null)").strip().lower(),
        pais=str(row.get("Pais") or "(sin pais)").strip().lower(),
        ultimo_estado=str(int(row.get("UltimoEstado") or 1)),
        mes_creacion=float(row.get("MesCreacion") or 0),
        dias_hasta_inicio=float(row["DiasHastaInicio"]) if row.get("DiasHastaInicio") is not None else -999.0,
        precio_usd=float(row.get("PrecioUsd") or 0),
        tiene_asesor=float(row.get("TieneAsesor") or 0),
        llam_contestadas=float(row.get("LlamContestadas") or 0),
        llam_no_contestadas=float(row.get("LlamNoContestadas") or 0),
        n_estados=float(row.get("NEstados") or 0),
    )


def build_encoder(feature_rows: list[dict]) -> dict[str, dict[str, int]]:
    """
    Códigos enteros por feature categórica, construidos SOLO con el train.
    El código 0 queda reservado para valores no vistos en el scoring.
    """
    enc: dict[str, dict[str, int]] = {}
    for name, tipo in FEATURES:
        if tipo != "cat":
            continue
        vistos: dict[str, int] = {}
        for r in feature_rows:
            v = r[name]
            if v not in vistos:
                vistos[v] = len(vistos) + 1   # 0 = no visto
        enc[name] = vistos
    return enc


def encode_rows(feature_rows: list[dict], encoder: dict[str, dict[str, int]]) -> np.ndarray:
    """Matriz (n, len(FEATURES)) en el orden canónico; cat no vista → 0."""
    X = np.zeros((len(feature_rows), len(FEATURES)), dtype=float)
    for j, (name, tipo) in enumerate(FEATURES):
        if tipo == "cat":
            mapping = encoder[name]
            X[:, j] = [mapping.get(r[name], 0) for r in feature_rows]
        else:
            X[:, j] = [r[name] for r in feature_rows]
    return X


# ------------------ Modelo de propensión ------------------
@dataclass
class PropensityFit:
    booster: object                 # LGBMClassifier entrenado con todo el train
    calibrador: object | None      # IsotonicRegression sobre OOF (None = sin calibrar)
    encoder: dict
    auc_oof: float | None
    n_train: int
    n_pos: int


def _make_lgbm(seed: int):
    from lightgbm import LGBMClassifier
    return LGBMClassifier(
        n_estimators=300, learning_rate=0.05, num_leaves=31,
        min_child_samples=25, subsample=0.9, subsample_freq=1,
        colsample_bytree=0.9, importance_type="gain",
        random_state=seed, verbose=-1,
    )


def train_propensity(X: np.ndarray, y: np.ndarray, encoder: dict,
                     seed: int = RNG_SEED, n_folds: int = N_FOLDS) -> PropensityFit:
    """
    Entrena LightGBM con calibración isotónica sobre predicciones out-of-fold.
    Las OOF también dan el AUC honesto (sin tocar datos de entrenamiento).
    """
    from sklearn.isotonic import IsotonicRegression
    from sklearn.metrics import roc_auc_score

    y = np.asarray(y, dtype=int)
    n, n_pos = len(y), int(y.sum())

    rng = np.random.default_rng(seed)
    order = rng.permutation(n)
    oof = np.full(n, np.nan)
    for k in range(n_folds):
        va = order[k::n_folds]
        tr = np.setdiff1d(order, va)
        if len(np.unique(y[tr])) < 2:
            continue
        m = _make_lgbm(seed)
        m.fit(X[tr], y[tr], categorical_feature=CAT_IDX)
        oof[va] = m.predict_proba(X[va])[:, 1]

    ok = ~np.isnan(oof)
    try:
        auc = float(roc_auc_score(y[ok], oof[ok])) if ok.any() else None
    except ValueError:
        auc = None

    calibrador = None
    if n_pos >= MIN_ISOTONIC_POS and ok.any():
        calibrador = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
        calibrador.fit(oof[ok], y[ok])

    booster = _make_lgbm(seed)
    booster.fit(X, y, categorical_feature=CAT_IDX)
    return PropensityFit(booster=booster, calibrador=calibrador, encoder=encoder,
                         auc_oof=auc, n_train=n, n_pos=n_pos)


def predict_propensity(fit: PropensityFit, X: np.ndarray) -> np.ndarray:
    """P(matricula) calibrada por lead, en [0, 1]."""
    if len(X) == 0:
        return np.zeros(0)
    p = fit.booster.predict_proba(X)[:, 1]
    if fit.calibrador is not None:
        p = fit.calibrador.predict(p)
    return np.clip(p, 0.0, 1.0)


def importancias(fit: PropensityFit, top: int = 5) -> list[tuple[str, float]]:
    """Top features por ganancia (interpretabilidad del forecast)."""
    gains = np.asarray(fit.booster.feature_importances_, dtype=float)
    total = gains.sum() or 1.0
    pares = sorted(zip(FEATURE_NAMES, gains / total), key=lambda t: -t[1])
    return [(n, float(g)) for n, g in pares[:top]]


# ------------------ Agregación → proyección de ventas ------------------
def mediana_diaria(counts: list[float], ventana: int = MEDIANA_LEADS_DIAS) -> float:
    """Mediana de los últimos `ventana` conteos diarios observados (0 si no hay)."""
    ult = [c for c in counts[-ventana:]] if counts else []
    if not ult:
        return 0.0
    return float(np.median(ult))


def proyectar_ventas_ml(probs: np.ndarray, ventas_actuales: int,
                        leads_futuros: float, tc_nuevos: float) -> dict:
    """
    Ventas al deadline = actuales + pipeline (Σ p_i, Poisson-binomial) +
    leads futuros × TC (binomial). p05/p95 por aproximación normal; el p05
    nunca baja de las ventas ya cerradas.
    """
    pipe_mean = float(probs.sum())
    pipe_var = float((probs * (1.0 - probs)).sum())
    tc = min(1.0, max(0.0, tc_nuevos))
    fut_mean = leads_futuros * tc
    fut_var = leads_futuros * tc * (1.0 - tc)
    mean = ventas_actuales + pipe_mean + fut_mean
    sd = math.sqrt(pipe_var + fut_var)
    return dict(
        mean=mean,
        p05=max(float(ventas_actuales), mean - Z90 * sd),
        p95=mean + Z90 * sd,
        pipeline_mean=pipe_mean,
        futuros_mean=fut_mean,
        sd=sd,
        metodo="ML",
    )


# ------------------ Fallback Wilson (histórico insuficiente para entrenar) ------------------
def wilson_lb(success: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = min(1.0, max(0.0, success / n))
    denom = 1 + (z * z) / n
    center = p + (z * z) / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + (z * z) / (4 * n * n))
    return max(0.0, (center - margin) / denom)


def wilson_ub(success: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 1.0
    p = min(1.0, max(0.0, success / n))
    denom = 1 + (z * z) / n
    center = p + (z * z) / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + (z * z) / (4 * n * n))
    return min(1.0, (center + margin) / denom)


def project_fallback_wilson(ventas: int, leads: int, leads_sem_mediana: float,
                            semanas_restantes: int,
                            tc_familia: tuple[int, int] | None = None) -> dict:
    """
    Proyección determinística con incertidumbre binomial cuando el modelo de
    propensión no puede entrenarse. tc_familia: (ventas, leads) agregados de la
    familia CEP/PEP/PAE/PAD si el producto no tiene muestra propia (≥30 leads).
    """
    if leads >= 30 and ventas > 0:
        lb, ub = wilson_lb(ventas, leads), wilson_ub(ventas, leads)
        tc_mid = ventas / leads
    elif tc_familia is not None and tc_familia[1] > 0:
        fv, fl = tc_familia
        lb, ub = wilson_lb(fv, fl), wilson_ub(fv, fl)
        tc_mid = fv / fl
    else:
        lb, ub, tc_mid = 0.0, 1.0, 0.0
    extra = leads_sem_mediana * max(0, semanas_restantes)
    return dict(
        mean=ventas + tc_mid * extra,
        p05=ventas + lb * extra,
        p95=ventas + ub * extra,
        tc_lb=lb, tc_ub=ub, tc_mid=tc_mid,
        metodo="WILSON",
    )


# ------------------ Deadlines / familia ------------------
def parse_deadline(codigo: str | None, fecha_inicio: date | None = None,
                   hoy: date | None = None) -> date | None:
    """
    Deadline = FechaInicio si existe y es plausible; si no, parseo del
    CodigoLanzamiento: sufijo MMYY + dígito de release (imbpepkeyacc05261 → 2026-05-01).
    """
    hoy = hoy or date.today()
    if fecha_inicio is not None:
        if isinstance(fecha_inicio, str):
            try:
                fecha_inicio = date.fromisoformat(fecha_inicio[:10])
            except ValueError:
                fecha_inicio = None
        if fecha_inicio is not None and fecha_inicio >= hoy - timedelta(weeks=8):
            return fecha_inicio
    if codigo:
        m = re.search(r"(\d{2})(\d{2})\d$", codigo.strip())
        if m:
            mm, yy = int(m.group(1)), int(m.group(2))
            if 1 <= mm <= 12:
                return date(2000 + yy, mm, 1)
    return None


def parse_familia(codigo: str | None) -> str | None:
    if not codigo:
        return None
    m = re.search(r"(cep|pep|pae|pad)", codigo.lower())
    return m.group(1).upper() if m else None


def semanas_restantes(deadline: date, hoy: date | None = None) -> int:
    hoy = hoy or date.today()
    return max(0, math.ceil((deadline - hoy).days / 7))


def dias_restantes(deadline: date, hoy: date | None = None) -> int:
    hoy = hoy or date.today()
    return max(0, (deadline - hoy).days)


# ------------------ Break-even ------------------
@dataclass
class BreakevenParams:
    usd_pen: float = 3.78
    comision_pct: float = 0.11
    admin_pct: float = 0.10
    sueldo_pt_pen: float = 565.0
    sueldo_ft_pen: float = 1130.0


@dataclass
class BreakevenResult:
    ticket_neto_pen: float
    cac_asesor_pen: float
    cpl_por_venta_pen: float
    margen_por_venta_pen: float
    n_be: int | None            # None = margen ≤ 0 (estructuralmente inviable)
    detalle: dict = field(default_factory=dict)


def cac_por_jornada(sueldo_pen: float, llamadas_mes: float, llamadas_por_venta: float) -> float:
    """CAC de asesor = sueldo × (llamadas_por_venta / llamadas_mensuales_promedio)."""
    if llamadas_mes <= 0:
        return 0.0
    return sueldo_pen * (llamadas_por_venta / llamadas_mes)


def cac_blend(cac_ft: float, cac_pt: float, ventas_ft: int, ventas_pt: int) -> float:
    total = ventas_ft + ventas_pt
    if total <= 0:
        return (cac_ft + cac_pt) / 2.0
    return (ventas_ft * cac_ft + ventas_pt * cac_pt) / total


def compute_breakeven(ticket_usd: float, tc: float, cpl_pen: float, docente_pen: float,
                      cac_asesor_pen: float, p: BreakevenParams) -> BreakevenResult:
    """
    Bruto − comisiones(11%) − admin(10%) = ticket neto; luego por venta se
    descuentan CAC de asesor y CPL/TC. El docente es el único costo fijo:
      N_BE = ceil(docente / margen_por_venta)
    """
    ticket_neto = ticket_usd * p.usd_pen * (1.0 - p.comision_pct - p.admin_pct)
    cpl_por_venta = (cpl_pen / tc) if tc > 0 else float("inf")
    margen = ticket_neto - cac_asesor_pen - cpl_por_venta
    n_be = math.ceil(docente_pen / margen) if margen > 0 else None
    return BreakevenResult(
        ticket_neto_pen=ticket_neto,
        cac_asesor_pen=cac_asesor_pen,
        cpl_por_venta_pen=cpl_por_venta,
        margen_por_venta_pen=margen,
        n_be=n_be,
        detalle=dict(ticket_usd=ticket_usd, tc=tc, cpl_pen=cpl_pen, docente_pen=docente_pen),
    )


def decidir(n_be: int | None, proy_media: float, proy_optimista: float,
            sin_deadline: bool = False) -> str:
    """
    CANCELAR  si margen ≤ 0 (n_be None) o ni el escenario optimista llega a N_BE.
    RIESGO    si solo el optimista llega. CONTINUAR si la media llega.
    """
    if n_be is None:
        return "CANCELAR"
    if sin_deadline:
        return "SIN_DEADLINE"
    if proy_optimista < n_be:
        return "CANCELAR"
    if proy_media < n_be:
        return "RIESGO"
    return "CONTINUAR"


def leads_semanales_necesarios(n_be: int | None, ventas_actuales: int, tc: float,
                               semanas_rest: int) -> int | None:
    """Leads/semana a solicitar para cubrir las ventas faltantes hasta el deadline."""
    if n_be is None or tc <= 0 or semanas_rest <= 0:
        return None
    faltan = max(0, n_be - ventas_actuales)
    return math.ceil((faltan / tc) / semanas_rest)
