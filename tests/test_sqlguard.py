"""
Tests de lib/sqlguard.py (middleware anti-scan) y su enganche en lib/db.py.
Puros, sin DB. Incluye como caso de regresión la query del incidente
2026-10-19 (ROW_NUMBER sobre toda adm.HistorialEstado con el filtro de fecha
en el scope exterior).
"""
from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib import db, queries, sqlguard

ROOT = Path(__file__).resolve().parent.parent

# La query del incidente: el filtro de FechaCreacion está FUERA del subquery
# que numera HistorialEstado -> numera ~1M filas y filtra después.
BAD_INCIDENT = """
SELECT p.CodigoLanzamiento AS Codigo, COUNT(*) AS Leads
FROM (
  SELECT he.IdOportunidad, he.IdEstado,
    ROW_NUMBER() OVER (PARTITION BY he.IdOportunidad ORDER BY he.FechaCreacion DESC, he.Id DESC) AS rn
  FROM adm.HistorialEstado he WHERE he.Estado = 1
) cur
INNER JOIN adm.Oportunidad op ON op.Id = cur.IdOportunidad AND op.Estado = 1
INNER JOIN adm.Producto p ON p.Id = op.IdProducto AND p.Estado = 1
WHERE cur.rn = 1 AND op.FechaCreacion >= '2026-10-01' AND op.FechaCreacion < '2026-10-20'
GROUP BY p.CodigoLanzamiento
"""

# La forma correcta: Oportunidad filtrada por fecha DENTRO del subquery, y
# HistorialEstado entra por el join indexado a esas oportunidades.
GOOD_FIXED = """
SELECT p.CodigoLanzamiento, cur.IdEstado, COUNT(*) AS N
FROM (
  SELECT he.IdOportunidad, he.IdEstado, op.IdProducto,
    ROW_NUMBER() OVER (PARTITION BY he.IdOportunidad ORDER BY he.FechaCreacion DESC, he.Id DESC) AS rn
  FROM adm.Oportunidad op
  INNER JOIN adm.HistorialEstado he ON he.IdOportunidad = op.Id AND he.Estado = 1
  WHERE op.Estado = 1 AND op.FechaCreacion >= '2026-10-01' AND op.FechaCreacion < '2026-10-20'
) cur
INNER JOIN adm.Producto p ON p.Id = cur.IdProducto AND p.Estado = 1
WHERE cur.rn = 1
GROUP BY p.CodigoLanzamiento, cur.IdEstado
"""


def rules(sql: str) -> list[str]:
    return [v.rule for v in sqlguard.check(sql)]


# ─── R2: predicado selectivo en el scope de la tabla grande ─────────────────

def test_incident_query_is_blocked_with_window_hint():
    v = sqlguard.check(BAD_INCIDENT)
    assert [x.rule for x in v] == ["R2"]
    assert "historialestado" in v[0].message
    assert "función de ventana" in v[0].message


def test_fixed_query_passes():
    assert sqlguard.check(GOOD_FIXED) == []


def test_join_only_is_not_a_filter():
    sql = "SELECT COUNT(*) FROM adm.HistorialEstado he JOIN adm.Oportunidad op ON he.IdOportunidad = op.Id"
    assert rules(sql) == ["R2"]


def test_non_sargable_column_does_not_count():
    assert rules("SELECT * FROM adm.HistorialEstado WHERE Estado = 1 AND IdEstado = 3") == ["R2"]
    assert rules("SELECT * FROM adm.HistorialEstado WHERE Observaciones LIKE '%orporativo%'") == ["R2"]


def test_param_placeholder_counts_as_selective():
    assert rules("SELECT * FROM adm.Oportunidad op WHERE op.IdProducto = ?") == []
    assert rules("SELECT * FROM adm.HistorialEstado WHERE FechaCreacion >= DATEADD(day, -30, GETDATE())") == []
    assert rules("SELECT * FROM adm.Oportunidad WHERE Id IN (1, 2, 3)") == []
    assert rules("SELECT * FROM adm.Oportunidad WHERE FechaCreacion BETWEEN ? AND ?") == []


