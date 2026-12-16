import time

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from starlette.middleware.base import BaseHTTPMiddleware


def make_app(with_middleware: bool = False) -> FastAPI:
    app = FastAPI()

    if with_middleware:

        async def passthrough(request, call_next):
            return await call_next(request)

        app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)

    @app.get("/block")
    async def block():
        time.sleep(0.5)
        return {}

    @app.get("/stream")
    async def stream():
        async def body():
            yield b"a"
            time.sleep(0.5)
            yield b"b"

        return StreamingResponse(body())

    return app
