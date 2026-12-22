import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .db import get_engine
from .engine.runner import recover_interrupted
from .engine.fixapply import recover_interrupted as recover_fixes
from .web.routes import fixes, idfields, orgs, pipelines, projects, runs

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_engine()
    recover_interrupted()
    recover_fixes()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="SF Org Analyzer", lifespan=lifespan)
    for module in (projects, orgs, idfields, pipelines, runs, fixes):
        app.include_router(module.router)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app


app = create_app()