def test_optional_param_pattern_of_funnel_estado_passes():
    # (? IS NULL OR op.IdProducto = ?) — patrón de SQL_FUNNEL_ESTADO_ACTUAL
    assert sqlguard.check(queries.SQL_FUNNEL_ESTADO_ACTUAL) == []


def test_correlated_subquery_outer_column_is_selective():
    sql = ("SELECT op.Id FROM adm.Oportunidad op WHERE op.IdProducto = ? AND EXISTS "
           "(SELECT 1 FROM adm.HistorialEstado hc WHERE hc.IdOportunidad = op.Id)")
    assert rules(sql) == []


def test_predicate_in_join_on_counts():
    sql = ("SELECT COUNT(*) FROM adm.Producto p "
           "JOIN adm.Oportunidad op ON op.IdProducto = p.Id AND op.FechaCreacion >= ?")
    assert rules(sql) == []


def test_join_to_filtered_derived_table_counts():
    # Patrón de sql_programas_top_ventas: la tabla grande entra por FK indexada
    # a una derivada ya filtrada (que se revisa en su propio scope).
    sql = ("SELECT SUM(cp.Total) FROM "
           "(SELECT op.Id AS IdOportunidad FROM adm.Oportunidad op WHERE op.FechaCreacion >= ?) q "
           "JOIN adm.CobranzaPlan cp ON cp.IdOportunidad = q.IdOportunidad "
           "LEFT JOIN adm.CobranzaPago pago ON pago.IdCobranzaPlan = cp.Id")
    assert rules(sql) == []
    # ...pero si la derivada hace scan completo, cae en SU scope.
    sql_bad = sql.replace("WHERE op.FechaCreacion >= ?", "WHERE op.Estado = 1")
    assert rules(sql_bad) == ["R2"]


def test_outer_apply_correlated_passes():
    # El contenedor Lateral (scope UDTF) hereda las fuentes exteriores sin leer nada;
    # el SELECT interno correlado por IdOportunidad es el que se revisa.
    sql = """
    SELECT op.IdProducto, COUNT(DISTINCT CASE WHEN c.EsCorp = 1 THEN op.Id END)
    FROM adm.Oportunidad op
    OUTER APPLY (SELECT TOP 1 1 AS EsCorp FROM adm.HistorialEstado hc
                 WHERE hc.IdOportunidad = op.Id AND hc.Observaciones LIKE '%orporativo%') c
    WHERE op.FechaCreacion >= ? GROUP BY op.IdProducto"""
    assert sqlguard.check(sql) == []


def test_outer_apply_uncorrelated_inner_is_blocked():
    sql = """
    SELECT op.Id FROM adm.Oportunidad op
    OUTER APPLY (SELECT TOP 1 1 AS x FROM adm.HistorialEstado hc WHERE hc.Observaciones LIKE '%x%') c
    WHERE op.FechaCreacion >= ?"""
    v = sqlguard.check(sql)
    assert len(v) == 1 and "historialestado" in v[0].message


def test_is_not_null_is_not_selective():
    # `IdPersonal IS NOT NULL` cubre casi toda HistorialEstado: no salva el scope.
    sql = "SELECT IdPersonal, COUNT(*) FROM adm.HistorialEstado he WHERE he.Estado = 1 AND he.IdPersonal IS NOT NULL GROUP BY IdPersonal"
    assert sqlguard.check(sql)
    assert sqlguard.check("SELECT COUNT(*) FROM adm.HistorialEstado he WHERE he.IdPersonal IS NULL")


def test_join_to_small_real_table_is_not_a_filter():
    # Producto es chica, pero Producto × Oportunidad sigue recorriendo toda Oportunidad.
    sql = "SELECT COUNT(*) FROM adm.Producto p JOIN adm.Oportunidad op ON op.IdProducto = p.Id"
    assert rules(sql) == ["R2"]


def test_small_tables_are_free():
    assert rules("SELECT * FROM adm.Personal WHERE Estado = 1") == []
    assert rules("SELECT COUNT(*) FROM adm.Producto") == []


