# LinkedIn Marketing API + conversión por campaña

Cómo cruzar el rendimiento de medios de LinkedIn (impresiones, clicks, gasto) con la
conversión real en Olympus, por campaña. Con esto se generan reportes como el de
"Conversión IESLDATOS" (ago-2026).

## Credenciales

### Dónde vive el token (fuente de verdad)

El token de la Marketing API pertenece al proyecto **Agente de Ventas de IESL**
(`C:\Users\patra\Work\IESL-AgenteVentas`). **No está en un archivo**: está en la base
Postgres (Neon) de ese proyecto, tabla `linkedin_auth`, fila única `id = 1`:

| Columna | Qué es |
|---|---|
| `access_token` | token de acceso (dura 60 días) |
| `refresh_token` | token de renovación |
| `expires_at`, `refresh_expires_at` | vencimientos |
| `scopes` | `r_marketing_leadgen_automation`, `r_ads`, `r_ads_reporting` |
| `ad_account_id`, `ad_account_name` | cuenta elegida en la app (517816687 = IESL INSTITUTE) |

La conexión a esa base es `DATABASE_URL` del `.env.local` del proyecto. Ahí también están
`LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` y `LINKEDIN_API_VERSION` (credenciales de la
app, no el token). La app renueva el token sola cuando faltan <24 h
(`getValidAccessToken()` en `src/lib/linkedin/oauth.ts`); dentro del proyecto se usa esa
función, nunca la columna directa.

### Cómo se conecta la skill

```
node scripts/linkedin_token_sync.cjs
```

Lee `linkedin_auth` (id = 1) usando el `.env.local` del proyecto, revisa `expires_at` y copia
el `access_token` vigente a `LINKEDIN_ACCESS_TOKEN` en el `.env` de la skill; también alinea
`LINKEDIN_API_VERSION` con la del proyecto. Si el token **ya venció** y hay `refresh_token`,
lo renueva (POST `https://www.linkedin.com/oauth/v2/accessToken`, `grant_type=refresh_token`
+ `client_id`/`client_secret`) y guarda el nuevo en la fila. Si no hay refresh token:
reconectar en **Settings › LinkedIn** de la app. Correrlo ante cualquier 401/403 de
`linkedin_ads.py`. Si el proyecto se mueve de carpeta: `AGENTE_VENTAS_DIR=<ruta>` en el `.env`.

Llamadas a la API: base `https://api.linkedin.com/rest/` con headers
`Authorization: Bearer <access_token>`, `LinkedIn-Version: <AAAAMM>`,
`X-Restli-Protocol-Version: 2.0.0` (ya lo hace `linkedin_ads.py`; ejemplos reales en
`src/lib/linkedin/leads.ts` del proyecto).

**Reglas**

- Nunca imprimir el token completo ni el client secret (respuesta, logs o archivos).
- No borrar ni sobrescribir la fila de `linkedin_auth` salvo para guardar un token renovado:
  la app en producción depende de ella.
- La fuente anterior (middleware `testleadsync`, tabla `oauth_tokens`, `LEADSYNC_DATABASE_URL`)
  quedó **obsoleta** desde 2026-11-18.

### Variables en el `.env` de la skill

- `LINKEDIN_ACCESS_TOKEN` — lo escribe el sync; no llenar a mano.
- `LINKEDIN_API_VERSION` — versión mensual (`AAAAMM`), la alinea el sync (hoy 202610).
  LinkedIn retira las de más de ~12 meses (error 426 NONEXISTENT_VERSION → subirla).
- `LINKEDIN_AD_ACCOUNT_ID` — cuenta por defecto (517816687 = IESL INSTITUTE). El token del
  usuario conectado sirve para todas las cuentas a las que tenga acceso.

## Scripts

- `python scripts/linkedin_ads.py campaigns [--buscar CODIGO]` — nombres/estado de campañas.
- `python scripts/linkedin_ads.py spend --days 45 [--prefix CODIGO]` — gasto, impresiones,
  clicks, CTR y CPC por campaña. `--prefix` usa la convención IESL: el nombre de la campaña
  (y del formulario) **empieza** con el código marketing (ej. `IESLDATOS-RSP-30JUL-...`).
- `python scripts/linkedin_ads.py pivot --by pais [--prefix CODIGO] [--campaign ID]` — gasto,
  impresiones, clicks, CTR, **leads (`oneClickLeads`), aperturas de formulario y CPL** por
  `pais` (país de miembro, `MEMBER_COUNTRY_V2`, nombres vía `/v2/geo`), `seniority`,
  `funcion`, `dispositivo` o `creativo`. Con `--campaign` restringe a UNA campaña (útil para
  ver dónde gasta la campaña grande). Seniority/función se resuelven con el catálogo estándar
  de LinkedIn (ids fijos; `/v2/seniorities` y `/v2/functions` dan 404 con este token).
  `MEMBER_INDUSTRY` multiplica (un miembro tiene varias industrias: el gasto suma >100 %) y
  `MEMBER_JOB_TITLE` cubre ~25 % de los leads — no se exponen como pivots.
  El finder `q=statistics` con dos pivots (`CAMPAIGN,MEMBER_COUNTRY_V2`) devuelve 400: para
  campaña × país, iterar `--campaign` una por una.

