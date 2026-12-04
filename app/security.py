"""Middlewares ASGI de seguridad: límite de cuerpo y guarda anti-CSRF por origen.

- BodyLimit: rechaza (413) cuerpos > max_body sin leerlos enteros; corta el
  stream si el cliente no manda Content-Length.
- OriginGuard: en métodos mutantes (POST/PATCH/PUT/DELETE) devuelve 403 si
  Sec-Fetch-Site == cross-site o, si falta esa cabecera, si Origin no coincide
  con el Host de la petición. Sin Origin (curl, rutina) se permite: la autenticación
  real de esas rutas es el bearer (ingest/PATCH) o el entorno LAN (formulario).
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

UNSAFE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}


def _headers_dict(scope) -> dict[bytes, bytes]:
    return {k.lower(): v for k, v in scope.get("headers", [])}


async def _send_json(send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})


def _same_origin(origin: str, host_header: str, scheme: str) -> bool:
    """Igualdad EXACTA de tríos (esquema, host, puerto), resolviendo puertos
    implícitos: Origin sin puerto usa el de su esquema; Host sin puerto usa el
    del esquema de la petición. Origin con userinfo o sin host → no mismo
    origen (2026-12-04: la versión anterior ignoraba esquema y puertos)."""
    o = urlsplit(origin)
    if not o.scheme or not o.hostname:
        return False
    if o.username is not None or o.password is not None:
        return False
    try:
        op = o.port or (443 if o.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    hh = host_header.strip()
    if hh.startswith("["):
        hname, _, rest = hh[1:].partition("]")
        hport = rest[1:] if rest.startswith(":") else ""
    elif hh.count(":") == 1:
        hname, _, hport = hh.partition(":")
    else:
        hname, hport = hh, ""
    if not hname:
        return False
    try:
        hp = int(hport) if hport else (443 if scheme.lower() == "https" else 80)
    except ValueError:
        return False
    return (o.scheme.lower() == scheme.lower()
            and o.hostname.lower() == hname.lower() and op == hp)


class OriginGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method", "").upper() not in UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return
        h = _headers_dict(scope)
        sfs = h.get(b"sec-fetch-site", b"").decode("latin-1").strip().lower()
        if sfs == "cross-site":
            await _send_json(send, 403, {"detail": "origen cross-site no permitido"})
            return
        if not sfs:
            origin = h.get(b"origin")
            if origin:
                host = h.get(b"host", b"").decode("latin-1")
                if not _same_origin(origin.decode("latin-1"), host,
                                    scope.get("scheme", "http")):
                    await _send_json(send, 403, {"detail": "origen no permitido"})
                    return
        await self.app(scope, receive, send)


class BodyLimit:
    def __init__(self, app, max_body: int = 1_048_576):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method", "").upper() not in UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return
        cl = _headers_dict(scope).get(b"content-length", b"")
        if cl.isdigit() and int(cl) > self.max_body:
            await _send_json(send, 413, {"detail": "cuerpo demasiado grande"})
            return
        state = {"read": 0, "tripped": False}

        async def limited_receive():
            msg = await receive()
            if msg["type"] == "http.request" and not state["tripped"]:
                state["read"] += len(msg.get("body") or b"")
                if state["read"] > self.max_body:
                    state["tripped"] = True
                    await _send_json(send, 413, {"detail": "cuerpo demasiado grande"})
                    return {"type": "http.disconnect"}
            return msg

        async def guarded_send(message):
            if state["tripped"]:
                return
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