def test_each_scope_checked_independently():
    # Scope exterior bien filtrado no salva al subquery interior sin filtro.
    sql = ("SELECT * FROM (SELECT IdOportunidad FROM adm.HistorialEstado WHERE IdEstado = 3) x "
           "JOIN adm.Oportunidad op ON op.Id = x.IdOportunidad WHERE op.FechaCreacion >= ?")
    v = sqlguard.check(sql)
    assert [x.rule for x in v] == ["R2"]
    assert "IdEstado = 3" in v[0].scope_sql


def test_cte_scope_checked():
    sql = ("WITH m AS (SELECT IdOportunidad FROM adm.HistorialEstado WHERE Estado = 1) "
           "SELECT COUNT(*) FROM m")
    assert rules(sql) == ["R2"]


# ─── R1: solo SELECT ────────────────────────────────────────────────────────

@pytest.mark.parametrize("sql", [
    "UPDATE adm.Oportunidad SET Estado = 0 WHERE Id = 1",
    "DELETE FROM adm.HistorialEstado WHERE Id = 1",
    "INSERT INTO adm.Oportunidad (Id) VALUES (1)",
    "DROP TABLE adm.HistorialEstado",
    "SELECT 1; SELECT 2",
])
def test_non_select_or_multi_statement_blocked(sql):
    assert rules(sql) == ["R1"]


def test_declare_prefix_allowed():
    # Idioma de sql_programas_top_ventas: DECLARE @desde date = ?; SELECT ...
    assert rules("DECLARE @d date = ?; SELECT * FROM adm.Oportunidad WHERE FechaCreacion >= @d") == []


# ─── R3: parseo ─────────────────────────────────────────────────────────────

def test_unparsable_sql_blocked():
    assert rules("SELECT FROM WHERE (((") == ["R3"]
    assert rules("") == ["R3"]


# ─── assert_safe / bypass ───────────────────────────────────────────────────

def test_assert_safe_raises_with_detail():
    with pytest.raises(sqlguard.SqlGuardError) as ei:
        sqlguard.assert_safe(BAD_INCIDENT)
    assert "R2" in str(ei.value) and "allow_heavy" in str(ei.value)
    assert ei.value.violations[0].rule == "R2"


def test_allow_heavy_bypasses_with_warning(capsys):
    sqlguard.assert_safe(BAD_INCIDENT, allow_heavy=True)
    assert "BYPASS" in capsys.readouterr().err


def test_env_off_disables(monkeypatch, capsys):
    monkeypatch.setenv("SQLGUARD", "off")
    sqlguard.assert_safe(BAD_INCIDENT)
    assert "DESACTIVADO" in capsys.readouterr().err


# ─── Enganche en lib.db: ad-hoc bloqueado, scripts curados exentos ──────────

class _FakeCursor:
    description = [("N",)]

    def execute(self, sql, params):
        self.sql = sql

    def fetchall(self):
        return [(1,)]

    def close(self):
        pass


class _FakeConn:
    def cursor(self):
        return _FakeCursor()


@pytest.fixture
def fake_db(monkeypatch):
    monkeypatch.setattr(db, "get_connection", lambda: _FakeConn())
    monkeypatch.delenv("SQLGUARD", raising=False)
    monkeypatch.delenv("SQLGUARD_MODE", raising=False)


def test_db_query_blocks_adhoc_caller(fake_db):
    # Este test NO vive en scripts/ -> es un caller ad-hoc.
    with pytest.raises(sqlguard.SqlGuardError):
        db.query(BAD_INCIDENT)


def test_db_query_passes_safe_adhoc(fake_db):
    assert db.query(GOOD_FIXED) == [{"N": 1}]


def _run_as_if_from_scripts(sql: str):
    """Ejecuta db.query(sql) con un frame cuyo filename vive en scripts/."""
    code = compile("rows = db.query(sql)", str(ROOT / "scripts" / "_fake_curated.py"), "exec")
    ns = {"db": db, "sql": sql}
    exec(code, ns)
    return ns["rows"]


