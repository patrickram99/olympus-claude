# Olympus CRM — Detalle de scripts

Documentación fina de cada script: flags completos, semántica de columnas y caveats.
La tabla resumida (qué script usar para qué pregunta) vive en `SKILL.md`; lee este
archivo cuando necesites el significado exacto de una columna o un flag antes de
correr o interpretar un script. Todos aceptan `-h/--help`.

**Convención común — safeguard de pagos (`--max-cuota`)**: todo script que suma
`CobranzaPago.Monto` (cobrado) acepta `--max-cuota N` (default `config.toml
[datos].max_cuota_usd` = 1,500 USD; `0` desactiva). Un pago mayor al tope en una
oportunidad **NO corporativa** es un error de registro y se **excluye del cobrado**;
las **ventas corporativas** (una empresa inscribe varios alumnos en una sola
oportunidad — marca `'Corporativo'` en `HistorialEstado.Observaciones`; pagos de
1,500–4,200 USD legítimos) están **exentas**. Cada script imprime en stderr cuántos
pagos excluyó y por cuánto (`cli.nota_safeguard`) — **menciónalo al usuario** cuando
haya exclusiones, porque son pagos a corregir en la BD. El safeguard no toca el
comprometido (`CobranzaPlan.Total`). Implementación: `lib.queries.sql_pago_valido`.

## Table of contents

1. Pipeline y asesores — pipeline_kpis, asesores_top, asesor_detail, asesor_x_producto, cohort_ramp, time_to_first_sale, asesores_por_area, calls_by_hour, funnel_transitions
2. Cursos y programas — curso_report, funnel_estado, product_search, cursos_en_venta, programas_top_ventas, programas_performance, cohorte_tc_programas
3. P&L y portafolio — producto_pnl, producto_compare, portafolio_encargado
4. Marketing y campañas — paises_priority, conversion_por_origen, linkedin_campanas
5. Calidad y docentes — nps_encuesta_final, pagos_docentes, temas_interes
6. Forecast — forecast_programa
7. Utilidades — smoke_test

---

## 1. Pipeline y asesores

### `pipeline_kpis.py [--periodo 30] [--jornada 31|32]`
Snapshot global: asesores activos, llamadas, leads, matrículas, TC, tiempo a primer contacto.
`--jornada`: 31 = Tiempo Completo, 32 = Tiempo Parcial.

### `asesores_top.py [--periodo 30] [--umbral 30] [--top 20] [--bottom]`
Ranking de asesores.
- **Mejores** (default): Wilson lower bound 95% descendente.
- **Peores** (`--bottom`): **menos eficientes** por Wilson *upper* bound ascendente — sube
  a quien más leads quemó con poca/ninguna venta, no solo a los de 0 matrículas.
- Columnas extra: `LeadsxVenta` (leads por matrícula, `∞` si 0) y `WilsonUB%`.
- `--umbral`: leads mínimos para entrar al ranking (anti-outlier).
- `$Cobrado_USD` aplica el safeguard de pagos (`--max-cuota`, corporativos exentos);
  lo excluido en las matrículas del período sale en stderr.

### `asesor_detail.py <id> [--periodo 90] [--max-cuota N]`
Detalle individual de un asesor: KPIs, cobranza, Wilson LB. `Cobrado USD` aplica el
safeguard de pagos (corporativos exentos); si excluyó algo agrega la fila "Pagos
excluidos por safeguard" y lo detalla en stderr.

### `asesor_x_producto.py <id> [--periodo 90] [--min-leads 5] [--max-cuota N]`
Productos en los que un asesor vende mejor. Lista Codigo del curso, leads, matrículas,
TC y Wilson LB, ordenado por Wilson LB desc. `$Cobrado_USD` con safeguard de pagos
(corporativos exentos; lo excluido en stderr).

### `cohort_ramp.py --desde YYYY-MM-DD [--meses 6]`
Ramp-up de asesores nuevos: leads y matrículas por mes desde su `FechaIngreso`,
columnas `M1_Leads, M1_Matric, …`. Acepta `--hr-mode` (fecha de ingreso real, no
truncada a `SALES_DATA_START`).

### `time_to_first_sale.py [--desde YYYY-MM-DD] [--excluir-outliers 365]`
Días entre `FechaIngreso` y primera matriculación, CSV-ready. `--desde` tiene alias
retro-compatible `--since`. Acepta `--hr-mode`.

