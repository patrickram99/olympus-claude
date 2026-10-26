# Auditoría de scans completos en los scripts (2026-10-26)

Auditoría **estática, sin tocar la BD**: dry run de los 29 scripts con `lib.db.query`
parcheado (captura el SQL y devuelve filas falsas), más las constantes SQL de los
scripts que el dry run no completó y todo `lib/queries.py`. Cada sentencia pasó por
`lib.sqlguard.check` (solo parsea). Cobertura: **150 sentencias**, **33 con scan
completo** de una tabla grande, que se reducen a **15 queries distintas**.

Tablas grandes: `adm.HistorialEstado` (1.16M), `adm.Oportunidad` (~300K),
`adm.CobranzaPlan/Pago`, `adm.PotencialCliente`, `adm.LinkedIn_Lead`.

## Hallazgos sobre el propio guard (ya corregidos, tests en verde)

1. **`IS NULL` / `IS NOT NULL` contaban como predicado selectivo.** `he.IdPersonal IS
   NOT NULL` cubre casi toda `HistorialEstado`; 7 queries curadas pasaban el guard
   solo por eso. Quitado de `_COMPARISONS` (`test_is_not_null_is_not_selective`).
2. **Falso positivo con `OUTER/CROSS APPLY`.** sqlglot crea un scope contenedor (UDTF)
   que hereda las tablas exteriores sin leer nada; ahora solo se revisan scopes
   `SELECT`/`UNION` (`test_outer_apply_correlated_passes`).
3. El inventario `KNOWN_HEAVY_CURATED` del test quedó con el set real (10 nombres).

## Estado (2026-10-26, misma tarde)

**Prioridad A aplicada (9 queries) — pendiente de validar contra la BD** comparando
resultados viejo vs nuevo: `SQL_LEADS_ASIGNADOS`, `SQL_VELOCITY`, `SQL_LEADS_POR_PAIS`,
`SQL_MATRIC_POR_PAIS`, `SQL_FUNNEL` y `sql_ingresos()` de `cursos_en_venta`,
`SQL_RELANZAMIENTOS`, `SQL_TC_PRODUCTO`, `SQL_TC_FAMILIA` y `SQL_SCORE` de
`forecast_programa`. Todas pasan `sqlguard` estático y conservan el número y orden de
`?` de cada call site. `SQL_LEADS_MATRIC_POR_PRODUCTO` borrada (sin uso). Plantillas
3, 9, 11 y 12 de `references/queries.md` alineadas; 5 y 17 con aviso de scan por
diseño. Inventario del dry run: **33 → 16** sentencias con scan (B y C pendientes).

## Las 15 queries con scan completo

Prioridad = cuánto se usa el script × tamaño del scan. **A** = arreglar primero.

### Grupo 1 — patrón del incidente P21: `ROW_NUMBER()` sobre toda `HistorialEstado`, filtro afuera

| # | Query | Scripts | Qué hace mal | Arreglo (misma semántica) | Prio |
|---|---|---|---|---|---|
| 1 | `SQL_LEADS_ASIGNADOS` | `pipeline_kpis`, `asesores_top`, `asesor_detail` | Numera 1.16M filas por (oportunidad, asesor) y filtra `FechaCreacion >= -periodo` afuera | Dentro: `he.FechaCreacion >= DATEADD(day,-?,…)` **y** `NOT EXISTS` de una fila anterior del mismo par (correlado por `IdOportunidad`) — "primera vez que el asesor tocó el lead cae en el período" | **A** |
| 2 | `SQL_VELOCITY` | `pipeline_kpis` | Numera toda la tabla para sacar rn=2, luego cruza con oportunidades del período | Dentro del subquery: `INNER JOIN (SELECT Id FROM adm.Oportunidad WHERE Estado=1 AND FechaCreacion >= …) c ON c.Id = he.IdOportunidad` antes del `ROW_NUMBER` (rn es por oportunidad, no cambia) | **A** |
| 3 | `sql_cohort_leads()` | `cohort_ramp` | Numera toda la tabla, luego join a asesores con `FechaIngreso >= ?` | Dentro: `he.IdPersonal IN (SELECT p.Id FROM adm.Personal p WHERE … FechaIngreso >= ?)` (índice por IdPersonal; rn es por par, no cambia) | B |
| 4 | `sql_cohort_matriculas()` | `cohort_ramp` | `IdEstado = 3 AND IdPersonal IS NOT NULL` sobre toda la tabla | Mismo `IN (SELECT p.Id …)` sobre `he.IdPersonal` | B |
| 5 | funnel inline de `cursos_en_venta` (modo sin `--desde`) | `cursos_en_venta` | Numera toda la tabla y filtra por producto "en venta" afuera | Dentro: `he.IdOportunidad IN (SELECT op.Id FROM adm.Oportunidad op WHERE op.Estado=1 AND op.IdProducto IN (SELECT pr.Id FROM adm.Producto pr WHERE pr.EstadoProductoTipoId = ?))` | **A** |
| 6 | cobrado inline de `cursos_en_venta` (modo sin `--desde`) | `cursos_en_venta` | Arranca en `HistorialEstado h WHERE IdEstado = 3` y filtra producto después | Arrancar en `Oportunidad` con `op.IdProducto IN (SELECT …)` y `EXISTS` de matrícula correlado | **A** |

### Grupo 2 — set all-time de matriculados como tabla derivada (`SELECT IdOportunidad, MIN(FechaCreacion) … WHERE IdEstado = 3 GROUP BY`)

