#!/usr/bin/env python3
"""
LinkedIn Marketing API: campañas y gasto de las cuentas publicitarias de IESL/IMB.

Complementa a linkedin_campanas.py (que lee FormNames desde Olympus): este script va
DIRECTO a la API de LinkedIn con el token del proyecto Agente de Ventas (tabla
linkedin_auth de su base Neon), para nombres reales de campañas, estado, gasto,
impresiones, clicks, CTR y CPC.

Credenciales (en el .env de la skill):
  LINKEDIN_ACCESS_TOKEN   token OAuth (lo trae/renueva scripts/linkedin_token_sync.cjs)
  LINKEDIN_API_VERSION    version mensual activa (LinkedIn retira las de >12 meses)
  LINKEDIN_AD_ACCOUNT_ID  cuenta por defecto
Si la API responde 401/expirado:  node scripts/linkedin_token_sync.cjs

Uso:
  python scripts/linkedin_ads.py campaigns [--account 517816687] [--buscar IESLDATOS]
  python scripts/linkedin_ads.py spend [--days 45] [--prefix IESLDATOS] [--fmt csv -o gasto.csv]
      spend: gasto+KPIs por campaña (adAnalytics pivot CAMPAIGN). --prefix filtra
      campañas cuyo nombre EMPIEZA con el código marketing (convención IESL).
  python scripts/linkedin_ads.py pivot --by pais [--prefix IESLDATOS] [--campaign 820600813]
      pivot: gasto, impresiones, clicks, CTR, leads (oneClickLeads) y CPL por
      pais | seniority | funcion | dispositivo | creativo, para las campañas del
      --prefix (o una sola con --campaign). País se resuelve vía /v2/geo; seniority
      y función usan el catálogo estándar de LinkedIn (ids fijos).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

from lib.format import output

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

API = "https://api.linkedin.com"


def _headers() -> dict:
    token = os.getenv("LINKEDIN_ACCESS_TOKEN")
    if not token:
        sys.exit("Falta LINKEDIN_ACCESS_TOKEN en el .env — corre: node scripts/linkedin_token_sync.cjs")
    return {
        "Authorization": f"Bearer {token}",
        "LinkedIn-Version": os.getenv("LINKEDIN_API_VERSION", "202610"),
        "X-Restli-Protocol-Version": "2.0.0",
    }


def _get(path_and_query: str) -> dict:
    req = urllib.request.Request(API + path_and_query, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:300]
        if e.code in (401, 403):
            sys.exit(f"LinkedIn API {e.code} (token vencido o sin permisos). "
                     f"Refresca con: node scripts/linkedin_token_sync.cjs\n{body}")
        sys.exit(f"LinkedIn API {e.code}: {body}")


def fetch_campaigns(account: str) -> list[dict]:
    data = _get(f"/rest/adAccounts/{account}/adCampaigns?q=search&pageSize=1000")
    return [{"Id": str(c["id"]), "Campana": c.get("name", ""), "Estado": c.get("status", "")}
            for c in data.get("elements", [])]


def fetch_spend(account: str, days: int) -> dict[str, dict]:
    start, end = date.today() - timedelta(days=days), date.today()
    fmt = lambda d: f"(day:{d.day},month:{d.month},year:{d.year})"
    acct = urllib.parse.quote(f"urn:li:sponsoredAccount:{account}", safe="")
    data = _get(
        f"/rest/adAnalytics?q=analytics&pivot=CAMPAIGN&timeGranularity=ALL"
        f"&dateRange=(start:{fmt(start)},end:{fmt(end)})&accounts=List({acct})"
        f"&fields=costInLocalCurrency,impressions,clicks,pivotValues"
    )
    out = {}
    for el in data.get("elements", []):
        urn = (el.get("pivotValues") or [""])[0]
        cid = "".join(ch for ch in urn if ch.isdigit())
        if cid:
            out[cid] = {
                "Gasto": round(float(el.get("costInLocalCurrency", 0) or 0), 2),
                "Impresiones": int(el.get("impressions", 0) or 0),
                "Clicks": int(el.get("clicks", 0) or 0),
            }
    return out


PIVOTS = {
    "pais": "MEMBER_COUNTRY_V2",
    "seniority": "MEMBER_SENIORITY",
    "funcion": "MEMBER_JOB_FUNCTION",
    "dispositivo": "IMPRESSION_DEVICE_TYPE",
    "creativo": "CREATIVE",
}

# Catálogos estándar de LinkedIn (no hay endpoint público para resolverlos).
SENIORITY = {"1": "Unpaid", "2": "Training", "3": "Entry", "4": "Senior", "5": "Manager",
             "6": "Director", "7": "Owner", "8": "Partner", "9": "CXO", "10": "VP"}
FUNCTION = {"1": "Accounting", "2": "Administrative", "3": "Arts and Design",
            "4": "Business Development", "5": "Community and Social Services", "6": "Consulting",
            "7": "Education", "8": "Engineering", "9": "Entrepreneurship", "10": "Finance",
            "11": "Healthcare Services", "12": "Human Resources", "13": "Information Technology",
            "14": "Legal", "15": "Marketing", "16": "Media and Communication",
            "17": "Military and Protective Services", "18": "Operations", "19": "Product Management",
            "20": "Program and Project Management", "21": "Purchasing", "22": "Quality Assurance",
            "23": "Real Estate", "24": "Research", "25": "Sales", "26": "Support"}


def _urn_id(urn: str) -> str:
    return "".join(ch for ch in urn if ch.isdigit())


def fetch_pivot(campaign_ids: list[str], pivot: str, days: int) -> list[dict]:
    """adAnalytics con pivot arbitrario, restringido a un set de campañas."""
    start, end = date.today() - timedelta(days=days), date.today()
    fmt = lambda d: f"(day:{d.day},month:{d.month},year:{d.year})"
    camps = "List(" + ",".join(
        urllib.parse.quote(f"urn:li:sponsoredCampaign:{c}", safe="") for c in campaign_ids) + ")"
    data = _get(
        f"/rest/adAnalytics?q=analytics&pivot={pivot}&timeGranularity=ALL"
        f"&dateRange=(start:{fmt(start)},end:{fmt(end)})&campaigns={camps}"
        f"&fields=costInLocalCurrency,impressions,clicks,oneClickLeads,oneClickLeadFormOpens,pivotValues"
    )
    rows = []
    for el in data.get("elements", []):
        pv = (el.get("pivotValues") or [""])[0]
        rows.append({
            "Clave": pv,
            "Gasto": round(float(el.get("costInLocalCurrency", 0) or 0), 2),
            "Impresiones": int(el.get("impressions", 0) or 0),
            "Clicks": int(el.get("clicks", 0) or 0),
            "Leads": int(el.get("oneClickLeads", 0) or 0),
            "Aperturas": int(el.get("oneClickLeadFormOpens", 0) or 0),
        })
    return rows


def resolve_geo(ids: list[str]) -> dict[str, str]:
    out = {}
    for i in range(0, len(ids), 50):
        data = _get(f"/v2/geo?ids=List({','.join(ids[i:i+50])})")
        for k, v in data.get("results", {}).items():
            out[k] = (v.get("defaultLocalizedName") or {}).get("value", k)
    return out


def main():
    ap = argparse.ArgumentParser(description="Campañas y gasto vía LinkedIn Marketing API")
    ap.add_argument("cmd", choices=["campaigns", "spend", "pivot"])
    ap.add_argument("--by", choices=sorted(PIVOTS), default="pais", help="pivot: dimensión")
    ap.add_argument("--campaign", help="pivot: limitar a UNA campaña (id)")
    ap.add_argument("--account", default=os.getenv("LINKEDIN_AD_ACCOUNT_ID"),
                    help="ID de la cuenta publicitaria (default: LINKEDIN_AD_ACCOUNT_ID del .env)")
    ap.add_argument("--buscar", help="Filtrar campañas cuyo nombre contenga este texto")
    ap.add_argument("--prefix", help="spend: solo campañas cuyo nombre EMPIEZA con este código marketing")
    ap.add_argument("--days", type=int, default=45, help="spend: ventana de gasto en días (default 45)")
    ap.add_argument("--fmt", choices=["table", "csv", "json"], default="table")
    ap.add_argument("-o", "--output")
    args = ap.parse_args()

    if not args.account:
        sys.exit("Indica --account o define LINKEDIN_AD_ACCOUNT_ID en el .env")

    campaigns = fetch_campaigns(args.account)
    if args.buscar:
        campaigns = [c for c in campaigns if args.buscar.upper() in c["Campana"].upper()]

    if args.cmd == "campaigns":
        print(f"\n>>> {len(campaigns)} campañas · cuenta {args.account}\n", file=sys.stderr)
        output(campaigns, fmt=args.fmt, out_path=args.output)
        return

    if args.cmd == "pivot":
        if args.campaign:
            targets = [args.campaign]
        else:
            targets = [c["Id"] for c in campaigns
                       if not args.prefix or c["Campana"].strip().upper().startswith(args.prefix.upper())]
        if not targets:
            sys.exit("pivot: ninguna campaña coincide (revisa --prefix / --campaign)")
        rows = fetch_pivot(targets, PIVOTS[args.by], args.days)
        if args.by == "pais":
            names = resolve_geo([_urn_id(r["Clave"]) for r in rows if _urn_id(r["Clave"])])
        elif args.by == "seniority":
            names = SENIORITY
        elif args.by == "funcion":
            names = FUNCTION
        else:
            names = {}
        for r in rows:
            key = _urn_id(r["Clave"]) if r["Clave"].startswith("urn:") else r["Clave"]
            r["Segmento"] = names.get(key, key)
            r["CTR%"] = round(100.0 * r["Clicks"] / r["Impresiones"], 2) if r["Impresiones"] else None
            r["CPL"] = round(r["Gasto"] / r["Leads"], 3) if r["Leads"] else None
            r["Lead/Apertura%"] = round(100.0 * r["Leads"] / r["Aperturas"], 1) if r["Aperturas"] else None
            del r["Clave"]
        rows = [{"Segmento": r.pop("Segmento"), **r} for r in rows]
        rows.sort(key=lambda r: -r["Gasto"])
        print(f"\n>>> Pivot {args.by} · {len(targets)} campañas · {args.days} días · "
              f"gasto {round(sum(r['Gasto'] for r in rows), 2)} · leads {sum(r['Leads'] for r in rows)}\n",
              file=sys.stderr)
        output(rows, fmt=args.fmt, out_path=args.output)
        return

    spend = fetch_spend(args.account, args.days)
    rows = []
    for c in campaigns:
        if args.prefix and not c["Campana"].strip().upper().startswith(args.prefix.upper()):
            continue
        s = spend.get(c["Id"], {"Gasto": 0.0, "Impresiones": 0, "Clicks": 0})
        ctr = round(100.0 * s["Clicks"] / s["Impresiones"], 2) if s["Impresiones"] else None
        cpc = round(s["Gasto"] / s["Clicks"], 3) if s["Clicks"] else None
        rows.append({**c, **s, "CTR%": ctr, "CPC": cpc})
    rows.sort(key=lambda r: -r["Gasto"])

    total = {
        "Gasto": round(sum(r["Gasto"] for r in rows), 2),
        "Impresiones": sum(r["Impresiones"] for r in rows),
        "Clicks": sum(r["Clicks"] for r in rows),
    }
    scope = f"prefix={args.prefix} · " if args.prefix else ""
    print(f"\n>>> Gasto {args.days} días · cuenta {args.account} · {scope}{len(rows)} campañas"
          f" · total {total['Gasto']} / {total['Impresiones']} impr / {total['Clicks']} clicks\n",
          file=sys.stderr)
    output(rows, fmt=args.fmt, out_path=args.output)


if __name__ == "__main__":
    main()