## Receta: conversión por campaña de UN curso

1. **Producto**: `SELECT Id, Nombre, CodigoLanzamiento FROM adm.Producto WHERE CodigoLinkedin = '<CODIGO>'`.
2. **Conversión por CampaignId** (MCP mssql). Gotchas ya resueltos aquí: el join por email
   necesita `COLLATE` (conflicto SQL_Latin1 vs Modern_Spanish); el wrapper del MCP no
   devuelve filas con `WITH` inicial → usar derived tables; `CreatedDate` trae fechas
   sucias (usar `FechaCreacion`); un lead puede tener varias oportunidades → `COUNT(DISTINCT LeadId)`.

```sql
SELECT llc.CampaignId, llc.AccountId,
  COUNT(DISTINCT llc.LeadId) AS leads,
  COUNT(DISTINCT CASE WHEN e.gestionado=1 THEN llc.LeadId END) AS gestionados,
  COUNT(DISTINCT CASE WHEN e.calificado=1 THEN llc.LeadId END) AS calificados,
  COUNT(DISTINCT CASE WHEN e.no_calif=1  THEN llc.LeadId END) AS no_calificados,
  COUNT(DISTINCT CASE WHEN e.promesa=1   THEN llc.LeadId END) AS promesas,
  COUNT(DISTINCT CASE WHEN e.matriculado=1 THEN llc.LeadId END) AS matriculados
FROM adm.LinkedIn_Lead_Correctos llc
JOIN adm.Persona p
  ON p.Correo COLLATE SQL_Latin1_General_CP1_CI_AS = llc.Email COLLATE SQL_Latin1_General_CP1_CI_AS
JOIN adm.PotencialCliente pc ON pc.IdPersona = p.Id
JOIN adm.Oportunidad o ON o.IdPotencialCliente = pc.Id AND o.IdProducto = <ID_PRODUCTO>
LEFT JOIN (
  SELECT IdOportunidad,
    MAX(CASE WHEN IdEstado <> 1 THEN 1 ELSE 0 END) AS gestionado,   -- salió de Registrado
    MAX(CASE WHEN IdEstado IN (4,5) THEN 1 ELSE 0 END) AS calificado, -- Calificado/Potencial
    MAX(CASE WHEN IdEstado = 2 THEN 1 ELSE 0 END) AS no_calif,
    MAX(CASE WHEN IdEstado = 6 THEN 1 ELSE 0 END) AS promesa,
    MAX(CASE WHEN IdEstado = 3 THEN 1 ELSE 0 END) AS matriculado
  FROM adm.HistorialEstado GROUP BY IdOportunidad
) e ON e.IdOportunidad = o.Id
WHERE llc.FormName = '<CODIGO>'          -- o LIKE '<CODIGO>%'
GROUP BY llc.CampaignId, llc.AccountId
ORDER BY leads DESC
```

3. **Media por campaña**: `python scripts/linkedin_ads.py spend --prefix <CODIGO> --fmt json`
   y unir por `Id` = `CampaignId`.
4. **KPIs derivados**: CTR = clicks/impresiones; CPC = gasto/clicks; conv. formulario =
   leads/clicks; CPL = gasto/leads; %gestión = gestionados/leads (contactabilidad);
   %calificación = calificados/leads (calidad de la audiencia — el comparador robusto
   con pocas matrículas). Leer %calificación JUNTO a %gestión: una campaña poco
   gestionada tiene la calificación subestimada.
5. El match por email ronda 98% — reportar `matcheados/total`. Con pocas matrículas,
   los indicadores por matrícula son direccionales, no estadísticos.
6. **Geografía con gasto real**: `linkedin_ads.py pivot --by pais --prefix <CODIGO>` da gasto,
   leads y CPL por país de miembro. La calidad por país sale de Olympus agrupando por
   `LinkedIn_Lead_Correctos.CodigoPais` (código telefónico, limpio) — NO por `PaisRegion`, que es
   texto libre del formulario («Bogotá», «guayaquil», typos). Costo por calificado por país =
   gasto LinkedIn del país ÷ calificados Olympus del país. En IESLDATOS (sep-2026): Perú $0,85,
   México $1,20, Argentina $1,79, Chile $2,24.
7. **Audiencia**: `--by seniority` y `--by funcion` dan CPL y tasa lead/apertura por segmento.
   Olympus no puede cruzar calidad por seniority (no viaja con el lead), así que son señales de
   eficiencia de medios; la calidad hay que testearla con una campaña separada por seniority.
8. **Calificación sobre procesados**: para reportes a marketing, calcular %calificación sobre
   leads *procesados* (salieron de Registrado), no sobre el total — la proporción procesada varía
   por campaña (54–80 %) y contaminaría la comparación. Lo de contactabilidad/demora de gestión
   va en un reporte aparte para comercial, no en el de marketing (decisión PM 2026-09-08).

Ejemplo de entregable: artifact "Conversión IESLDATOS" (tiles de media, tabla por campaña
con barra de %calificación, test COPYA vs COPYB, hallazgos accionables, método).
