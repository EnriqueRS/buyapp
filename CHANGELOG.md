# Changelog

Formato [Keep a Changelog](https://keepachangelog.com/es/1.1.0/).

## [Unreleased]

### Added
- Implementación inicial de buyapp: API FastAPI (`/api/ingest` idempotente,
  `/api/orders`, `/health`), dashboard Jinja2 en español con tema oscuro,
  esquema SQL idempotente aplicado al arrancar, Dockerfile + compose con
  healthcheck, seed de datos demo y tests pytest de los casos del SPEC.
