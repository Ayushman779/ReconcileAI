"""ASGI authentication, bounded JSON input and safe service errors."""

import json
import secrets
from uuid import uuid4

from starlette.responses import JSONResponse


MAX_REQUEST_BYTES = 10 * 1024 * 1024


def error_response(status, code, request_id, *, headers=None):
    return JSONResponse({"error_code": code, "request_id": request_id}, status_code=status,
                        headers={"X-Request-ID": request_id, **(headers or {})})


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_JSON_FIELD")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("INVALID_JSON_CONSTANT")


def _same_origin_workspace(scope):
    """Accept browser requests only from the app's own loopback origin."""
    client = scope.get("client")
    server = scope.get("server")
    if not client or client[0] != "127.0.0.1" or not server or scope.get("scheme") != "http":
        return False
    headers = {}
    for name, value in scope["headers"]:
        headers.setdefault(name.lower(), []).append(value)
    host = headers.get(b"host", [])
    local_hosts = [[name if server[1] == 80 else name + b":" + str(server[1]).encode("ascii")]
                   for name in (b"127.0.0.1", b"localhost")]
    return (host in local_hosts
            and headers.get(b"sec-fetch-site") == [b"same-origin"]
            and headers.get(b"sec-fetch-mode") == [b"same-origin"]
            and headers.get(b"x-reconcile-workspace") == [b"local"]
            and (b"origin" not in headers or headers[b"origin"] == [b"http://" + host[0]])
            and not any(name == b"forwarded" or name.startswith(b"x-forwarded-") for name in headers))


class LocalAccessMiddleware:
    def __init__(self, app, api_keys, browser_owner=None):
        self.app, self.api_keys = app, dict(api_keys)
        self.browser_owner = browser_owner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = "req-" + uuid4().hex
        state = scope.setdefault("state", {})
        state["api_request_id"] = request_id
        # Avoid trusting/logging a caller-supplied tracing identifier.
        scope["headers"] = [(key, value) for key, value in scope.get("headers", []) if key.lower() != b"x-request-id"]
        scope["headers"].append((b"x-request-id", request_id.encode("ascii")))
        protected = scope["path"].startswith("/api/") and scope["path"] != "/api/health"
        if protected:
            headers = [value for key, value in scope["headers"] if key.lower() == b"authorization"]
            token = None
            if len(headers) == 1:
                try:
                    scheme, candidate = headers[0].decode("ascii").split(" ", 1)
                    if scheme.lower() == "bearer" and 32 <= len(candidate) <= 256:
                        token = candidate
                except (UnicodeError, ValueError):
                    pass
            owner = None
            if token is not None:
                for identity, key in self.api_keys.items():
                    if secrets.compare_digest(token, key):
                        owner = identity
            if not headers and self.browser_owner and _same_origin_workspace(scope):
                owner = self.browser_owner
            if owner is None:
                return await error_response(401, "UNAUTHORIZED", request_id,
                    headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            state["owner_id"] = owner
        if protected and scope["method"] in {"POST", "PUT", "PATCH"}:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > MAX_REQUEST_BYTES:
                    return await error_response(413, "REQUEST_TOO_LARGE", request_id)(scope, receive, send)
                if not message.get("more_body", False):
                    break
            try:
                json.loads(bytes(body), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            except (ValueError, UnicodeError, RecursionError):
                return await error_response(422, "INVALID_JSON", request_id)(scope, receive, send)
            consumed = False
            original_receive = receive

            async def replay_receive():
                nonlocal consumed
                if not consumed:
                    consumed = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await original_receive()

            receive = replay_receive
        start = None
        sent = False
        replaced = False

        async def guarded_send(message):
            nonlocal start, sent, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] == "http.response.body" and not sent:
                content_type = dict(start.get("headers", [])).get(b"content-type", b"") if start else b""
                if protected and start and 200 <= start["status"] < 300 and not content_type:
                    # SDK 1.1.26 tracing may turn unexpected errors into an empty
                    # 200. Our JSON API never has a successful empty response.
                    replaced = True
                    return await error_response(500, "INTERNAL_ERROR", request_id)(scope, receive, send)
                if start:
                    start["headers"] = [(key, value) for key, value in start.get("headers", []) if key.lower() != b"x-request-id"]
                    start["headers"].append((b"x-request-id", request_id.encode("ascii")))
                    if protected:
                        start["headers"].append((b"cache-control", b"no-store"))
                    await send(start)
                sent = True
            await send(message)

        try:
            await self.app(scope, receive, guarded_send)
        except Exception:
            if not sent and not replaced:
                await error_response(500, "INTERNAL_ERROR", request_id)(scope, receive, send)