### `asesores_por_area.py [--desde 2026-01-01] [--min-leads 80]`
Compara asesores por **área temática** (Finanzas/RRHH/Otras, inferida del nombre del
producto). Vista 1 nivel área (TC, llamadas/lead, llamadas/venta → ¿el área es fácil o
dura?); Vista 2 nivel asesor clasificado por área hogar (matrículas/asesor, TC, esfuerzo,
Wilson → ¿producen mediocre?). Para testear hipótesis tipo "área consolidada = asesores
sin motivación".

### `calls_by_hour.py [--periodo 30]`
Distribución de llamadas por hora 0-23 con % contestadas y mejor franja detectada.

### `funnel_transitions.py [--asesor ID] [--periodo 90]`
Matriz de conversión por etapa (Reg→Cal+, Cal→Pot+, Pot→Prom+, Prom→Mat). Es **FLUJO
entre etapas en una ventana** — para la foto del stock actual usa `funnel_estado.py`.

## 2. Cursos y programas

### `curso_report.py <codigo|id> [--moneda usd|pen] [--usd-pen N] [--max-cuota N]`
**Reporte completo de UN curso** en una sola corrida, **SIEMPRE all-time** (todas las
oportunidades asignadas al curso — nunca ventanas de "últimos N días"). Incluye:
- **Ficha**: nombre, desarrollador, estado de catálogo, precio base, fecha de inicio
  (inferida del sufijo MMYYN del código si la BD no la tiene).
- **Captación**: primer/último lead, leads totales.
- **Funnel actual**: stock por etapa + activos + TC/TCProc.
- **Esfuerzo**: asesores involucrados, llamadas contestadas/no contestadas acumuladas.
- **Ingresos**: comprometido/cobrado/%Cob, cohorte all-time, USD default. El cobrado
  aplica el safeguard de pagos (corporativos exentos). Filas extra: **"Ventas
  corporativas (oportunidades)"** = matrículas con marca corporativa (cada una agrupa
  varios alumnos en un solo pago, cuentan 1 en Ins) y, solo si hubo exclusiones,
  **"Pagos excluidos por safeguard"** (cantidad + USD) — coméntalas al usuario.

Es el script para "dame el reporte del curso X". **NO calcula P&L** (eso es
`producto_pnl.py`, que pide CPL y docente al usuario).

### `funnel_estado.py [codigo|id]`
Estado ACTUAL del funnel: foto del stock de oportunidades por etapa vigente
(Registrado/Calificado/Potencial/Promesa/Matriculado/Perdido/No calificado), con
activas vs. cerradas y TC actual. Sin curso = global.

### `product_search.py "patrón"`
Buscar cursos por nombre o código de lanzamiento (devuelve el `Codigo`, nunca el Id
interno). Útil cuando el usuario da un nombre aproximado.

### `cursos_en_venta.py [--desarrollador ID|texto] [--desde/--hasta YYYY-MM-DD] [--excluir REGEX] [--usd-pen N] [--max-cuota N] [--fmt table|csv|json|xlsx] [-o ruta]`
**Cartera de cursos en estado "En venta"** (`Producto.EstadoProductoTipoId=20`) — los
que HOY se comercializan, no cualquiera que haya vendido. Una fila por curso:
- Funnel actual: `Reg/Cal/Pot/Prom` = stock vigente por etapa.
- `Ins` = inscritos (matriculados vigentes) · `TC` = Ins/Leads % · `TCProc` = Ins sobre
  leads YA procesados = Ins/(Leads−Reg) %, excluye Registrado que aún no se llama.
- `Perdidos` = Perdido (7) + No calificado (2).
- `Comprometido`/`Cobrado`/`%Cob` en USD por defecto (`--moneda pen` convierte;
  cohorte all-time del curso). `Cobrado` con safeguard de pagos (corporativos
  exentos; lo excluido sobre toda la cartera en venta sale en stderr).
- `--desarrollador`: filtra por encargado (`PersonalCreacion`), Id numérico o substring
  del nombre.
