# Changelog

Formato [Keep a Changelog](https://keepachangelog.com/es/1.1.0/).

## [Unreleased]

### Added
- `scripts/mail_routine.py`: rutina de correo (host, stdlib puro) — lee INBOX con
  himalaya (cuentas de la variable `MAIL_ACCOUNTS`, fuera del repo), aplica el filtro CONTRACT v2 (dominios de tienda,
  transaccional, ref corroborada), extrae estado/total/eta/carrier/tracking e
  items best-effort, construye `message_id` (cabecera o SHA-256; `#1/#2` con dos
  refs; 3+ → descarte por resumen) y envía lotes de 50 con cursor por cuenta.
  Flags `--dry-run/--account/--limit/--budget/--window-days/--fresh/--state`.
  Escala con evidencias reales: `sheinnotice.com→shein`, transportistas
  (gls/ecoscooting/glovo/…) descartados salvo pedido Amazon identificable, y
  artículos de Amazon tomados del asunto entrecomillado.
- Cola de espera LLM en la rutina de correo: tienda+ref extraídas pero falta
  importe o artículos → el correo no se postea y entra en
  `~/.local/state/buyapp/pending.json` (600, máx. 50, texto ≤20 KB) con motivo
  `falta_importe`/`falta_articulos`. Nuevos `--pending-list`, `--pending-apply`
  (propuesta LLM validada con las reglas del ingest; a los 3 intentos inválidos
  se postea tal cual; enteros JSON enormes como 10^400 se rechazan sin reventar)
  y `--pending-timeout`; `--no-defer` desactiva la cola.
- Campo opcional `reprocess: true` en ingest (CONTRACT §3/§9.2, N13): reaplica
  un mensaje ya procesado como actualización para rellenar huecos de un pedido
  creado antes (p.ej. artículos que faltaban). Mantiene las reglas existentes:
  nulos no sobrescriben, guard de monotonía y piso de estados; sin `message_id`
  o con uno nunca procesado → `rejected`. La rutina lo envía cuando el post de
  una propuesta de la cola devuelve `skipped` (segunda intentona).
- Flag `--reprocess` en la rutina de correo (N14b): al reenviar con `--fresh`,
  cada mensaje se manda al ingest con `reprocess: true` para rellenar los huecos
  de pedidos ya creados (importe/artículos que el parser ya extrae) en vez de
  que el servidor responda `skipped`. Sin el flag nada cambia; con `--dry-run`
  no se envía nada. Los guards del servidor siguen: nulos no sobrescriben,
  monotonía y piso de estados, y un mensaje jamás procesado se rechaza.
- Trazabilidad del correo en el detalle del pedido: campo opcional `sender`
  (≤320, solo visualización) en ingest y `processed_messages` (columna nueva
  con `ADD COLUMN IF NOT EXISTS`), y sección "Correo de origen (N)" en
  `<details>` cerrado por defecto con asunto, remitente, fecha del correo,
  procesado y message_id. `subject` pasa a mostrarse ahí.
- `AGENT_BRIEF.md`: brief en imperativo y autocontenido para el agente que ejecuta la
  rutina de correo (mismo alcance que `CONTRACT.md`, en órdenes y checklist).
- Implementación inicial de buyapp: API FastAPI (`/api/ingest` idempotente,
  `/api/orders`, `/health`), dashboard Jinja2 en español con tema oscuro,
  esquema SQL idempotente aplicado al arrancar, Dockerfile + compose con
  healthcheck, seed de datos demo y tests pytest de los casos del SPEC.
- Tests de seguridad (XSS por esquema de URL, anti-CSRF por Origin,
  límite de cuerpo y de longitud de campos, `openapi.json` oculto).
- Histórico (`/history`): vista de archivo de todos los pedidos con rango
  `desde`/`hasta` sobre `placed_at` (por defecto 12 meses), tienda, estado, `q`,
  orden `placed_at DESC` con nulos al final y paginación de 50 con total.
  `GET /api/orders` acepta `from`/`to`/`page` (+`limit`) y devuelve `total` en modo
  paginado sin cambiar el comportamiento por defecto; filas con `delivered_at`.
- Estadísticas (`/stats` y `GET /api/stats`): KPIs (pedidos, gasto, ticket medio,
  entregados, días medios hasta entrega, % cancelados/devueltos) y desgloses
  por mes/tienda/estado/top 5 artículos, agregados en SQL y barras CSS puras.
- Navegación En curso · Histórico · Estadísticas en la cabecera;
  índices `orders(placed_at)` y `order_events(order_id, status)`;
  seed demo con fechas repartidas en ~2 meses.
- Tests de histórico/estadísticas (bordes inclusivos, paginación con total,
  `/api/stats` vacío sin 500, cancelado fuera del gasto, entregado en tiempo medio).
- Huecos de pedido `faltan_datos` (N18): un aviso de envío que se postea sin
  importe o sin artículos encola además una entrada con motivo nuevo
  `faltan_datos` en la cola existente (`pending.json`, sin cola nueva),
  conservando `store`, `order_ref`, `message_id` y `status` para que el LLM la
  rellene después. La entrada lleva `related` (hasta 5 correos del buzón cuyo
  asunto o cuerpo contiene el `order_ref`; `{message_id, subject, received_at,
  text}`) buscados con `himalaya envelope list` en solo lectura (mismas cuenta
  y ventana que el run; listar no marca leídos y el `message export` necesario
  para el cuerpo devuelve el flag `seen` con `restore_unseen`). Si la búsqueda
  falla, la entrada entra igual sin `related` (no se pierde nada). El mismo
  pedido no genera dos entradas vivas a la vez (dedupe por `store`+`order_ref`).
  `--dry-run` no encola ni lanza búsquedas.
- Al aplicar una propuesta de una entrada `faltan_datos` (`--pending-apply`),
  el post va con `reprocess: true` para rellenar el pedido ya creado por el
  aviso (nulos no sobrescriben y monotonía de estados: servidor).

### Changed
- Avisos de envío (N18): antes se posteaban con `total` ausente y no se
  encolaban, dejando el pedido incompleto para siempre; ahora, si el mensaje
  queda sin importe o sin artículos, además de postearse tal cual (sin inventar
  campos) se encola una entrada `faltan_datos` para que el LLM rellene el hueco
  con el correo de confirmación del buzón.
- CONTRACT v2: sección nueva §5 «Qué correo nos interesa» (dominios por tienda,
  contenido transaccional, `order_ref` obligatorio, lista de lo que nunca se
  envía, carpeta de lectura) y §9 «Correo ya procesado» (`message_id` estable,
  `skipped`, reintentos con el mismo id, `rejected` reenviable, corrección de un
  correo aceptado por PATCH, cursor del buzón). Secciones renumeradas; el
  formato de envío no cambia.

### Fixed
- Atasco de timeout/cap con `faltan_datos` (N18b, Security, medio): al repostear
  la entrada a las 6 h, su `msg` es el aviso cuyo `message_id` ya se posteó al
  ingestar, así que el servidor respondía `skipped: ya procesado` → la entrada
  se retenía (blocked) y `main()` daba rc=1 en cada run; con la cola llena la
  cap la contaba como `perdida` (engañoso: el pedido existe, solo incompleto).
  Ahora, en timeout y en la cap, una entrada `faltan_datos` se postea con
  `reprocess: true` → el servidor devuelve `unchanged` → la entrada sale limpia
  y no se cuenta como `perdida`. Si el post falla, se rechaza o no confirma, la
  entrada se mantiene con su motivo y rc≠0 (nada en silencio).
- Búsqueda de relacionados sin tope de paginación (N18b, bajo): un `order_ref`
  común (p. ej. un número corto) podía paginar sin límite; `_search_related_envelopes`
  corta en `max_pages` (10) páginas por campo y devuelve todo lo encontrado
  hasta ahí, sin perder nada.
- Ruido de cola por pedidos ya completos (N18c): el aviso de envío no trae
  importe por diseño, y la rutina encolaba `faltan_datos` sin mirar el estado
  del pedido en la app, llenando la cola de entradas que Doveworker no necesitaba
  resolver. Ahora, antes de encolar (`falta_importe`/`falta_articulos`/
  `faltan_datos`) se consulta el pedido en solo lectura (`GET /api/orders/{oid}`
  si hay id, si no `GET /api/orders?store=&q=`, sin token) y se encola solo si
  de verdad le falta importe o artículos; si la consulta falla se encola igual
  (fail-safe). Al empezar cada run se revisan las entradas ya en cola y las de
  pedidos completos salen contadas como `resueltas=` (sin LLM). Una consulta por
  pedido y run (cache por `store`+`order_ref`); la capa pura sigue testeable por
  inyección (sin dependencia de red nueva).
- Extracción de referencia de pedido (N17b, extensión de N17, Security, medio):
  el filtro de fechas rechazaba solo la barra; una fecha con guiones
  (`12-05-2026`, `2026-05-12`, `1-2-2026`, `12-05-26`) seguía colándose como
  referencia y creando pedidos fantasma. `SLASH_DATE_RE` pasa a `DATE_RE` con
  forma `\d{1,4}[-/]\d{1,2}[-/]\d{1,4}`: rechaza barra y guiones (año de 4 o 2
  dígitos, mes y día de 1-2). La ref de amazon `402-1234567-1234567` (3 grupos
  de dígitos) no cae: su segmento central de 7 dígitos no encaja en `\d{1,2}` y
  además amazon usa `REF_AMAZON` sin pasar por `clean_ref`. Las refs legítimas
  (`ABC123/456`, `ABC/123/456`, numéricas, alfanuméricas) se conservan intactas.
  Tests: `test_fecha_con_guiones_no_es_ref` y
  `test_build_messages_fecha_con_guiones_no_crea_pedido`.
- Extracción de referencia de pedido (N17, regresión de N16, Security, medio):
  al admitir `/` en `clean_ref` (N16), las fechas con barra (`12/05/2026`,
  `2026-05-12`, `1/2/2026`) pasaban el filtro y se convertían en referencia de
  pedido, creando pedidos fantasma. Ahora el filtro de fechas (`DATE_RE`)
  rechaza cualquier fecha con barra en `clean_ref`. Las refs legítimas con barra
  (`ABC123/456`, `ABC/123/456`) y las de otras tiendas (numéricas,
  alfanuméricas, con guiones) se conservan intactas. Tests:
  `test_fecha_con_barra_no_es_ref` y
  `test_build_messages_fecha_con_barra_no_crea_pedido`.
- Extracción de referencia de pedido (N16, Security, medio): una ref con barra
  (p.ej. `ABC123/456`) se truncaba en la `/` porque ni el patrón de captura
  (`REF_KW`/`ALNUM_TOK`) ni el limpiador (`clean_ref`) admitían `/`. El token se
  cortaba y se creaba un pedido fantasma con la ref parcial. Ahora la `/` se
  admite en los tres puntos y la ref sale completa. Las refs de otras tiendas no
  cambian: numéricas (`810293847566`), alfanuméricas (`SHEIN2026120400789`) y con
  guiones (`402-1234567-1234567`); los falsos positivos (fechas `2026-12-04`,
  medidas `12-3`/`2.500`, `http:`) siguen fuera.
- `NEG_DELIVERY_RE` (N15, Security, bajo): la errata 'no ha sid entregado'
  (sin la 'o' de 'sido') no se descontaba y se leía como entrega hecha. La
  alternativa pasa de `ha sid[oa]` a `ha sid(?:o|a)?`, así la errata se descuenta
  igual. El resto de negaciones, `FUTURE_DELIVERY_RE`, `_is_notice` y el criterio
  de encolado no cambian.
- `parse_money` (N14, Security, bajo preexistente): un entero enorme (10^400)
  hacía que `math.isfinite` lanzara `OverflowError` al convertirlo a float y el
  mensaje reventaba en vez de descartarse. Ahora `parse_money` lo captura y
  devuelve `None`; el resto de formatos y el límite de `numeric(10,2)` no cambian.
- Parser de estado (N13b, Security): las negaciones en pasado se leían como
  entrega hecha — 'no se ha entregado', 'no ha sido entregado todavía' o
  'no entregado' casaban 'entregado' y devolvían `delivered`, el correo
  contaba como aviso de estado y salía de la cola. Ahora `status_for`
  descuenta las negaciones de entrega ('no (se )?ha (sido) entregado', 'no
  entregado', 'sin entregar', 'pendiente de entrega', …) antes de casar el
  pasado; 'ha sido entregado' y 'entregado el 3' siguen contando como entrega
  hecha y 'entrega fallida' sigue sin ser entrega. Regex de negación separada
  de la de futuro (N12): el criterio de encolado (N11) no cambia.
- Cola de espera: el post se daba por bueno con el transporte OK aunque el
  servidor respondiera `skipped`/`rejected` por mensaje — la entrada salía de
  la cola y la propuesta (p.ej. los artículos de un pedido ya creado) se
  perdía sin rastro (N13). Ahora `--pending-apply`, el timeout, la reevaluación
  y el tope comprueban el `action` de cada mensaje: solo `created`/`updated`/
  `unchanged` sacan la entrada; `skipped`/`rejected`/sin resultado la mantienen
  con motivo explícito (`no aplicado <mid>: <reason>`) y rc≠0, y la propuesta
  se guarda en la entrada para el próximo intento.
- Parser de estado (N12): la entrega prevista/futura se tomaba como entrega
  hecha — 'Su pedido será entregado entre el martes 1 y…' o 'Entrega
  estimada' devolvían `delivered`, el correo contaba como aviso de estado,
  salía de la cola y nunca se le pedía el importe al respaldo aunque el correo
  trajera el total. Ahora `status_for` descuenta las frases de entrega/envío
  en futuro o estimación ('será entregado', 'se entregará', 'será enviado',
  'entrega estimada/prevista', 'llegará', 'estimated delivery', 'arriving',
  'expected delivery', …) antes de casar los estados en pasado; solo
  'entregado/delivered/has recibido' en pasado cuentan como entrega hecha, y
  un asunto de entrega prevista ya no cuenta como aviso en la cola. 'out for
  delivery'/'en reparto' siguen siendo aviso (`out_for_delivery`). El criterio
  de encolado (N11) no cambia: sin total, `falta_importe` y lo resuelve el
  respaldo; nunca se inventa el importe.
- Cola de espera (N11): los avisos de envío/recogida/entrega se encolaban
  cuando faltaba el importe (9 de 11 entradas en una pasada real) y cada uno
  gastaba hasta 3 llamadas al LLM para acabar posteado sin campos. Ahora un
  aviso de estado (status de envío, tracking/carrier extraídos, o asunto de
  aviso) NO se encola: se postea tal cual aunque falte el importe.
  `falta_importe` solo si el correo no es aviso y no se extrajo status ni
  tracking (parece confirmación de pedido); `falta_articulos` solo si hay
  total y no hay items. Al cargar la cola se reevalúa el motivo de cada
  entrada: las que ya no cumplen criterio se postean tal cual en ese mismo
  run y salen, contándose en el resumen (`reeval: posteados=N fallidos=M`);
  lo que no se extrajo sigue vacío, nunca se inventa.
- Cola de espera (N10): el tope del enqueue (50 entradas) descartaba las más
  viejas sin postear ni contar (rc=0) — con la API caída y una ráfaga de más
  de 50 correos aplazados se perdían correos en silencio. Ahora, al llenarse
  la cola, la más vieja se postea tal cual (mismo camino de respaldo que el
  timeout, sin campos inventados); si el post falla y hay que liberar hueco,
  la entrada se retira pero cuenta como `perdida` en el resumen
  (`cap: posteados=N perdidas=M`, solo contadores) y el run devuelve rc≠0.
- Cola de espera (N8): el TTL de 24 h se aplicaba al cargar/guardar la cola y
  borraba entradas antes de que el timeout las postee — como el cursor del
  buzón ya había avanzado, el correo se perdía para siempre. La cola ya no
  poda al cargar; el tope de 50 se aplica en el enqueue. El timeout corre
  automático al inicio de cada run (además de `--pending-timeout` a mano):
  >6 h se postea tal cual; >24 h sin poder postearse cuenta como `perdida`
  en el resumen, da rc≠0 y la entrada se mantiene — nunca se borra en
  silencio.
- Cola de espera (N9): un entero JSON enorme (p. ej. `10^400` en `total` o
  `quantity`) reventaba `float()` con `OverflowError` sin capturar en la
  validación de propuestas; ahora se captura y la propuesta se rechaza.
- Parser de la rutina — precio en la línea siguiente (segundo caso real de
  tienda de regalos): «Nombre xN   | \n5.91 EUR» — el precio va en la línea
  posterior a nombre+cantidad, así que la variante de una línea no casaba y
  `items` salía vacío. Nueva `ITEM_NAME_QTY_NEXT_RE`: una sola línea de
  separación y la línea del precio debe contener solo la cifra (moneda
  opcional), por lo que «Total carrito: 5.91» no genera ítems falsos; la
  variante de una línea ya no duplica la entrada sin precio. `_body_text`
  normaliza NBSP (`\xa0` → espacio) para que «5.91\xa0EUR» se lea como
  «5.91 EUR». Test con el patrón exacto del correo real (tienda/ref
  sintéticas).
- Parser de la rutina — total e ítems (caso real de tienda de regalos
  promocionales): `total` ya no toma la primera aparición de «total», sino la de
  mayor prioridad (pagado/a pagar > importe/pedido/factura > total simple >
  carrito/subtotal), de modo que «Total pagado: 10,86 EUR» gana a «Total
  carrito: 5,91 EUR» y un «Total precios:» sin cifra no compite
  (`_extract_total` + `_total_rank`). `_items_generic` entiende además el orden
  inverso «Nombre xN [| precio]» (cantidad después del nombre, nombre limpio) y
  `ITEM_WITH_PRICE` acepta sufijo `EUR`/`USD`/`$` (antes el precio en EUR se
  comía en el nombre). Tests con el formato exacto y regresiones de lo ya soportado.
- `find_refs` (QA mayor): asunto y cuerpo se parsean POR SEPARADO (antes
  `subject + "\n" + body` permitía que un asunto acabado en «pedidos» cruzara
  el salto de línea y devorara la primera palabra del cuerpo → refs perdidas o
  desplazadas, el síntoma original del backfill). Digests (3+ refs) detectan
  ya los dos casos; tests con los repros exactos de QA.
- Menores QA del parser: `clean_ref` admite números puros desde 6 dígitos
  (`7654321`) manteniendo el rechazo de medidas/fechas;
  `_root_domain` correcto para 4+ niveles (`x.e.tiffosi.com→tiffosi`);
  `norm_amount` replica `parse_money` (ambiguos `21.900`/`1e308`→None, quita
  `€`) para no mandar lo que la app rechazaría; `From` leído del header crudo
  (un '@' en el display-name no desvía la tienda — policy=default lo deforma
  distinto según versión de Python); dominio no listado sin
  `Authentication-Results` → descarte `no_auth` (alineado con CONTRACT §5.1).
- ReDoS en el parser de la rutina (Security B1): `_body_text` usaba un regex con
  backtracking para bloques `<style>/<script>` (cuadrático con miles de aperturas
  sin cerrar — medido >300 s para 1,2 MB). Sustituido por `_strip_html` lineal con
  índices precalculados + tope de 400 KB del HTML y anclas `^$` sin `\s` en los
  patrones de artículos. Test de cota de tiempo incluido.
- Tests desanonimizados (Security B2): nombre del usuario, refs de pedido y
  shipment-ids vistos en el buzón real sustituidos por datos sintéticos.
- QA3 (menores): `page=0` en `/api/orders` ya no cae al modo histórico — se acota
  a 1 igual que los negativos. Importes no representables en `numeric(10,2)`
  (`|x| > 99999999.99`, p. ej. `999999999.99` o `1e308`) se tratan como ausentes
  en `parse_money` (total y unit_price) en vez de reventar el INSERT con
  "error interno"; documentado en CONTRACT §3 y AGENT_BRIEF.
- Importes no finitos (Security N7): `total`/`unit_price` con `NaN` o
  `±Infinity` (literales JSON) se descartan como ausentes en lugar de
  guardarse; un NUMERIC NaN en BD rompía el encoder JSON de `/api/orders`
  (500 permanente). Único origen de los Decimales del JSON: `parse_money`.
- Paginación robusta (Security N6): `page` se acota a 1..10000 (`clamp_page`) en
  `/api/orders` y `/history`; un `page` desbordante devolvía 500 por overflow del
  OFFSET bigint. Fuera de rango → lista vacía con `total`/`pages` correctos.
- `received_at` obligatorio en `/api/ingest` (CONTRACT v1): mensaje sin fecha →
  `rejected` ("falta received_at"), traiga status o no, sin tocar el pedido ni
  marcarlo como procesado. Antes un mensaje sin fecha saltaba el guard de
  monotonía y podía retroceder pedidos.
- Piso de estados terminales: desde `delivered`/`cancelled`/`returned` el ingest
  solo acepta `returned`; ningún correo (aunque sea de fecha futura) reactiva a
  estados intermedios. El PATCH manual sigue siendo override libre.
- `parse_money`: separador único con más de 2 decimales (`"1,234"`, `"12,3456"`,
  `"1.234"`) ahora se rechaza como ambiguo en lugar de adivinarlo.
- Regresión de estado por correos fuera de orden (QA): guard de monotonía en
  ingest — mensajes anteriores al último evento no cambian estado, no crean
  evento, no reemplazan artículos y solo rellenan campos vacíos.
- `parse_money` acepta formatos europeos: `"59,90"`, `"1.234,56"`, `"1,234.56"`;
  descarta grupos de miles mal formados (antes se perdían en silencio).

### Security
- A1: `tracking_url`/`image_url` aceptan solo esquemas `http(s)`; enlace de
  seguimiento con `rel="noopener noreferrer"` y `referrerpolicy="no-referrer"`.
- A2: middleware anti-CSRF (403 en mutaciones cross-site por
  `Sec-Fetch-Site`/`Origin`); corregida la comparación de origen: igualdad
  exacta de (esquema, host, puerto) con puertos implícitos resueltos.
- M2: cuerpo ≤1 MB (413 sin lectura completa) + cotas por campo.
- M3: comparación de token en tiempo constante (`hmac.compare_digest`).
- M4: contenedor no-root, `cap_drop ALL`, `no-new-privileges`, rootfs
  `read_only` + tmpfs, límites de memoria y PIDs.
- L1/L2: `openapi_url=None`; errores internos del ingest no revelan tipos.
