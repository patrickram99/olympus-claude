"""
Helpers compartidos de argparse para los scripts de la skill.

Centraliza validadores y (Fase 3) los nombres canónicos de parámetros con
alias retro-compatibles, para que todos los scripts expongan la misma interfaz.
"""
from __future__ import annotations

import argparse
import re
from datetime import date

TOP_MAX = 500  # cota superior de filas pedibles con --top

_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def iso_date(value: str) -> str:
    """
    Valida fechas YYYY-MM-DD en argparse (reemplaza los regex ad-hoc por script).
    Valida también los rangos (2026-13-99 pasaba el regex y reventaba en SQL).
    """
    if not _ISO_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"debe ser YYYY-MM-DD, recibido {value!r}")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"fecha inexistente: {value!r}")
    return value


# Nombres canónicos de parámetros (Fase 3 del plan de limpieza):
#   --periodo        últimos N días (entero)
#   --desde/--hasta  ventana de fechas ISO ([desde, hasta), hasta exclusivo)
#   --top            filas a mostrar (ver top_type)
# Los nombres históricos (--since) quedan como alias para no romper invocaciones.


def add_desde(ap: argparse.ArgumentParser, default: str | None = None,
              help_text: str = "Fecha inicio inclusiva (YYYY-MM-DD)") -> None:
    """Registra --desde con alias retro-compatible --since."""
    ap.add_argument("--desde", "--since", dest="desde", type=iso_date,
                    default=default, help=f"{help_text} (alias: --since)")


def add_moneda(ap: argparse.ArgumentParser) -> None:
    """
    Registra --moneda usd|pen. Default: config.toml [salida].moneda (decisión
    PM 2026-07-07: todo en USD). Los montos de la BD están en USD; 'pen'
    multiplica por [costos].usd_pen.
    """
    from . import config
    default = str(config.get("salida", "moneda", "MONEDA_SALIDA", "usd")).lower()
    ap.add_argument("--moneda", choices=["usd", "pen"], default=default,
                    help=f"Moneda de los montos (default: {default}, ver config.toml)")


def add_max_cuota(ap: argparse.ArgumentParser) -> None:
    """
    Registra --max-cuota, el safeguard de pagos compartido por TODOS los scripts
    que suman CobranzaPago.Monto. Default: config.toml [datos].max_cuota_usd
    (override .env MAX_CUOTA_USD). Un pago mayor al tope en una oportunidad NO
    corporativa es un error de registro y se excluye del cobrado; en ventas
    corporativas (varios alumnos en un solo pago; marca 'Corporativo' en
    HistorialEstado.Observaciones) el tope NO aplica. 0 desactiva el safeguard.
    El script debe pasar args.max_cuota a los builders de lib.queries
    (sql_product_kpis, sql_cobranza_cobrada, …) y reportar lo excluido con
    nota_safeguard().
    """
    from . import config
    default = config.get_float("datos", "max_cuota_usd", "MAX_CUOTA_USD", 1500.0)
    ap.add_argument("--max-cuota", type=float, default=default,
                    help=(f"Safeguard de pagos (default {default:,.0f} USD, config.toml): un "
                          "CobranzaPago.Monto mayor al tope se trata como error de registro y se "
                          "EXCLUYE del cobrado, SALVO en oportunidades corporativas (varios alumnos "
                          "en un solo pago; marca 'Corporativo' en el historial), donde el tope no "
                          "aplica. Lo excluido se reporta en stderr. 0 = desactivar."))


def nota_safeguard(max_cuota: float, n_anom: int, usd_anom: float, scope: str = "") -> str:
    """
    Línea estándar (stderr) con lo que el safeguard de pagos excluyó en el scope
    del reporte, o que está desactivado. Siempre aclara que los pagos corporativos
    grandes NO se excluyen, para que nadie los confunda con errores.
    """
    sc = f" · scope: {scope}" if scope else ""
    if max_cuota <= 0:
        return ">>> Safeguard --max-cuota DESACTIVADO: se incluyen pagos de cualquier monto."
    if n_anom:
        return (f">>> SAFEGUARD --max-cuota {max_cuota:,.0f} USD{sc}: se EXCLUYERON {n_anom} pago(s) "
                f"anómalo(s) por {usd_anom:,.2f} USD (pagos mayores al tope en oportunidades NO "
                f"corporativas = error de registro; corregir en la BD). Los pagos corporativos "
                f"(varios alumnos en un solo pago) NO se excluyen.")
    return (f">>> Safeguard --max-cuota {max_cuota:,.0f} USD activo{sc}: 0 pagos anómalos "
            f"(los pagos corporativos grandes se conservan).")


def factor_moneda(moneda: str, usd_pen: float) -> tuple[float, str]:
    """(multiplicador sobre montos USD de la BD, sufijo de columna 'USD'/'PEN')."""
    if moneda == "pen":
        return usd_pen, "PEN"
    return 1.0, "USD"


def resolver_producto(valor: str | int) -> dict:
    """
    Resuelve un producto por Id numérico o CodigoLanzamiento y devuelve
    {Id, Codigo, Nombre}. El código es el identificador que usa negocio
    (los Ids internos NO se muestran en las salidas); acepta código parcial
    si es inequívoco. Sale con exit 2 si no existe o es ambiguo.
    """
    import sys
    from . import db, queries

    valor = str(valor).strip()
    pid = int(valor) if valor.isdigit() else None
    row = db.query_one(queries.SQL_PRODUCTO_POR_ID_O_CODIGO, [pid, valor])
    if row:
        return row
    if pid is None:
        candidatos = db.query(queries.SQL_PRODUCTO_POR_CODIGO_LIKE, [f"%{valor}%"])
        if len(candidatos) == 1:
            return candidatos[0]
        if len(candidatos) > 1:
            lista = ", ".join(c["Codigo"] for c in candidatos[:8])
            print(f"ERROR: código '{valor}' es ambiguo ({len(candidatos)} productos): {lista} …",
                  file=sys.stderr)
            sys.exit(2)
    print(f"ERROR: producto '{valor}' no encontrado (ni como Id ni como CodigoLanzamiento).",
          file=sys.stderr)
    sys.exit(2)


def top_type(value: str) -> int:
    """Entero 1..TOP_MAX para --top (evita pedidos desmedidos a la BD)."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--top debe ser un entero, recibido {value!r}")
    if not 1 <= n <= TOP_MAX:
        raise argparse.ArgumentTypeError(f"--top debe estar entre 1 y {TOP_MAX}, recibido {n}")
    return n


def top_type_o_todas(value: str) -> int:
    """Como top_type pero acepta 0 = mostrar todas (para listados acotados)."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--top debe ser un entero, recibido {value!r}")
    if not 0 <= n <= TOP_MAX:
        raise argparse.ArgumentTypeError(f"--top debe estar entre 0 y {TOP_MAX} (0 = todas), recibido {n}")
    return n