Es el mismo patrón que se eliminó de `portafolio_encargado` (ver P21 en `pitfalls.md`):
el `LEFT JOIN` a esa derivada recorre la tabla entera aunque el scope exterior esté
filtrado por producto. **Arreglo uniforme:** reemplazar el `LEFT JOIN (…) w` por
`OUTER APPLY (SELECT MIN(he.FechaCreacion) AS FMat FROM adm.HistorialEstado he WHERE he.IdOportunidad = op.Id AND he.Estado = 1 AND he.IdEstado = 3) w`
(correlado, devuelve NULL si no hay matrícula → `w.FMat IS NULL` sigue funcionando).

| # | Query | Scripts | Extra | Prio |
|---|---|---|---|---|
| 7 | `SQL_TC_PRODUCTO` | `forecast_programa` | Exterior ya filtra `op.IdProducto = ?` → el APPLY lo deja en seeks por índice | **A** |
| 8 | `SQL_RELANZAMIENTOS`, `SQL_TC_FAMILIA` | `forecast_programa` | Además el scope de `Oportunidad` solo tiene `LOWER(pr.CodigoLanzamiento) LIKE ?` (join sin filtro): cambiar a `op.IdProducto IN (SELECT pr.Id FROM adm.Producto pr WHERE LOWER(ISNULL(pr.CodigoLanzamiento,'')) LIKE ?)` | **A** |
| 9 | `SQL_SCORE` | `forecast_programa` | Exterior filtra producto; APPLY correlado; ya tiene 3 APPLYs correlados que están bien | **A** |
| 10 | `SQL_TRAIN` | `forecast_programa` | APPLY correlado para `w`. El resto (features por oportunidad sobre toda la base desde `--train-desde`) es **pesado por diseño** (entrena el modelo); acotarlo es decisión de negocio (`--train-desde` más reciente) | B |
| 11 | `SQL` de `cohorte_tc_programas` | `cohorte_tc_programas` | `m3` all-time; acotar con `INNER JOIN (SELECT Id FROM adm.Oportunidad WHERE FechaCreacion >= ?) c ON c.Id = he.IdOportunidad` dentro de `m3` (param `desde` dos veces o `DECLARE`). Con `--desde 2026-01-01` sigue siendo casi toda la base: es un reporte all-programs por diseño | B |

### Grupo 3 — agregados sin ninguna ventana (revisar si el filtro puede bajar al scope)

| # | Query | Scripts | Diagnóstico | Arreglo | Prio |
|---|---|---|---|---|---|
| 12 | `SQL_LEADS_POR_PAIS`, `SQL_MATRIC_POR_PAIS` | `paises_priority` | Filtran solo por `pr.Nombre LIKE ?` (join sin filtro sobre Oportunidad; matrículas arrancan en HistorialEstado entera) | `op.IdProducto IN (SELECT pr.Id FROM adm.Producto pr WHERE pr.Estado = 1 AND pr.Nombre LIKE ?)` y matrículas vía `EXISTS` correlado desde `Oportunidad` | **A** |
| 13 | `sql_time_to_first_sale()` | `time_to_first_sale` | Primera venta ever de TODOS los asesores aunque `--desde` filtre afuera | `op.IdPersonal IN (SELECT p.Id FROM adm.Personal p WHERE … FechaIngreso >= ?)` dentro del subquery `v` | B |
| 14 | `conversion_por_origen` (modo sin `--desde`) | `conversion_por_origen` | TC por origen de toda la base, con el set all-time de matriculados | Por diseño es all-time; el `w` puede pasar a `OUTER APPLY` correlado. Ganancia real solo con `--desde` | C |
| 15 | `SQL_LEADS_TOTAL_POR_ASESOR`, `SQL_LEADS_PRODUCTO_POR_ASESOR_TODOS` | `producto_pnl`, `producto_compare`, `curso_report` | Base del FTE: leads all-time de cada asesor en todos los productos (denominador de la atribución proporcional) | **All-time por diseño.** Acotar por `FechaCreacion >= SALES_DATA_START` pasa el guard pero no ahorra nada (los datos arrancan 2026-01-01). Dejar inventariadas | C |

Fuera de tabla: `linkedin_campanas.py` recorre `adm.LinkedIn_Lead` completa agrupando
por `FormName` (catálogo de campañas; tabla mediana, por diseño). `SQL_LEADS_MATRIC_POR_PRODUCTO`
quedó **sin uso** tras el arreglo de `portafolio_encargado` → borrar.

## Lo que ya está bien (no tocar)

- Todos los scripts por producto (`curso_report`, `funnel_estado`, `producto_pnl`,
  `producto_compare` salvo el FTE) filtran `op.IdProducto = ?` dentro del scope.
- Los reportes por ventana (`programas_top_ventas`, `programas_performance`,
  `portafolio_encargado`, `cursos_en_venta --desde/--hasta`, `funnel_transitions`,
  `calls_by_hour`, `asesor_x_producto`) filtran `FechaCreacion` dentro y el flag
  corporativo / safeguard de pagos van correlados por `IdOportunidad`.
- `nps_encuesta_final`, `pagos_docentes`, `temas_interes`, `product_search`: no tocan
  tablas grandes.

## Cómo aplicar los arreglos sin romper nada

1. Reescribir la query y validar **estáticamente** con `python scripts/sql_check.py -f x.sql`.
2. Comparar resultados viejo vs nuevo sobre la BD **una sola vez por query** (misma
   ventana/params); el criterio es igualdad exacta de filas, como se hizo con
   `portafolio_encargado` (1,012 / 478,681.86 idénticos).
3. Quitar el nombre de `KNOWN_HEAVY_CURATED` en `tests/test_sqlguard.py` — el test
   falla si una query nueva aparece con scan, y la lista debe ir bajando.
4. Correr el script en `SQLGUARD_MODE=strict` para confirmar que ya no se exime nada.
