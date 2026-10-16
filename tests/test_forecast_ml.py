# -*- coding: utf-8 -*-
"""Tests del módulo lib/forecast_ml.py (puro, sin BD) — propensión LightGBM."""
from datetime import date

import numpy as np
import pytest

from lib import forecast_ml as fm


# ------------------ deadlines / familia ------------------

def test_parse_deadline_codigo():
    assert fm.parse_deadline("imbpepkeyacc05261") == date(2026, 5, 1)
    assert fm.parse_deadline("imbpaegerprodauto08261") == date(2026, 8, 1)


def test_parse_deadline_sin_patron():
    assert fm.parse_deadline("SINPATRON") is None
    assert fm.parse_deadline(None) is None


def test_parse_deadline_prioriza_fecha_inicio():
    assert fm.parse_deadline("imbpepkeyacc05261", "2026-09-15",
                             hoy=date(2026, 7, 5)) == date(2026, 9, 15)


def test_parse_deadline_fecha_inicio_vieja_cae_al_codigo():
    assert fm.parse_deadline("imbpepkeyacc09261", "2024-01-01",
                             hoy=date(2026, 7, 5)) == date(2026, 9, 1)


def test_parse_familia():
    assert fm.parse_familia("imbpepkeyacc05261") == "PEP"
    assert fm.parse_familia("imbcepausigtriiso08261") == "CEP"
    assert fm.parse_familia("xxx") is None


def test_horizontes():
    assert fm.semanas_restantes(date(2026, 8, 1), date(2026, 7, 5)) == 4
    assert fm.semanas_restantes(date(2026, 6, 1), date(2026, 7, 5)) == 0
    assert fm.dias_restantes(date(2026, 8, 1), date(2026, 7, 5)) == 27
    assert fm.dias_restantes(date(2026, 6, 1), date(2026, 7, 5)) == 0


# ------------------ features / encoder ------------------

def _fila(codigo="imbpepkeyacc05261", origen="Linkedin", pais="Perú",
          ultimo=4, llam_c=3, label=1):
    return {
        "Codigo": codigo, "Origen": origen, "Pais": pais, "MesCreacion": 5,
        "DiasHastaInicio": 30, "PrecioUsd": 668.0, "TieneAsesor": 1,
        "LlamContestadas": llam_c, "LlamNoContestadas": 5, "NEstados": 2,
        "UltimoEstado": ultimo, "Label": label,
    }


def test_extraer_features_normaliza():
    f = fm.extraer_features(_fila())
    assert f["familia"] == "PEP"
    assert f["origen"] == "linkedin"
    assert f["ultimo_estado"] == "4"
    assert f["precio_usd"] == 668.0


def test_extraer_features_nulls():
    f = fm.extraer_features({"Codigo": None, "Origen": None, "Pais": None,
                             "DiasHastaInicio": None})
    assert f["familia"] == "(otra)"
    assert f["origen"] == "(null)"
    assert f["dias_hasta_inicio"] == -999.0
    assert f["llam_contestadas"] == 0.0


def test_encoder_consistente_y_no_vistos_a_cero():
    feats = [fm.extraer_features(_fila(origen="Linkedin")),
             fm.extraer_features(_fila(origen="Manual"))]
    enc = fm.build_encoder(feats)
    X = fm.encode_rows(feats, enc)
    assert X.shape == (2, len(fm.FEATURES))
    j = fm.FEATURE_NAMES.index("origen")
    assert X[0, j] != X[1, j]           # códigos distintos por valor distinto
    # valor NO visto en train → código 0
    nuevo = [fm.extraer_features(_fila(origen="Wordpress"))]
    Xn = fm.encode_rows(nuevo, enc)
    assert Xn[0, j] == 0.0


# ------------------ agregación / proyección ------------------

def test_mediana_diaria():
    assert fm.mediana_diaria([]) == 0.0
    assert fm.mediana_diaria([10.0] * 20) == 10.0
    assert fm.mediana_diaria([1, 2, 3, 100], ventana=3) == 3.0


def test_proyectar_ventas_ml_intervalos_ordenados():
    probs = np.array([0.5] * 20)               # 10 esperadas del pipeline
    r = fm.proyectar_ventas_ml(probs, ventas_actuales=5,
                               leads_futuros=100, tc_nuevos=0.03)
    assert r["metodo"] == "ML"
    assert r["pipeline_mean"] == pytest.approx(10.0)
    assert r["futuros_mean"] == pytest.approx(3.0)
    assert r["mean"] == pytest.approx(18.0)
    assert r["p05"] <= r["mean"] <= r["p95"]
    assert r["p05"] >= 5.0                     # las ventas cerradas son piso


