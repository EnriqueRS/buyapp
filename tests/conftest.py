"""Fixtures: app real + BD real (ver README). Datos aislados por tienda de test."""
import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.db import conninfo_from_env
from app.main import app

RUN = uuid.uuid4().hex[:8]
TEST_STORE = f"pytest-{RUN}"
MID_PREFIX = f"pytest-{RUN}-"
MID_FIX = MID_PREFIX + "fix-b1"


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c
    # limpieza: solo datos de esta ejecución de tests (incluye sufijos -pg, -mt…)
    with psycopg.connect(conninfo_from_env()) as conn:
        conn.execute("DELETE FROM orders WHERE store LIKE %s", (TEST_STORE + "%",))
        conn.execute("DELETE FROM processed_messages WHERE message_id LIKE %s",
                     (MID_PREFIX + "%",))
        conn.commit()


@pytest.fixture(scope="session")
def auth():
    return {"Authorization": f"Bearer {os.environ['INGEST_TOKEN']}"}


def msg(mid_suffix, order_ref, **kw):
    body = {"message_id": MID_PREFIX + mid_suffix, "store": TEST_STORE,
            "order_ref": order_ref,
            "received_at": kw.pop("received_at", "2026-12-04T12:00:00Z")}
    body.update(kw)
    return body
