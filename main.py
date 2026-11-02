import logging
from contextlib import asynccontextmanager
from datetime import datetime
import os

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from config.database import init_database, close_pool
from config.catalog import close_catalog
from routes import auth, users, stations, bookings, sessions, billing, content, admin, fleets, shop

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await init_database()
    except Exception as exc:
        logger.exception("Database initialization failed during startup: %s", exc)
        raise
    yield
    try:
        await close_pool()
    except Exception as exc:
        logger.exception("Database shutdown failed: %s", exc)
    await close_catalog()

app = FastAPI(title="Charge Connect API", lifespan=lifespan, redirect_slashes=False)

origins = os.getenv("CORS_ORIGINS", "")
allow_origins = [o.strip() for o in origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["*"]
)

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(fleets.router)
app.include_router(stations.router)
app.include_router(bookings.router)
app.include_router(sessions.router)
app.include_router(billing.router)
app.include_router(content.router)
app.include_router(admin.router)
app.include_router(shop.router)

@app.get("/")
def root():
    return {"status": "ok"}

@app.get("/health")
def health():
    return {"status": "healthy"}

@app.get("/api/health")
async def health_check():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}

@app.get("/api/config/mappls")
async def get_mappls_config():
    return {"apiKey": os.getenv("MAPPLS_API_KEY", "")}