def test_proyectar_ventas_ml_sin_pipeline_ni_futuros():
    r = fm.proyectar_ventas_ml(np.zeros(0), ventas_actuales=7,
                               leads_futuros=0, tc_nuevos=0.0)
    assert r["mean"] == pytest.approx(7.0)
    assert r["p05"] == pytest.approx(7.0)
    assert r["p95"] == pytest.approx(7.0)


# ------------------ fallback Wilson ------------------

def test_fallback_wilson_producto_propio():
    r = fm.project_fallback_wilson(ventas=5, leads=200, leads_sem_mediana=100,
                                   semanas_restantes=4)
    assert r["metodo"] == "WILSON"
    assert r["p05"] <= r["mean"] <= r["p95"]
    assert r["mean"] == pytest.approx(5 + (5 / 200) * 400)


def test_fallback_wilson_familia():
    r = fm.project_fallback_wilson(ventas=0, leads=10, leads_sem_mediana=50,
                                   semanas_restantes=4, tc_familia=(30, 3000))
    assert r["tc_mid"] == pytest.approx(0.01)


# ------------------ modelo de propensión (requiere lightgbm + sklearn) ------------------

def test_train_predict_sintetico():
    pytest.importorskip("lightgbm")
    pytest.importorskip("sklearn")
    rng = np.random.default_rng(7)
    n = 3000
    # conversión gobernada por llamadas contestadas y último estado
    filas = []
    for _ in range(n):
        llam = int(rng.integers(0, 12))
        ultimo = int(rng.choice([1, 4, 5, 6, 7]))
        p = 0.02 + 0.03 * llam + (0.15 if ultimo in (5, 6) else 0.0)
        filas.append(_fila(origen=str(rng.choice(["Linkedin", "Manual"])),
                           ultimo=ultimo, llam_c=llam,
                           label=int(rng.random() < min(p, 0.95))))
    feats = [fm.extraer_features(f) for f in filas]
    enc = fm.build_encoder(feats)
    X = fm.encode_rows(feats, enc)
    y = np.array([f["Label"] for f in filas])

    fit = fm.train_propensity(X, y, enc)
    assert fit.n_train == n and fit.n_pos == int(y.sum())
    assert fit.auc_oof is not None and fit.auc_oof > 0.6   # separa señal real
    assert fit.calibrador is not None                       # positivos de sobra

    p = fm.predict_propensity(fit, X)
    assert p.shape == (n,)
    assert np.all((p >= 0) & (p <= 1))
    # calibración: la suma de probabilidades ≈ positivos reales (±20%)
    assert y.sum() * 0.8 <= p.sum() <= y.sum() * 1.2
    # ranking: los leads con más llamadas y estado alto promedian p mayor
    top = np.array([f["llam_contestadas"] >= 8 for f in feats])
    assert p[top].mean() > p[~top].mean()

    imp = fm.importancias(fit)
    assert len(imp) == 5 and all(0 <= g <= 1 for _, g in imp)


def test_predict_vacio():
    class _FitVacio:
        booster = None
        calibrador = None
    assert fm.predict_propensity(_FitVacio(), np.zeros((0, len(fm.FEATURES)))).shape == (0,)


# ------------------ break-even ------------------

def _params():
    return fm.BreakevenParams()  # 3.78, 11%, 10%, 565/1130


def test_breakeven_caso_manual():
    # 668×3.78×0.79 = 1994.83; margen = 1994.83 − 275 − 5/0.03 = 1553.16 → N_BE = 4
    be = fm.compute_breakeven(668, 0.03, 5.0, 5443.2, 275.0, _params())
    assert be.n_be == 4
    assert be.ticket_neto_pen == pytest.approx(668 * 3.78 * 0.79)


def test_breakeven_margen_negativo_inviable():
    be = fm.compute_breakeven(100, 0.005, 8.0, 5443.2, 275.0, _params())
    assert be.n_be is None
    assert fm.decidir(be.n_be, 10, 20) == "CANCELAR"


def test_decisiones():
    assert fm.decidir(10, 12, 15) == "CONTINUAR"
    assert fm.decidir(10, 8, 15) == "RIESGO"
    assert fm.decidir(10, 5, 8) == "CANCELAR"
    assert fm.decidir(10, 5, 8, sin_deadline=True) == "SIN_DEADLINE"


def test_cac():
    assert fm.cac_por_jornada(565, 1200, 300) == pytest.approx(141.25)
    assert fm.cac_blend(280, 260, ventas_ft=1, ventas_pt=3) == pytest.approx(265.0)
    assert fm.cac_blend(280, 260, 0, 0) == pytest.approx(270.0)


def test_leads_semanales_necesarios():
    assert fm.leads_semanales_necesarios(10, 4, 0.03, 4) == 50
    assert fm.leads_semanales_necesarios(None, 4, 0.03, 4) is None
    assert fm.leads_semanales_necesarios(10, 12, 0.03, 4) == 0
