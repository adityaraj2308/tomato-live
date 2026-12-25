"""Isolated in-process HTTP benchmark, including the real background worker."""

import asyncio, httpx, os, secrets, tempfile
from simulate import simulate


async def run():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            TOMATO_VAULT="",
            JWT_SECRET=secrets.token_hex(32),
            WEBHOOK_SECRET=secrets.token_hex(32),
            ENABLE_EVAL="true",
            DB_PATH=os.path.join(tmp, "bench.db"),
        )
        from main import app, db

        async with app.router.lifespan_context(app):
            assert len(app.openapi()["paths"]) >= 10
            await asyncio.wait_for(simulate(300, httpx.ASGITransport(app=app)), 120)
        db.close()


if __name__ == "__main__":
    asyncio.run(run())
