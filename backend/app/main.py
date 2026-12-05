"""FastAPI Main Application for Sortify."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.app.core.config import settings
from backend.app.core.exceptions import ERROR_RESPONSES, register_exception_handlers
from backend.app.middleware.telemetry import TelemetryMiddleware
from backend.app.routers import auth, classify, feedback, history, rules, stats, uploads
from backend.app.services.model_service import model_service


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Ensure model weights are loaded and warmed up before live traffic."""
    model_service.ensure_loaded()
    model_service.warmup()
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Sortify Waste Sorting & Classification Backend API",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    responses=ERROR_RESPONSES,
    lifespan=lifespan,
)
register_exception_handlers(app)

# Log routed requests and errors inside the outer CORS wrapper.
app.add_middleware(TelemetryMiddleware)

# Week 1 learning route stays at /upload-image, outside the /api prefix.
app.include_router(uploads.router, tags=["Uploads"])

# Mount domain-specific API routers under /api
app.include_router(classify.router, prefix="/api", tags=["Classification"])
app.include_router(rules.router, prefix="/api", tags=["Rules"])
app.include_router(auth.router, prefix="/api", tags=["Auth"])
app.include_router(history.router, prefix="/api", tags=["History"])
app.include_router(stats.router, prefix="/api", tags=["Stats"])
app.include_router(feedback.router, prefix="/api", tags=["Feedback"])


@app.get("/health")
def health_check():
    """Service liveness check endpoint confirming server availability."""
    return {"status": "ok"}


@app.get("/health/ready")
def readiness_check():
    """Service readiness check confirming the classification model is loaded."""
    model_service.ensure_loaded()
    ready = model_service.model is not None
    payload = {
        "status": "ready" if ready else "unavailable",
        "model_loaded": ready,
        "backend": model_service.backend_name,
        "model_version": model_service.model_version,
        "classes": model_service.class_names,
    }
    if not ready:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=payload
        )
    return payload


# Wrap the error handler too so unexpected failures carry CORS headers.
fastapi_app = app
app = CORSMiddleware(
    fastapi_app,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Inference-Ms", "X-Model-Version"],
)
