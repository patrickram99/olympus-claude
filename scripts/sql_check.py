#!/usr/bin/env python3
"""
sql_check.py — revisa SQL ad-hoc con el linter de lib/sqlguard.py SIN tocar la BD.

Bloquea (exit 2) toda query que lea una tabla grande (HistorialEstado,
Oportunidad, HistorialInteraccion, CobranzaPlan/Pago, PotencialCliente,
LinkedIn_Lead) sin un predicado selectivo (fecha / Id / FK vs literal, ? o
columna exterior) EN EL MISMO SCOPE donde la lee, y cualquier statement que no
sea un SELECT. Ver reglas R1-R3 en lib/sqlguard.py.

Uso:
  python scripts/sql_check.py "SELECT ... FROM adm.HistorialEstado he WHERE ..."
  python scripts/sql_check.py -f consulta.sql
  cat consulta.sql | python scripts/sql_check.py -
  python scripts/sql_check.py --hook        # modo hook PreToolUse de Claude Code
  --allow-heavy                             # solo reporta, exit 0 (bypass explícito)

Modo --hook: lee el JSON del hook por stdin (tool_name + tool_input), extrae el
SQL del campo `query` / `sql` / `statement` (o del primer string con SELECT) y
sale con 2 + mensaje en stderr para que Claude Code bloquee la llamada. Si el
input no trae SQL, deja pasar (exit 0).

Exit codes: 0 OK · 2 bloqueado o error de uso.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import sqlguard  # noqa: E402

for _stream in (sys.stdout, sys.stderr):  # consola cp1252 de Windows (ver lib/format.py)
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

_SQL_KEYS = ("query", "sql", "statement", "command")


def _extract_sql_from_hook(payload: dict) -> str | None:
    tool_input = payload.get("tool_input") or {}
    if isinstance(tool_input, dict):
        for k in _SQL_KEYS:
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                return v
        for v in tool_input.values():
            if isinstance(v, str) and re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|WITH)\b", v, re.I):
                return v
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Linter de SQL ad-hoc (sqlguard). No conecta a la BD.")
    ap.add_argument("sql", nargs="?", help="SQL literal, o '-' para leer de stdin")
    ap.add_argument("-f", "--file", help="Archivo .sql a revisar")
    ap.add_argument("--hook", action="store_true", help="Modo hook PreToolUse (JSON por stdin)")
    ap.add_argument("--allow-heavy", action="store_true",
                    help="Reporta las violaciones pero no bloquea (exit 0)")
    args = ap.parse_args()

    if args.hook:
        try:
            payload = json.load(sys.stdin)
        except (json.JSONDecodeError, OSError) as e:
            print(f"sql_check --hook: no pude leer el JSON del hook ({e}); dejo pasar", file=sys.stderr)
            return 0
        sql = _extract_sql_from_hook(payload)
        if not sql:
            return 0
        origen = payload.get("tool_name", "tool")
    elif args.file:
        sql = Path(args.file).read_text(encoding="utf-8")
        origen = args.file
    elif args.sql == "-":
        sql = sys.stdin.read()
        origen = "stdin"
    elif args.sql:
        sql = args.sql
        origen = "argumento"
    else:
        ap.print_usage(file=sys.stderr)
        return 2

    if not sqlguard.enabled():
        print("sqlguard: DESACTIVADO (SQLGUARD=off o config.toml); no se revisó nada", file=sys.stderr)
        return 0

    violations = sqlguard.check(sql)
    if not violations:
        print(f"sqlguard OK ({origen}): sin violaciones", file=sys.stderr)
        return 0

    print(f"sqlguard BLOQUEÓ el SQL de {origen}:", file=sys.stderr)
    for v in violations:
        print(f"  {v}", file=sys.stderr)
    print("  Regla: el filtro por fecha / producto / oportunidad va DENTRO del subquery que lee la "
          "tabla grande, antes de ROW_NUMBER()/GROUP BY, no en el WHERE exterior. "
          "Si de verdad necesitas el scan completo, pide autorización explícita al usuario "
          "y corre con --allow-heavy / allow_heavy=True.", file=sys.stderr)
    return 0 if args.allow_heavy else 2


if __name__ == "__main__":
    sys.exit(main())