def test_db_query_trusts_curated_scripts_in_adhoc_mode(fake_db):
    assert sqlguard.mode() == "adhoc"
    assert _run_as_if_from_scripts(BAD_INCIDENT) == [{"N": 1}]


def test_db_query_strict_mode_checks_scripts_too(fake_db, monkeypatch):
    monkeypatch.setenv("SQLGUARD_MODE", "strict")
    with pytest.raises(sqlguard.SqlGuardError):
        _run_as_if_from_scripts(BAD_INCIDENT)


def test_db_query_allow_heavy_for_adhoc(fake_db, capsys):
    assert db.query(BAD_INCIDENT, allow_heavy=True) == [{"N": 1}]
    assert "BYPASS" in capsys.readouterr().err


# ─── Auditoría de SQL curado (lib/queries.py) ───────────────────────────────

# Queries curadas que hoy hacen scans completos de una tabla grande (inventario de la
# auditoría 2026-10-26, ver references/auditoria_scans_2026-10-26.md: la mayoría son
# arreglables, unas pocas son agregados all-time por diseño). Están exentas en modo
# "adhoc"; esta lista es el inventario para ir bajándolo. Si agregas una query nueva a lib/queries.py que falle el
# guard, NO la agregues aquí sin justificar el scan completo.
KNOWN_HEAVY_CURATED = {
    "SQL_LEADS_PRODUCTO_POR_ASESOR_TODOS",
    "SQL_LEADS_TOTAL_POR_ASESOR",
    "sql_cohort_leads",
    "sql_cohort_matriculas",
    "sql_time_to_first_sale",
}
# Fragmentos (no statements completos): no se ejecutan solos.
SQL_FRAGMENTS = {"SQL_OPORTUNIDADES_CORPORATIVAS", "SQL_APPLY_ES_CORPORATIVO"}


def test_curated_queries_inventory():
    flagged = set()
    for name in dir(queries):
        obj = getattr(queries, name)
        if name.startswith("SQL_") and isinstance(obj, str) and name not in SQL_FRAGMENTS:
            if sqlguard.check(obj):
                flagged.add(name)
        elif name.startswith("sql_") and callable(obj):
            sig = inspect.signature(obj)
            if any(p.default is p.empty for p in sig.parameters.values()):
                continue
            out = obj()
            if isinstance(out, str) and not out.lstrip().upper().startswith(("SELECT", "WITH", "DECLARE")):
                continue  # fragmento (EXISTS (...), predicado)
            if isinstance(out, str) and sqlguard.check(out):
                flagged.add(name)
    new = flagged - KNOWN_HEAVY_CURATED
    assert not new, f"SQL curado nuevo con scan completo (justificar o arreglar): {sorted(new)}"


# ─── CLI / hook ─────────────────────────────────────────────────────────────

def _run_cli(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "sql_check.py"), *args],
                          input=stdin, capture_output=True, text=True, encoding="utf-8", cwd=ROOT)


def test_cli_blocks_bad_sql_exit_2():
    r = _run_cli([BAD_INCIDENT])
    assert r.returncode == 2 and "R2" in r.stderr


def test_cli_passes_good_sql():
    r = _run_cli([GOOD_FIXED])
    assert r.returncode == 0


def test_cli_allow_heavy_exit_0():
    r = _run_cli(["--allow-heavy", BAD_INCIDENT])
    assert r.returncode == 0 and "R2" in r.stderr


def test_hook_mode_blocks_mcp_query():
    payload = json.dumps({"tool_name": "mcp__mssql__execute_sql", "tool_input": {"query": BAD_INCIDENT}})
    r = _run_cli(["--hook"], stdin=payload)
    assert r.returncode == 2 and "BLOQUEÓ" in r.stderr


def test_hook_mode_passes_good_and_ignores_non_sql():
    payload = json.dumps({"tool_name": "mcp__mssql__execute_sql", "tool_input": {"query": GOOD_FIXED}})
    assert _run_cli(["--hook"], stdin=payload).returncode == 0
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}})
    assert _run_cli(["--hook"], stdin=payload).returncode == 0
