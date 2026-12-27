"""Single Render writer. Reload from the signed checkpoint after a fenced deployment."""

import asyncio
import logging
import os
import sys
import tempfile
import time
import uvicorn


async def serve(app, server):
    task = asyncio.create_task(server.serve())
    while not task.done():
        vault = getattr(app.state, "vault", None)
        if vault and vault.stale.is_set() and not server.should_exit:
            logging.error("Newer remote revision detected. Draining stale writer.")
            server.should_exit = True
            await task
            return True
        await asyncio.sleep(0.5)
    await task
    if not server.started:
        raise SystemExit(1)
    return False


if __name__ == "__main__":
    remote = bool(os.getenv("TOMATO_VAULT") and os.getenv("RENDER"))
    if remote:
        # Render storage is ephemeral. Never replace an existing database file.
        workspace = tempfile.TemporaryDirectory(prefix="tomato-")
        os.environ["DB_PATH"] = os.path.join(workspace.name, "live.db")
    from main import app

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=int(os.getenv("PORT", "8000")),
            access_log=False,
            timeout_graceful_shutdown=8,
        )
    )
    if asyncio.run(serve(app, server)):
        if not remote:
            raise SystemExit(75)
        time.sleep(2)
        os.execv(sys.executable, [sys.executable, __file__])
