FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY db ./db
COPY app ./app
COPY scripts ./scripts

# imagen de desarrollo/tests: misma base + pytest/httpx
FROM base AS dev
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY pytest.ini ./
COPY tests ./tests
CMD ["pytest", "-q"]

FROM base AS prod
EXPOSE 8510
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8510"]
