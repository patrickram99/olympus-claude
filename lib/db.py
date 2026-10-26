"""
DB connection helper for Olympus (capa de abstracción de proveedor).

El proveedor se elige con DB_DIALECT (default: mssql; postgres queda como stub
para la migración). Todo lo específico del proveedor — driver, connection
string, TLS/certificados, placeholders — vive en lib/db_backends/<dialecto>.py.

Loads .env from the skill root and exposes:
  - get_connection() -> DB-API connection
  - query(sql, params=None, allow_heavy=False) -> list[dict]
  - query_scalar(sql, params=None, allow_heavy=False) -> any
  - query_one(sql, params=None, allow_heavy=False) -> dict | None

Middleware (lib/sqlguard.py): en modo "adhoc" (default) toda query que NO
venga de un script curado de scripts/ pasa por el linter antes de ejecutarse
(bloquea scans completos de tablas grandes y cualquier cosa que no sea SELECT);
en modo "strict" también los scripts. Las queries lentas
(> [sqlguard].slow_query_warn_s) se reportan en stderr con su duración.
Bypass puntual: allow_heavy=True (queda avisado en stderr).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any, Iterable

from . import config, sqlguard
from .db_backends import get_backend

# El .env se carga en lib/__init__.py (cubre cualquier orden de imports de lib.*)

_backend = get_backend(os.environ.get("DB_DIALECT", "mssql"))

_connection = None


def get_connection():
    """Lazy singleton connection. Reconnects on next call if broken."""
    global _connection
    if _connection is None:
        _connection = _backend.connect()
    return _connection


_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = (_ROOT / "scripts").resolve()
_LIB_DIR = (_ROOT / "lib").resolve()


def _caller_is_curated() -> bool:
    """True si la llamada a query() viene de un script de scripts/ de la skill
    (SQL curado). Cualquier otro origen (Python improvisado, REPL, otro
    proyecto) se considera ad-hoc y pasa por el sqlguard."""
    f = sys._getframe(1)
    while f is not None:
        try:
            fn = Path(f.f_code.co_filename).resolve()
        except (OSError, ValueError):
            fn = Path(f.f_code.co_filename)
        if _LIB_DIR != fn.parent and _LIB_DIR not in fn.parents:
            return fn.parent == _SCRIPTS_DIR
        f = f.f_back
    return False


def _guard(sql: str, allow_heavy: bool) -> None:
    if sqlguard.mode() == "adhoc" and _caller_is_curated():
        return
    sqlguard.assert_safe(sql, allow_heavy=allow_heavy)


def _slow_warn_s() -> float:
    return config.get_float("sqlguard", "slow_query_warn_s", "SQLGUARD_SLOW_S", 5.0)


def query(sql: str, params: Iterable[Any] | None = None, allow_heavy: bool = False) -> list[dict]:
    """Run a SELECT and return all rows as a list of dicts.

    Pasa primero por el sqlguard (lanza SqlGuardError si una query ad-hoc
    recorrería una tabla grande sin predicado selectivo; los scripts curados
    de scripts/ quedan exentos en modo "adhoc"). Mide la duración y avisa en
    stderr si supera el umbral de query lenta.
    """
    _guard(sql, allow_heavy)
    conn = get_connection()
    cur = conn.cursor()
    t0 = time.perf_counter()
    cur.execute(_backend.translate_sql(sql), params or [])
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    cur.close()
    elapsed = time.perf_counter() - t0
    if elapsed > _slow_warn_s():
        print(f"sqlguard: query LENTA {elapsed:,.1f}s ({len(rows):,} filas): "
              f"{' '.join(sql.split())[:120]}...", file=sys.stderr)
    return rows


def query_scalar(sql: str, params: Iterable[Any] | None = None, allow_heavy: bool = False) -> Any:
    """Return the first cell of the first row, or None."""
    rows = query(sql, params, allow_heavy=allow_heavy)
    if not rows:
        return None
    return next(iter(rows[0].values()))


def query_one(sql: str, params: Iterable[Any] | None = None, allow_heavy: bool = False) -> dict | None:
    """Return the first row as a dict, or None."""
    rows = query(sql, params, allow_heavy=allow_heavy)
    return rows[0] if rows else None
