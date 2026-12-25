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

        async def respond(message):
            if message["type"] == "http.response.start":
                message["headers"].extend(
                    [
                        (b"x-request-id", rid.encode()),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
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
