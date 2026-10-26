"""
Unit tests del safeguard de pagos con exención corporativa (lib/queries.py).

Solo strings SQL y helpers puros — no toca la BD. Protege el bug real del
2026-10-02: el tope absoluto `--max-cuota` excluía pagos corporativos legítimos
(una empresa inscribe varios alumnos en una sola oportunidad; 23 de los 24 pagos
> 1,500 USD de la base eran corporativos) y solo 1 era un error de registro.
"""
import math

import pytest

from lib import cli, queries


# ─── Marcador corporativo ────────────────────────────────────────────────────

def test_es_corporativo_usa_observaciones_del_historial():
    sql = queries.sql_es_corporativo()
    # El único marcador en la BD es el texto de HistorialEstado.Observaciones;
    # IdEmpresa está vacío en el 100% de las filas y NO debe usarse.
    assert "adm.HistorialEstado" in sql
    assert "Observaciones LIKE '%orporativo%'" in sql
    assert "hc.Estado = 1" in sql          # soft-delete también en el historial
    assert "IdEmpresa" not in sql
    assert "hc.IdOportunidad = op.Id" in sql


def test_es_corporativo_acepta_otra_expresion_de_id():
    sql = queries.sql_es_corporativo("q.IdOportunidad")
    assert "hc.IdOportunidad = q.IdOportunidad" in sql


def test_subquery_corporativas_para_joins():
    sq = queries.SQL_OPORTUNIDADES_CORPORATIVAS
    assert sq.startswith("(SELECT DISTINCT hc.IdOportunidad")
    assert "LIKE '%orporativo%'" in sq


# ─── max_cuota_efectiva ──────────────────────────────────────────────────────

def test_max_cuota_default_viene_de_config():
    assert queries.max_cuota_efectiva(None) == queries.MAX_CUOTA_USD
    assert queries.MAX_CUOTA_USD > 0


@pytest.mark.parametrize("valor", [0, -1, -1500.0, "0"])
def test_max_cuota_cero_o_negativo_desactiva(valor):
    assert queries.max_cuota_efectiva(valor) == 0.0


@pytest.mark.parametrize("valor", ["abc", None.__class__, object()])
def test_max_cuota_no_numerico_falla(valor):
    with pytest.raises(ValueError):
        queries.max_cuota_efectiva(valor)


@pytest.mark.parametrize("valor", [math.nan, math.inf, -math.inf])
def test_max_cuota_nan_inf_falla(valor):
    # El tope se interpola como literal en el SQL: NaN/inf romperían la query.
    with pytest.raises(ValueError):
        queries.max_cuota_efectiva(valor)


# ─── sql_pago_valido ─────────────────────────────────────────────────────────

def test_pago_valido_tope_o_corporativo():
    sql = queries.sql_pago_valido(1500)
    assert sql.startswith("(pago.Monto <= 1500.00 OR EXISTS")
    assert "orporativo" in sql
    assert sql.endswith(")")


def test_pago_valido_desactivado_es_tautologia():
    assert queries.sql_pago_valido(0) == "1=1"
    assert queries.sql_pago_valido(-5) == "1=1"


def test_pago_valido_respeta_alias():
    sql = queries.sql_pago_valido(1500, pago="pg", id_oportunidad="cp2.IdOportunidad")
    assert "pg.Monto <= 1500.00" in sql
    assert "hc.IdOportunidad = cp2.IdOportunidad" in sql
    assert "pago.Monto" not in sql


def test_pago_valido_formatea_dos_decimales():
    assert "<= 1234.50 OR" in queries.sql_pago_valido(1234.5)


# ─── sql_pagos_anomalos (lo que se EXCLUYE) ──────────────────────────────────

def test_pagos_anomalos_es_la_negacion_del_predicado():
    sql = queries.sql_pagos_anomalos(1500, "op.IdProducto = ?")
    assert "NOT (pago.Monto <= 1500.00 OR EXISTS" in sql
    assert "AND (op.IdProducto = ?)" in sql
    assert "ISNULL(SUM(pago.Monto), 0) AS MontoUSD" in sql
    # soft-delete en las tres tablas
    assert "pago.Estado = 1" in sql and "cp.Estado = 1" in sql and "op.Estado = 1" in sql


def test_pagos_anomalos_desactivado_no_cuenta_nada():
    # NOT 1=1 → 0 filas: coherente con un cobrado sin filtro.
    assert "NOT 1=1" in queries.sql_pagos_anomalos(0)


