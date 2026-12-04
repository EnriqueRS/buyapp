FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN useradd -u 1000 -m appuser
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=appuser:appuser db ./db
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser scripts ./scripts

# imagen de desarrollo/tests: misma base + pytest/httpx
FROM base AS dev
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY --chown=appuser:appuser pytest.ini ./
COPY --chown=appuser:appuser tests ./tests
USER appuser
# cacheprovider off: rootfs read-only en tests
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS prod
USER appuser
EXPOSE 8510
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8510"]
