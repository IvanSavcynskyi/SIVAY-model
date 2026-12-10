"""ASGI entrypoint: uvicorn app.main:app."""
from contextlib import asynccontextmanager

from datetime import date
import logging

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException

from app.api.routes import read_indices, router
from app.api.security import require_api_key
from app.config import Settings
from app.service import RecommendationService

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None,
               service: RecommendationService | None = None) -> FastAPI:
    configured = settings or (service.settings if service else Settings())
    @asynccontextmanager
    async def lifespan(application):
        application.state.service = service or RecommendationService(configured)
        try:
            yield
        finally:
            application.state.service.storage.close()

    application = FastAPI(title="SIVAY", version="0.1.0", lifespan=lifespan,
                          dependencies=[Depends(require_api_key)],
                          description="Відтворювані рекомендації культур з журналом розрахунку.")
    application.state.settings = configured
    application.include_router(router, prefix="/v1")

    @application.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.url.path == "/v1/recommendations":
            issues = [(error["loc"][:2], error["type"]) for error in exc.errors()]
            logger.warning("Invalid recommendation request fields: %s", issues)
        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(HTTPException)
    async def http_error(request, exc):
        if request.url.path == "/v1/recommendations" and exc.status_code == 422:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
            logger.warning("Invalid recommendation request: %s", code)
        return await http_exception_handler(request, exc)

    if configured.cors_origins:
        application.add_middleware(CORSMiddleware, allow_origins=configured.cors_origins,
                                  allow_methods=["GET", "POST", "PUT", "OPTIONS"],
                                  allow_headers=["Content-Type", "Authorization"])

    @application.get("/api/fields/{field_id}/indices", tags=["platform"])
    def platform_indices(field_id: str, request: Request,
                         index: str = Query(default="NDVI", pattern="^(NDVI|NDMI)$"),
                         from_date: date | None = Query(default=None, alias="from"),
                         to: date | None = None):
        payload = read_indices(field_id, request, index, from_date, to)
        return {"field_id": field_id, "available_at": payload["available_at"],
                **payload["data"]}

    return application


app = create_app()
