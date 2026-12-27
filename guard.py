"""ASGI request budget and structured telemetry. Never log tokens or bodies."""

import time, json, logging, uuid
from starlette.responses import JSONResponse


class Guard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        rid = uuid.uuid4().hex

        vault = getattr(scope["app"].state, "vault", None)
        if vault and vault.stale.is_set() and scope["path"].startswith("/api/"):
            return await JSONResponse(
                {"error": {"code": 503, "message": "Refreshing order state"}},
                status_code=503,
                headers={"Retry-After": "5"},
            )(scope, receive, send)
        rejected = False

        async def respond(message):
            nonlocal rejected
            if rejected:
                return
            if message["type"] == "http.response.start":
                path = scope["path"]
                critical = path.startswith(
                    ("/api/orders", "/api/admin/retry/")
                ) or path.endswith(
                    (
                        "/accept",
                        "/webhook",
                        "/payments",
                        "/actors",
                        "/lab/start",
                        "/lab/start/",
                    )
                )
                if (
                    scope["method"] == "POST"
                    and critical
                    and message["status"] < 300
                    and (scope.get("client") or [""])[0] != "showcase"
                ):
                    vault = scope["app"].state.vault
                    if not await vault.confirmed():
                        rejected = True
                        error = JSONResponse(
                            {
                                "error": {
                                    "code": 503,
                                    "message": "Storage confirmation unavailable. Check current state before retrying.",
                                }
                            },
                            503,
                            headers={"X-Request-ID": rid},
                        )
                        return await error(scope, receive, send)
                message["headers"].extend(
                    [
                        (b"x-request-id", rid.encode()),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"strict-origin-when-cross-origin"),
                        (b"cache-control", b"no-store"),
                    ]
                )
                ms = round(1000 * (time.monotonic() - start), 2)
                if (
                    ms > 250
                    or message["status"] >= 400
                    or scope["path"].endswith("/accept")
                ):
                    logging.getLogger("uvicorn.error").info(
                        json.dumps(
                            dict(
                                request_id=rid,
                                path=getattr(scope.get("route"), "path", "unknown"),
                                status=message["status"],
                                ms=ms,
                            )
                        )
                    )
            await send(message)

        if scope["method"] in ("POST", "PUT", "PATCH"):
            buf = bytearray()
            while True:
                part = await receive()
                if part["type"] == "http.disconnect":
                    return
                buf.extend(part.get("body", b""))
                if len(buf) > 65536:
                    return await JSONResponse(
                        {"error": {"code": 413, "message": "Request exceeds 64 KiB"}},
                        413,
                    )(scope, receive, respond)
                if not part.get("more_body"):
                    break
            replay = [{"type": "http.request", "body": bytes(buf), "more_body": False}]

            async def body():
                if replay:
                    return replay.pop()
                return await receive()

            return await self.app(scope, body, respond)
        return await self.app(scope, receive, respond)