@pytest.mark.parametrize("builder, placeholders", [
    (queries.sql_pagos_anomalos_producto, 1),
    (queries.sql_pagos_anomalos_en_venta, 1),
    (queries.sql_pagos_anomalos_ventas_ventana, 2),
    (queries.sql_pagos_anomalos_desde, 1),
    (queries.sql_pagos_anomalos_cohorte, 2),
])
def test_scopes_de_anomalos_tienen_sus_params(builder, placeholders):
    sql = builder(1500)
    assert sql.count("?") == placeholders
    assert "orporativo" in sql


def test_pagos_anomalos_periodo_por_asesor_agrega_param():
    assert queries.sql_pagos_anomalos_periodo(1500).count("?") == 1
    sql = queries.sql_pagos_anomalos_periodo(1500, por_asesor=True)
    assert sql.count("?") == 2
    assert "h.IdPersonal = ?" in sql


# ─── Toda suma de pagos lleva el safeguard ───────────────────────────────────

@pytest.mark.parametrize("builder", [
    queries.sql_cobranza_cobrada,
    queries.sql_product_kpis,
    queries.sql_cobrado_asesor_x_producto,
    queries.sql_programas_top_ventas,
    queries.sql_cobrado_desde_por_producto,
    queries.sql_cobrado_cohorte_por_producto,
])
def test_builders_de_cobrado_incluyen_safeguard(builder):
    con = builder(1500)
    sin = builder(0)
    assert "pago.Monto <= 1500.00" in con and "orporativo" in con
    assert "pago.Monto <=" not in sin                 # 0 desactiva de verdad
    assert "SUM(pago.Monto)" in con                   # sigue sumando pagos


def test_constantes_por_default_llevan_safeguard():
    # Las constantes históricas se construyen con el default de config: ningún
    # script que las use por accidente queda sin el filtro.
    for name in ("SQL_COBRANZA_COBRADA", "SQL_PRODUCT_KPIS",
                 "SQL_COBRADO_ASESOR_X_PRODUCTO", "SQL_PROGRAMAS_TOP_VENTAS"):
        assert "orporativo" in getattr(queries, name), name


def test_safeguard_no_altera_los_placeholders():
    # El tope va como literal: el orden/cantidad de `?` de cada query no cambia
    # entre con y sin safeguard (los scripts pasan los mismos params).
    for builder in (queries.sql_cobranza_cobrada, queries.sql_product_kpis,
                    queries.sql_cobrado_asesor_x_producto, queries.sql_programas_top_ventas,
                    queries.sql_cobrado_desde_por_producto, queries.sql_cobrado_cohorte_por_producto):
        assert builder(1500).count("?") == builder(0).count("?"), builder.__name__
    assert queries.sql_product_kpis().count("?") == 7


def test_comprometido_portafolio_expone_corpventana():
    for name in ("SQL_COMPROMETIDO_COHORTE_POR_PRODUCTO", "SQL_COMPROMETIDO_VENTANA_POR_PRODUCTO"):
        sql = getattr(queries, name)
        assert "COUNT(DISTINCT CASE WHEN corp.EsCorp = 1 THEN op.Id END) AS CorpVentana" in sql, name
        # el flag va por OUTER APPLY correlado por IdOportunidad (P18: nada de EXISTS
        # dentro del agregado; P21: nada de recorrer HistorialEstado entera)
        assert queries.SQL_APPLY_ES_CORPORATIVO in sql, name
        assert "LEFT JOIN (SELECT DISTINCT hc.IdOportunidad" not in sql, name


def test_corporativas_por_producto_cuenta_solo_matriculadas():
    sql = queries.SQL_CORPORATIVAS_POR_PRODUCTO
    assert "h.IdEstado = 3" in sql
    assert "orporativo" in sql
    assert sql.count("?") == 1


# ─── CLI: nota estándar ──────────────────────────────────────────────────────

def test_nota_safeguard_con_exclusiones_menciona_corporativos():
    txt = cli.nota_safeguard(1500, 1, 48960.0, "pagos del curso")
    assert "EXCLUYERON 1 pago(s)" in txt
    assert "48,960.00 USD" in txt
    assert "pagos del curso" in txt
    assert "corporativos" in txt.lower()


def test_nota_safeguard_sin_exclusiones_y_desactivado():
    assert "0 pagos anómalos" in cli.nota_safeguard(1500, 0, 0.0)
    assert "DESACTIVADO" in cli.nota_safeguard(0, 0, 0.0)


def test_add_max_cuota_registra_flag_con_default_de_config():
    import argparse
    ap = argparse.ArgumentParser()
    cli.add_max_cuota(ap)
    assert ap.parse_args([]).max_cuota == queries.MAX_CUOTA_USD
    assert ap.parse_args(["--max-cuota", "0"]).max_cuota == 0.0
    assert ap.parse_args(["--max-cuota", "2500"]).max_cuota == 2500.0