- `--desde/--hasta`: **cohorte de leads** por `Oportunidad.FechaCreacion`, ventana
  `[desde, hasta)`. Funnel, Ins, TC e ingresos pasan a ser solo de los leads creados en
  la ventana (p. ej. `--desde 2026-10-01 --hasta 2026-11-01` = leads de octubre). La
  lista de cursos sigue siendo la cartera "En venta"; sin flags = all-time. El conteo
  de pagos anómalos del stderr sigue siendo sobre toda la cartera.
- `--excluir`: regex case-insensitive sobre código+nombre para descartar paraguas de
  captación — **default `mundialer`** (excluye las campañas "Mundialero"); pasa
  `--excluir ""` para no excluir nada.
- `--fmt xlsx -o ruta.xlsx`: Excel con encabezado formateado, panel congelado y
  autofiltro (columnas: Codigo, Curso, Leads, Reg, Cal, Pot, Prom, Ins, TC, TCProc,
  Perdidos, Comprometido, Cobrado, %Cob).
- Ordena por Ins desc.

### `programas_top_ventas.py [--desde YYYY-MM-DD] [--hasta YYYY-MM-DD] [--top 25] [--usd-pen N] [--max-usd-por-venta N] [--max-cuota N]`
Ranking de programas por ventas en una ventana, con leads, TC de cohorte (conv/leads del
período), ingreso comprometido y cobrado (USD por defecto; `--moneda pen` convierte),
% cobrado y código del curso. Incluye análisis agregado de % cobrado y un guard que
marca/excluye montos comprometidos corruptos (`--max-usd-por-venta`). Dos guards
distintos: `--max-usd-por-venta` mira el **comprometido** (ticket por venta, marca
`(!)`), `--max-cuota` mira los **pagos** (safeguard con corporativos exentos; lo
excluido en las ventas de la ventana sale en stderr).

### `programas_performance.py [--periodo 60] [--min-ventas 5] [--min-leads 200] [--top 20] [--orden score|cobrado|eficiencia|tc|ventas] [--ids 1,2,3] [--desde/--hasta] [--max-cuota N]`
Performance de programas en una ventana (NO cohorte): combina TC de ventana,
**llamadas = esfuerzo de asesor** (delta de contadores), Llam/Venta, dinero
cobrado/comprometido en PEN (cobrado con safeguard de pagos, corporativos exentos),
Cobr/Llam (retorno al esfuerzo) y un PerfScore 0-100
(TC + dinero + eficiencia normalizados). `--ids` restringe a programas puntuales
(combinar con `--desde 2026-01-01` para historia completa). Guard `--min-leads` corta
denominadores minúsculos que inflan TC.

### `cohorte_tc_programas.py [--desde YYYY-MM-DD] [--mat-days 30] [--min-leads 100] [--hoy YYYY-MM-DD]`
Compara la TC de cohorte de un mismo programa **mes a mes de captación, a madurez
equivalente** (convertidos dentro de N días de la creación del lead). Agrupa productos
por familia (código sin sufijo MMYYN), marca meses inmaduros (que aún no cumplen la
ventana), y rankea familias por crecimiento de TC. Para "¿en qué programas
mejoró/empeoró la conversión?".

## 3. P&L y portafolio

### `producto_pnl.py <codigo|id> --cpl <USD> --docente <USD> [--moneda usd|pen] [--ingreso cobrado|comprometido] [--salario N] [--comision-asesor N] [--comision-admin N] [--usd-pen N]`
P&L y análisis de sensibilidad de un producto.
- **`--cpl` y `--docente` son OBLIGATORIOS y los da el usuario — pregúntaselos SIEMPRE
  antes de correr** (exit 3 si faltan). Ver protocolo en `SKILL.md`.
- **Moneda por default USD** (`--moneda pen` para soles); los ratios (Margen %,
  Break-even TC) y el CPL máx (ya en USD) no cambian con la moneda.
- `--ingreso cobrado` (default) usa lo pagado real; `comprometido` asume 100% de los
  planes de cobranza pagados.
- `--max-cuota N`: el cobrado aplica el safeguard de pagos (corporativos exentos); lo
  excluido para ese curso se imprime en el encabezado (stderr). Un pago erróneo de
  48,960 USD en un curso de 8K comprometido daría un margen absurdo sin este filtro.

