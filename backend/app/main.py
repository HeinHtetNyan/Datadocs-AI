from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.api.routes import documents, health
from app.api.routes.admin import router as admin_router
from app.api.routes.auth import me_router, router as auth_router
from app.api.routes.reports import router as reports_router
from app.core.config import settings
from app.core.database import Base, engine
from app.models import credits_ledger as _  # noqa: F401 — registers table for create_all
from app.core.logging import configure_logging
from app.core.middleware import IPRateLimitMiddleware, RequestIDMiddleware

configure_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate critical environment variables before accepting any traffic.
    settings.validate_required()
    # Ensure the PostgreSQL ENUM type exists before create_all tries to reference it.
    # The DO block is idempotent: a duplicate_object exception is swallowed silently.
    with engine.connect() as conn:
        conn.execute(text("""
            DO $$ BEGIN
                CREATE TYPE credit_reason AS ENUM ('upload', 'admin_adjust');
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$;
        """))
        conn.commit()
    # Create tables for any new columns / indexes added since the last deploy.
    Base.metadata.create_all(bind=engine)
    yield
    # Shutdown: nothing to clean up for now.


app = FastAPI(
    title="Receipt Processing Service",
    description="Upload a receipt image and get structured JSON back.",
    version="1.0.0",
    lifespan=lifespan,
)

# Middleware is applied in reverse registration order (last added = outermost).
# RequestIDMiddleware runs first so every downstream log has a request_id.
app.add_middleware(IPRateLimitMiddleware, limit_per_min=settings.IP_RATE_LIMIT_PER_MIN)
app.add_middleware(RequestIDMiddleware)

app.include_router(auth_router, prefix="/auth", tags=["Auth"])
app.include_router(me_router, tags=["Auth"])
app.include_router(admin_router, prefix="/admin", tags=["Admin"])
app.include_router(reports_router, prefix="/reports", tags=["Reports"])
app.include_router(documents.router, prefix="/documents", tags=["Documents"])
app.include_router(health.router, tags=["Operations"])
