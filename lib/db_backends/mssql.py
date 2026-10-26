"""
Backend SQL Server (pyodbc). Proveedor actual de Olympus.

La configuración TLS (Encrypt / TrustServerCertificate) vive aquí: si cambia
el proveedor o el certificado del servidor, este es el único archivo a tocar.
"""
from __future__ import annotations

import os
import sys

import pyodbc

from .. import config


def _conn_str() -> str:
    server = os.environ.get("DB_SERVER")
    port = os.environ.get("DB_PORT", "1433")
    db = os.environ.get("DB_NAME")
    user = os.environ.get("DB_USER")
    pwd = os.environ.get("DB_PASSWORD")
    driver = os.environ.get("DB_DRIVER", "ODBC Driver 18 for SQL Server")
    encrypt = os.environ.get("DB_ENCRYPT", "yes")
    # El servidor usa certificado self-signed; mientras sea así se necesita
    # TrustServerCertificate=yes para conectar con Encrypt=yes.
    trust = os.environ.get("DB_TRUST_SERVER_CERT", "yes")
    missing = [k for k, v in {"DB_SERVER": server, "DB_NAME": db, "DB_USER": user, "DB_PASSWORD": pwd}.items() if not v]
    if missing:
        print(f"ERROR: faltan variables en .env: {', '.join(missing)}", file=sys.stderr)
        sys.exit(2)
    return (
        f"DRIVER={{{driver}}};"
        f"SERVER={server},{port};"
        f"DATABASE={db};"
        f"UID={user};"
        f"PWD={pwd};"
        f"Encrypt={encrypt};"
        f"TrustServerCertificate={trust};"
    )


def connect():
    """Abre la conexión y aplica los topes duros de sesión (capa 3 del sqlguard).

    - conn.timeout: pyodbc cancela cualquier query que supere N segundos
      (default [sqlguard].query_timeout_s = 120; env DB_QUERY_TIMEOUT_S).
    - SET QUERY_GOVERNOR_COST_LIMIT: SQL Server rechaza ANTES de ejecutar toda
      query cuyo costo estimado supere el límite (unidades = segundos estimados
      en la máquina de referencia del optimizador; 0 = sin límite). Default
      [sqlguard].query_cost_limit = 300; env DB_QUERY_COST_LIMIT. Solo requiere
      rol public. PENDIENTE de calibrar contra los scripts reales (2026-10-19).
    """
    conn = pyodbc.connect(_conn_str(), timeout=30)
    timeout_s = int(config.get_float("sqlguard", "query_timeout_s", "DB_QUERY_TIMEOUT_S", 120))
    if timeout_s > 0:
        conn.timeout = timeout_s
    cost_limit = int(config.get_float("sqlguard", "query_cost_limit", "DB_QUERY_COST_LIMIT", 300))
    if cost_limit > 0:
        cur = conn.cursor()
        cur.execute(f"SET QUERY_GOVERNOR_COST_LIMIT {cost_limit}")
        cur.close()
    return conn


def translate_sql(sql: str) -> str:
    """Las queries de la skill usan placeholders '?' (estilo pyodbc): sin cambios."""
    return sql
