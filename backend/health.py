from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
import rag
from data_gen import engine
from schemas import HealthResponse, LivenessResponse
import logging

router = APIRouter()
logger = logging.getLogger(__name__)


def _request_id_for_log() -> str:
    """Return the active request id so readiness failures can be correlated."""
    # Imported lazily: main imports this module during startup, so a module-level
    # import of main would be circular. By request time main is fully loaded.
    from main import request_id_var

    return request_id_var.get() or "-"


@router.get("/health/live", response_model=LivenessResponse)
async def liveness_check():
    """Report only that the process is running; never probe dependencies."""
    return {"status": "ok"}


def _readiness_response() -> JSONResponse:
    """Probe dependencies and build the readiness payload with the right code."""
    dependencies: dict[str, str] = {}

    database_ready = False
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        dependencies["database"] = "connected"
        database_ready = True
    except Exception:
        # Log details server-side only; the client sees a safe status string.
        logger.exception(
            "Database readiness probe failed [request_id=%s]", _request_id_for_log()
        )
        dependencies["database"] = "not available"

    # Import the module, not its current values: rag reassigns these globals on
    # rebuild and reset, and a by-value import would never observe that change.
    rag_ready = False
    try:
        rag_ready = rag.is_ready()
    except Exception:
        logger.exception(
            "RAG readiness probe failed [request_id=%s]", _request_id_for_log()
        )

    dependencies["vector_store"] = "initialized" if rag_ready else "not initialized"
    dependencies["qa_chain"] = "initialized" if rag_ready else "not initialized"

    ready = database_ready and rag_ready
    payload = HealthResponse(
        status="ready" if ready else "not ready",
        dependencies=dependencies,
    ).model_dump()
    return JSONResponse(status_code=200 if ready else 503, content=payload)


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse}},
)
@router.get(
    "/health/ready",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse}},
)
async def readiness_check():
    """Return 200 only when every required dependency is available, else 503."""
    return _readiness_response()
