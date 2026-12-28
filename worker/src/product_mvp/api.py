"""Composition root and stable ASGI application entrypoint."""
from contextlib import asynccontextmanager

from fastapi import FastAPI
from product_mvp import __version__
from product_mvp.config import get_settings
from product_mvp.runtime.poller import runtime_bridge_lifespan
from product_mvp.web.operator.table_host import ProjectionHost
from product_mvp.web.operator.routes import create_operator_router
from product_mvp.web.operator.security import operator_security
from product_mvp.web.runtime import create_runtime_router
from product_mvp.web.system import router as system_router

projection = ProjectionHost()


@asynccontextmanager
async def lifespan(application):
    async with runtime_bridge_lifespan(get_settings)(application), projection.running(get_settings()):
        yield


app = FastAPI(
    title="Product Data MVP Worker",
    version=__version__,
    docs_url="/docs",
    redoc_url=None,
    lifespan=lifespan,
)
app.state.operator_security = operator_security
app.include_router(create_operator_router(get_settings, security=app.state.operator_security,
                                           table_projection=projection))
app.include_router(create_runtime_router(get_settings))
app.include_router(system_router)
