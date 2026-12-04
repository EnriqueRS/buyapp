# Changelog

Formato [Keep a Changelog](https://keepachangelog.com/es/1.1.0/).

## [Unreleased]

### Added
- Implementación inicial de buyapp: API FastAPI (`/api/ingest` idempotente,
  `/api/orders`, `/health`), dashboard Jinja2 en español con tema oscuro,
  esquema SQL idempotente aplicado al arrancar, Dockerfile + compose con
  healthcheck, seed de datos demo y tests pytest de los casos del SPEC.
- Tests de seguridad (XSS por esquema de URL, anti-CSRF por Origin,
  límite de cuerpo y de longitud de campos, `openapi.json` oculto).

### Fixed
- Regresión de estado por correos fuera de orden (QA): guard de monotonía en
  ingest — mensajes anteriores al último evento no cambian estado, no crean
  evento, no reemplazan artículos y solo rellenan campos vacíos.
- `parse_money` acepta formatos europeos: `"59,90"`, `"1.234,56"`, `"1,234.56"`;
  descarta grupos de miles mal formados (antes se perdían en silencio).

### Security
- A1: `tracking_url`/`image_url` aceptan solo esquemas `http(s)`; enlace de
  seguimiento con `rel="noopener noreferrer"` y `referrerpolicy="no-referrer"`.
- A2: middleware anti-CSRF (403 en mutaciones cross-site por
  `Sec-Fetch-Site`/`Origin`).
- M2: cuerpo ≤1 MB (413 sin lectura completa) + cotas por campo.
- M3: comparación de token en tiempo constante (`hmac.compare_digest`).
- M4: contenedor no-root, `cap_drop ALL`, `no-new-privileges`, rootfs
  `read_only` + tmpfs, límites de memoria y PIDs.
- L1/L2: `openapi_url=None`; errores internos del ingest no revelan tipos.