### `producto_compare.py <codigo|id> <codigo|id> [...] [--moneda usd|pen] [--ingreso ...] [--cpl N] [...]`
P&L de varios productos en una sola tabla (mismas overrides que `producto_pnl.py`).
Mantiene los defaults de `config.toml` para comparar muchos cursos con supuestos
homogéneos; si el usuario da CPL/docente, pásalos. **Moneda por default USD**
(`--moneda pen` para soles); Margen% y TC% no cambian.
**Caveat**: carga el docente fijo a TODO producto, incluidos los de preventa sin dictar
(matrículas=0) — sobreestima la pérdida de cohortes aún no dictadas.
`--max-cuota N`: mismo safeguard de pagos para todos los productos comparados
(corporativos exentos); lo excluido se acumula y se reporta una vez en stderr.

### `portafolio_encargado.py [--base creacion|evento] [--desde 2026-01-01] [--comp-desde 2026-04-01] [--comp-hasta 2026-06-01] [--min-leads 20] [--historico] [--reasignar DE:PREFIJO>A …] [--max-cuota N]`
**Ingresos y estado actual del portafolio** por **persona de desarrollo / encargado del
curso** (`Producto.PersonalCreacion`). **NO calcula rentabilidad/margen** — solo leads,
matrículas, TC e ingresos (cobrado + comprometido, USD por defecto; `--moneda pen`
convierte). La rentabilidad se analiza por producto con `producto_pnl.py` /
`producto_compare.py`.
- **Portafolio default** = productos con `>= --min-leads` (20) leads CREADOS en la
  ventana `[--comp-desde, --comp-hasta)` — el umbral corta cohortes viejas que solo
  captaron 1–7 leads de goteo (no es cartera real del período).
- Columnas: `ProdConVenta` / `ProdSinVenta` / `Productos` (total) / `LeadsVentana`
  (leads creados en el período) / `MatricVentana` (matriculados de la ventana) /
  **`CorpVentana`** (cuántas de esas matrículas son corporativas: una empresa inscribe
  varios alumnos en una sola oportunidad — cuentan 1 en `MatricVentana` aunque traigan
  2–7 alumnos, así que inflan el ticket y subestiman alumnos) / `TC`
  (con `--base creacion` = conversión real de cohorte; con `--base evento` = proxy) /
  `IngCobrado` / `%Total` / `IngCompVentana`.
- **`%Total`** = participación del cobrado del encargado sobre el cobrado total del
  reporte, suma 100 — NO confundir con `%Cob` de `cursos_en_venta.py`, que es
  cobrado/comprometido. **Inclúyela siempre al presentar el reporte** — el usuario la
  usa para ver el peso de cada portafolio.
- `--historico` = portafolio histórico completo; `--min-leads 1` = todo lo que captó
  algún lead.
- Excluye encargado NULL e ids huérfanos.
- **`--reasignar DE:PREFIJO>A`** (repetible): simulación **solo en el reporte, la BD no
  cambia** — los productos del encargado `DE` cuyo `CodigoLanzamiento` empieza por
  `PREFIJO` se contabilizan en `A` (`*` = todos). `DE`/`A` por prefijo del nombre, sin
  mayúsculas: `--reasignar "Patrick:imb>Fernanda"` mueve los `imb…` de Patrick a Fernanda
  y le deja los `iesl…`. Lista en stderr cada producto movido con leads, matrículas,
  cobrado y comprometido. Úsalo para "¿qué pasa si X le pasa sus cursos a Y?".
- Sin scans completos de `HistorialEstado` (P21, 2026-10-26): matriculados y corporativos
  se resuelven correlados por `IdOportunidad` (`EXISTS` / `OUTER APPLY
  SQL_APPLY_ES_CORPORATIVO`) sobre la cohorte ya filtrada por fecha; corre limpio en
  `SQLGUARD_MODE=strict` (~5 s).
- El flag `--base creacion|evento` cambia el anclaje temporal de la plata — ver la
  sección "SIEMPRE: declarar la base temporal" en `SKILL.md`.
