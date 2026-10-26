"""
SQL guard: middleware estático que revisa una query ANTES de mandarla a la BD.

Motivación (incidente 2026-10-19): una query ad-hoc numeró con ROW_NUMBER() toda
adm.HistorialEstado (~1M transiciones) porque el filtro de fecha quedó en el
scope EXTERIOR, después de la función de ventana. El patrón correcto es poner el
predicado selectivo (fecha / producto / oportunidad) en el MISMO scope donde se
lee la tabla grande, para que el índice recorte antes de numerar o agregar.

Reglas (cada scope = SELECT, subquery, CTE o rama de UNION):
  R1  Solo SELECT (opcionalmente precedido de DECLARE @x = ?; como hacen varias
      queries curadas). Nada de INSERT/UPDATE/DELETE/DDL ni varios SELECT.
  R2  Todo scope que lea una TABLA GRANDE directamente debe tener al menos un
      PREDICADO SELECTIVO en su WHERE o en un JOIN ... ON: una columna sargable
      (índice/PK/FK/fecha) de una tabla grande del scope comparada contra un
      literal, un parámetro (?), un subquery o una columna de un scope exterior
      (subquery correlacionado). También cuenta un JOIN ... ON en el que la
      columna sargable se iguala a una columna de una TABLA DERIVADA o CTE del
      mismo scope (la derivada ya se revisó en su propio scope y es la que
      "maneja" el acceso por índice). Una comparación columna-columna entre dos
      TABLAS reales del mismo scope es un join sin filtro y NO cuenta — aunque
      la otra tabla sea chica (Producto × Oportunidad = scan de Oportunidad).
  R3  Si el SQL no se puede parsear, se bloquea (no adivinamos).

Modo ([sqlguard].mode en config.toml / SQLGUARD_MODE):
  "adhoc"  (default) lib.db aplica el guard solo al SQL que NO viene de scripts/
           de la skill (Python improvisado); el MCP mssql lo cubre el hook
           PreToolUse (scripts/sql_check.py --hook).
  "strict" lib.db lo aplica también a los scripts curados (auditoría).

Bypass explícito: `assert_safe(sql, allow_heavy=True)` / `db.query(..., allow_heavy=True)`
o `SQLGUARD=off` en el entorno. Ambos dejan aviso en stderr.

Uso programático:
    from lib import sqlguard
    sqlguard.assert_safe(sql)            # lanza SqlGuardError con el detalle
    sqlguard.check(sql) -> list[Violation]

CLI: scripts/sql_check.py (archivo, stdin o hook de Claude Code).
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from . import config

DIALECT = "tsql"

# Tablas grandes (esquema.tabla en minúsculas) -> columnas sargables (minúsculas).
# Criterio: PK, FKs con índice y columnas de fecha. NO incluye IdEstado, Estado,
# Observaciones ni contadores: filtrar solo por ellos recorre la tabla entera.
BIG_TABLES: dict[str, frozenset[str]] = {
    "adm.historialestado": frozenset({"id", "idoportunidad", "idpersonal", "fechacreacion"}),
    "adm.oportunidad": frozenset({"id", "idproducto", "idpersonal", "idpotencialcliente", "fechacreacion"}),
    "adm.historialinteraccion": frozenset({"id", "idoportunidad", "idpersonal", "fechacreacion"}),
    "adm.cobranzaplan": frozenset({"id", "idoportunidad", "idproducto", "fechainicio"}),
    "adm.cobranzapago": frozenset({"id", "idcobranzaplan", "fechapago"}),
    "adm.potencialcliente": frozenset({"id", "idpersona"}),
    "adm.linkedin_lead": frozenset({"id", "campaignid", "email", "createdat", "fechacreacion"}),
}

# IS NULL / IS NOT NULL NO cuentan: `IdPersonal IS NOT NULL` cubre casi toda la tabla
# (bug detectado en la auditoría 2026-10-26: 7 queries pasaban solo por eso).
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In)


@dataclass(frozen=True)
class Violation:
    rule: str
    message: str
    scope_sql: str = ""

    def __str__(self) -> str:
        s = f"[{self.rule}] {self.message}"
        if self.scope_sql:
            s += f"\n    scope: {self.scope_sql}"
        return s


class SqlGuardError(ValueError):
    def __init__(self, violations: list[Violation], sql: str = ""):
        self.violations = violations
        self.sql = sql
        lines = ["SQL bloqueado por sqlguard (lib/sqlguard.py):"]
        lines += [f"  {v}" for v in violations]
        lines.append("  Corrige el predicado o, si de verdad necesitas el scan completo, "
                     "pasa allow_heavy=True / --allow-heavy (queda registrado en stderr).")
        super().__init__("\n".join(lines))


def mode() -> str:
    m = str(config.get("sqlguard", "mode", "SQLGUARD_MODE", "adhoc")).strip().lower()
    return m if m in {"adhoc", "strict"} else "adhoc"


def enabled() -> bool:
    env = os.environ.get("SQLGUARD", "").strip().lower()
    if env in {"off", "0", "false", "no"}:
        return False
    return bool(config.get("sqlguard", "enabled", None, True))


# ─── helpers ────────────────────────────────────────────────────────────────

def _table_key(t: exp.Table) -> str:
    db = (t.db or "").lower()
    name = (t.name or "").lower()
    return f"{db}.{name}" if db else name


def _big_sources(scope) -> dict[str, str]:
    """alias -> clave de tabla grande, para las tablas grandes leídas directamente en el scope."""
    out: dict[str, str] = {}
    for alias, source in scope.sources.items():
        if isinstance(source, exp.Table):
            key = _table_key(source)
            if key in BIG_TABLES:
                out[alias.lower()] = key
    return out


def _is_constant_side(node: exp.Expression, scope, local_aliases: set[str]) -> bool:
    """True si el lado de la comparación NO es una columna del mismo scope
    (literal, ?, subquery, función de literales, columna exterior...)."""
    if node is None:
        return False
    if isinstance(node, (exp.Literal, exp.Placeholder, exp.Parameter, exp.Null,
                         exp.Boolean, exp.Subquery, exp.Select, exp.Tuple)):
        return True
    if isinstance(node, exp.Column):
        tbl = (node.table or "").lower()
        if tbl and tbl not in local_aliases:
            return True  # referencia a un scope exterior (subquery correlacionado)
        return False
    # Expresión compuesta (CAST, DATEADD(GETDATE()), CONVERT, ...): constante si
    # no contiene columnas locales.
    for col in node.find_all(exp.Column):
        tbl = (col.table or "").lower()
        if not tbl or tbl in local_aliases:
            return False
    return True


def _selective_predicate(pred: exp.Expression, scope, big: dict[str, str]) -> bool:
    """¿Hay en `pred` una comparación columna-sargable-de-tabla-grande vs constante?"""
    local_aliases = {a.lower() for a in scope.sources.keys()}
    for cmp in pred.find_all(*_COMPARISONS):
        cols = [c for c in cmp.find_all(exp.Column)]
        for col in cols:
            alias = (col.table or "").lower()
            name = col.name.lower()
            if alias:
                key = big.get(alias)
                if not key or name not in BIG_TABLES[key]:
                    continue
            else:
                # Columna sin alias: cuenta si alguna tabla grande del scope la tiene.
                if not any(name in BIG_TABLES[k] for k in big.values()):
                    continue
            # La columna es sargable: ¿el otro lado es constante/param/exterior?
            if isinstance(cmp, exp.Between):
                others = [cmp.args.get("low"), cmp.args.get("high")]
            elif isinstance(cmp, exp.In):
                others = list(cmp.expressions) or [cmp.args.get("query")]
            else:
                others = [cmp.expression if cmp.this is col or col in cmp.this.find_all(exp.Column) else cmp.this]
            if any(_is_constant_side(o, scope, local_aliases) for o in others if o is not None):
                return True
            if any(_is_derived_column(o, scope) for o in others if o is not None):
                return True
    return False


def _is_derived_column(node: exp.Expression, scope) -> bool:
    """True si `node` es una columna de una tabla derivada / CTE del scope
    (fuente de tipo Scope, no exp.Table): join manejado por un set ya filtrado."""
    if not isinstance(node, exp.Column):
        return False
    alias = (node.table or "").lower()
    if not alias:
        return False
    src = {k.lower(): v for k, v in scope.sources.items()}.get(alias)
    return isinstance(src, Scope)


def _scope_predicates(scope) -> list[exp.Expression]:
    e = scope.expression
    preds: list[exp.Expression] = []
    where = e.args.get("where")
    if where is not None:
        preds.append(where.this)
    for j in e.args.get("joins") or []:
        on = j.args.get("on")
        if on is not None:
            preds.append(on)
    return preds


def _short(sql: str, n: int = 160) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= n else s[: n - 3] + "..."


# ─── API ────────────────────────────────────────────────────────────────────

def check(sql: str) -> list[Violation]:
    """Devuelve la lista de violaciones (vacía = OK). No toca la BD."""
    violations: list[Violation] = []
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except (ParseError, SqlglotError) as e:
        return [Violation("R3", f"no se pudo parsear el SQL ({_short(str(e), 200)})")]
    if not statements:
        return [Violation("R3", "SQL vacío")]
    # DECLARE @desde date = ?; ... SELECT es un idioma T-SQL legítimo de la skill.
    rest = [s for s in statements if not isinstance(s, exp.Declare)]
    if len(rest) > 1:
        return [Violation("R1", f"{len(rest)} statements (sin contar DECLARE) en una sola llamada; manda uno por vez")]
    if not rest:
        return [Violation("R1", "solo DECLARE, sin SELECT")]
    stmt = rest[0]
    if not isinstance(stmt, (exp.Select, exp.Union)):
        return [Violation("R1", f"solo se permite SELECT; recibí {type(stmt).__name__.upper()}")]

    try:
        scopes = list(traverse_scope(stmt))
    except SqlglotError as e:
        return [Violation("R3", f"no se pudo resolver los scopes ({_short(str(e), 200)})")]

    for scope in scopes:
        # Un OUTER/CROSS APPLY (exp.Lateral, scope UDTF) es solo el contenedor: no lee
        # tablas por sí mismo, hereda las fuentes exteriores como lateral_sources y
        # su SELECT interno ya se revisa como scope propio (correlado o no).
        if not isinstance(scope.expression, (exp.Select, exp.Union)):
            continue
        big = _big_sources(scope)
        if not big:
            continue
        preds = _scope_predicates(scope)
        if any(_selective_predicate(p, scope, big) for p in preds):
            continue
        tablas = ", ".join(sorted({f"{k} ({a})" for a, k in big.items()}))
        cols = " / ".join(sorted({f"{k}: {', '.join(sorted(BIG_TABLES[k]))}" for k in set(big.values())}))
        has_window = any(True for _ in scope.expression.find_all(exp.Window))
        extra = " El scope tiene una función de ventana: numeraría la tabla completa." if has_window else ""
        violations.append(Violation(
            "R2",
            f"scope lee {tablas} sin predicado selectivo (columna sargable vs literal/?/exterior) "
            f"en su WHERE o JOIN ON.{extra} Sargables: {cols}",
            _short(scope.expression.sql(dialect=DIALECT)),
        ))
    return violations


def assert_safe(sql: str, allow_heavy: bool = False) -> None:
    """Lanza SqlGuardError si la query viola alguna regla. No toca la BD."""
    if not enabled():
        print("sqlguard: DESACTIVADO por SQLGUARD=off / config.toml", file=sys.stderr)
        return
    violations = check(sql)
    if not violations:
        return
    if allow_heavy:
        print("sqlguard: BYPASS allow_heavy — la query viola:", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        return
    raise SqlGuardError(violations, sql)