- **`--max-cuota` (safeguard de pagos, default `config.toml` = 1,500 USD)**: un
  `CobranzaPago.Monto` mayor al tope en una oportunidad **NO corporativa** es un error
  de registro y se **excluye del cobrado**; en oportunidades **corporativas el tope no
  aplica** (ahí un pago de 1,500–4,200 USD es legítimo — 23 de los 24 pagos > 1,500 USD
  de la base lo son). El stderr reporta siempre lo excluido (cantidad + monto) y el
  total de matrículas corporativas de la ventana — mencionar ambos al usuario; lo
  excluido son pagos a corregir en la BD. `--max-cuota 0` desactiva el filtro. Hasta
  2026-10-02 el tope era absoluto y excluía los pagos corporativos (en Q3 2026
  subestimaba el cobrado en ~21.7K USD).

## 4. Marketing y campañas

### `paises_priority.py [--tema "mantenimiento|finanzas"] [--min-leads N]`
Ranking de países con Wilson LB para un set de productos (filtrados por regex de tema).

### `conversion_por_origen.py [--desde YYYY-MM-DD] [--hasta YYYY-MM-DD] [--incluir-eliminados]`
Compara la **TC global de cada origen del lead** (Linkedin/Manual/Wordpress/
FormularioWeb/NULL) con leads, matrículas, TC%, **Wilson LB 95%** (muestras muy
dispares) y % del total de matrículas. Convertido = alcanzó estado Matriculado. Incluye
fila TOTAL. Para "¿qué canal convierte mejor?".
**OJO**: las TC por origen NO son comparables a igualdad de intención (ver "Critical
knowledge" en `SKILL.md`).

### `linkedin_campanas.py [--buscar texto] [--por-formato] [--min-leads N] [--top N] [--sin-test]`
Lista las **campañas de LinkedIn** (`adm.LinkedIn_Lead.FormName`) con el **naming
pattern decodificado** en columnas (EsForm `FOR-` / Formato `PAE|CEP|PEP|PAD` / Resto =
tema+nivel+segmento), leads y rango de fechas. `--buscar` filtra `FormName LIKE %texto%`;
`--por-formato` agrega por prefijo de formato. Para "¿cómo se llaman las campañas?",
"¿hay una campaña con X en el nombre?", "¿qué patrón siguen?".

## 5. Calidad y docentes

### `nps_encuesta_final.py [--nivel desarrollador|modulo|detalle] [--timeline dia|semana|mes] [--desarrollador ID|texto] [--desde YYYY-MM-DD] [--hasta YYYY-MM-DD] [--min-resp 5] [--ocultar-chicas]`
**NPS (Net Promoter Score) de la ENCUESTA FINAL**
(`adm.EncuestaFinalRespuestas.RecomendacionEscala` 0-10) atribuido al **desarrollador
del curso** (`Producto.PersonalCreacion`).
- Promotores 9-10 / Pasivos 7-8 / Detractores 0-6; NPS = %Prom − %Det.
- `--nivel desarrollador` (default) = 1 fila por dev; `modulo` = 1 fila por módulo;
  `detalle` = módulos agrupados bajo cada dev.
- `--timeline [dia|semana|mes]` (default semana) = evolución del NPS en el tiempo de
  TODAS las respuestas del filtro, agregadas (ignora `--nivel`; combinar con
  `--desde/--hasta`). Agrega la columna **`Δ`** = NPS del período − NPS del período
  anterior (con `--timeline mes` es el **MoM**); vacía en la primera fila y en TOTAL.
- `--desarrollador ID|texto` filtra el **portafolio de un desarrollador**
  (`Producto.PersonalCreacion`): Id de `adm.Personal` o substring del nombre, sin
  distinguir acentos ni mayúsculas. Aplica a todos los modos (`--nivel` y
  `--timeline`); la fila TOTAL pasa a ser el total del dev. Si el texto matchea a
  más de una persona, lista los candidatos en stderr y sale con **exit 2** (pasa el
  Id exacto); sin match → exit 1. Receta MoM de un portafolio:
  `--timeline mes --desarrollador Patrick --desde 2026-05-01`.
- Marca con `*` muestras < `--min-resp`. Fila TOTAL.
- Maneja el many-to-many módulo↔producto deduplicando módulo→desarrollador
  (atribución única a nivel dev).

### `pagos_docentes.py [--mes YYYY-MM] [--modulo CODIGO ...] [--desarrollador ID|texto] [--async-horas 2] [--fmt table|csv|json|fichas] [-o ruta]`
**Pagos a docentes del mes**: módulos cuya **última sesión de clase**
(`adm.SesionHorario`, excluye la sesión de presentación) cae en `--mes` (default: mes
actual).
- `--modulo CODIGO [CODIGO ...]`: en vez del mes, selecciona **módulos puntuales por
  su código** (`adm.Modulo.Codigo`, p.ej. `imbtainplanconfin07261`), separados por
  espacio o coma. Ignora `--mes`; avisa en stderr los códigos no encontrados (o sin
  sesiones registradas) y sale con exit 1 si ninguno existe.
- Columnas: **docente nombre completo** (`Modulo.IdDocente → Docente → Persona`),
  **cursos padre** (`EstructuraCurricularModulo → EstructuraCurricular →
  Producto.CodigoLanzamiento`), **Horas** = en vivo reales + 2h asincrónicas
  (`--async-horas`), fechas de dictado (primera y última sesión) y **columna Monto
  (USD) VACÍA** que completa el usuario.
- `--desarrollador` filtra por encargado del curso padre (`Producto.PersonalCreacion`,
  Id o substring del nombre) y muestra solo los cursos de ese dev.
- `--fmt fichas` imprime el formato de ficha por docente (`NOMBRES Y APELLIDOS DEL
  DOCENTE: … / - Código de curso: … / - Monto (USD):`) que usa administración.
- **1 módulo = 1 pago SIEMPRE**: el mismo `Codigo` de módulo puede existir como varias
  filas de `adm.Modulo` (una instancia por curso padre), pero el docente dicta y cobra
  una sola vez. El script emite **una fila/ficha por código de módulo**, con todos los
  cursos padre unidos por ` / `, fechas min-max entre instancias y las horas de una
  instancia (si difieren entre instancias avisa en stderr y usa el máximo).
- Horas con `*` = sesiones registradas con duración cero en Olympus (estimadas a
  2h/sesión — corregir el registro).

### `temas_interes.py [--fuente final|inicial|intermedia|todas] [--nivel detalle|resumen] [--desde/--hasta YYYY-MM-DD] [--modulo COD] [--incluir-ruido] [--fmt table|csv|json] [-o ruta]`
**Temas/cursos que los alumnos quieren explorar** según las encuestas de módulo —
insumo cualitativo para diseñar nuevos cursos (no remarketing: no expone nombres
ni contacto). El script **extrae y limpia**; la agrupación temática la hace Claude
en contexto (protocolo en `SKILL.md`).
- Fuentes: `final` = `EncuestaFinalRespuestas.TemasExplorar` (Q14 "¿Qué temas o
  cursos deseas explorar?"), `inicial` = `TemaInteres`, `intermedia` =
  `TemaSugerido`. **Caveat: hoy solo la encuesta final tiene datos** — los
  formularios vigentes de inicial/intermedia no incluyen la pregunta (columnas
  existen pero vacías); se soportan para cuando se agregue. Default `todas`.
- `--nivel detalle` (default): 1 fila por respuesta limpia — `Fuente, Fecha,
  CodModulo, Modulo, Cursos, Tema` — orden fuente → fecha desc. `Cursos` = cursos
  padre por `CodigoLanzamiento` concatenados (dedup antes de agregar, por el N:N
  módulo↔producto); `(sin curso)` si el módulo no mapea a ningún producto activo.
- `--nivel resumen`: volumen por módulo — `Respuestas` (activas no vacías),
  `ConTema` (limpias), `PctConTema` + fila TOTAL. Úsalo primero para dimensionar.
- **Filtro de ruido** (~30% de las respuestas): descarta `corta` (≤3 chars tras
  normalizar: "SN", "-", "N/A") y `sin-interes` (fullmatch anclado de "Ninguno",
  "Por ahora no", "No lo sé", "Gracias", etc.; nunca substring). Respuestas de
  40+ caracteres **nunca** se descartan ("No sé, quizá finanzas…" sobrevive), y
  prefijos de desinterés + tema real también ("Por el momento Python" es señal).
  El desglose (`activas · cortas · sin-interés → mostradas`) sale SIEMPRE en
  stderr; nada se oculta en silencio. `--incluir-ruido` conserva todo y agrega
  la columna `Ruido` con la razón (para auditar el filtro).
- Exit codes: 0 ok · 1 sin respuestas con tema para el filtro · 2 parámetros.
- Tests del filtro: `tests/test_temas_interes.py` (puro, sin BD).

## 6. Forecast

### `forecast_programa.py --codigo <CodigoLanzamiento|Id> --cpl <PEN> --docente <PEN> [--fecha-inicio YYYY-MM-DD] [--ventana-dias 14] [--madurez-dias 60] [--madurez-tc-dias 25] [--train-desde YYYY-MM-DD] [--usd-pen 3.78]`
**Forecast ML + break-even de UN programa** (modelo de propensión LightGBM calibrado).
Entrena a nivel de lead con el histórico maduro de toda la base (features de los
primeros `--ventana-dias` días de vida del lead, censuradas a la matrícula —
anti-leakage; el producto objetivo se excluye del train). Puntúa el pipeline abierto
(matriculados esperados = Σ P(matrícula), calibración isotónica out-of-fold, AUC OOF
reportado), suma leads futuros (mediana diaria 14d × TC media) y proyecta ventas al
deadline con intervalos p05/media/p95 (Poisson-binomial + binomial). La TC se calcula
sobre **leads maduros** (≥ `--madurez-tc-dias`, default 25 = p90 del tiempo
lead→matrícula: los jóvenes aún pueden convertir y no cuentan como fracasos), cascada
relanzamientos all-time + actual > producto > familia, y se reporta **doble: TC media
(decisión central) y TC piso Wilson LB 95% (stress)** — el break-even sale con ambas y
si las decisiones difieren se marca explícitamente. Reporta además
ingresos proyectados en USD (comprometido y cobrado esperado vía efectividad de
cobranza del producto), calcula N break-even y decide **CONTINUAR / RIESGO /
CANCELAR** + leads/semana a solicitar. Con histórico insuficiente
(<500 leads maduros o <30 matrículas) cae al fallback Wilson determinístico.
**Protocolo obligatorio en `SKILL.md`** (CPL y docente en PEN los da el usuario; fecha
de inicio derivable del sufijo MMYY del código). Requiere `lightgbm` + `scikit-learn`
(`requirements-forecast.txt`). Multi-programa vive en el notebook de Colab (GP), no aquí.
`--max-cuota N`: la efectividad de cobranza (cobrado/comprometido del producto, que
escala el "cobrado esperado") aplica el safeguard de pagos con corporativos exentos —
sin él, un pago erróneo de 48,960 USD daba efectividad 100% a un curso cobrado al 78%.

## 7. Utilidades

### `smoke_test.py`
Carga los módulos y valida el worked example sin tocar la DB — útil antes de configurar
`.env`.

### `sql_check.py "<sql>" | -f archivo.sql | - | --hook [--allow-heavy]`
Linter estático de SQL ad-hoc (`lib/sqlguard.py`, parser sqlglot). **No conecta a la BD.**
Exit 0 = OK · 2 = bloqueado. Reglas:
- **R1** solo `SELECT` (admite `DECLARE @x = ?;` previos); ni DML/DDL ni varios statements.
- **R2** cada scope que lea una tabla grande (`HistorialEstado`, `Oportunidad`,
  `HistorialInteraccion`, `CobranzaPlan`, `CobranzaPago`, `PotencialCliente`,
  `LinkedIn_Lead`) necesita en ese mismo scope un predicado sobre columna sargable
  (`Id`, FKs, fechas) vs literal / `?` / columna exterior / join a derivada ya filtrada.
- **R3** si no se puede parsear, se bloquea.
- `--hook`: lee el JSON de un hook PreToolUse por stdin y revisa `tool_input.query`;
  es lo que ejecuta el hook de `~/.claude/settings.json` sobre `mcp__mssql__*`.
- `--allow-heavy`: reporta pero no bloquea. Solo con autorización explícita del usuario.
- Configuración en `config.toml [sqlguard]`: `enabled`, `mode` (`adhoc` exime a
  `scripts/`; `strict` los audita), `slow_query_warn_s`, y los topes de sesión
  `query_timeout_s` / `query_cost_limit` que aplica `lib/db_backends/mssql.py`
  (pendientes de calibrar). Overrides por env: `SQLGUARD=off`, `SQLGUARD_MODE`,
  `SQLGUARD_SLOW_S`, `DB_QUERY_TIMEOUT_S`, `DB_QUERY_COST_LIMIT`.
