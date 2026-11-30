"""Entry point for the FastAPI backend.

This file wires up the routers, creates the tables, seeds the guides and
warms up the models in the background so the first request is not slow."""

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from fastapi.middleware.cors import CORSMiddleware
from backend.app.config import settings
from backend.app.database import seed_database, engine
import threading
from backend.app.rag_engine import RAGEngine
from backend.app import career_catalogue, recommender
# One router per area of the app: login, coach chat, guides, feedback, admin, assessment, careers, interviews.
from backend.app.routers import auth, chat, resources, feedback, admin, career, careers, interviews


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run start-up work (tables, seeding, model warm-up) before the API takes requests."""
    print("=" * 60)
    print("Starting the AI Career Coach API...")
    # Refuse to start with a weak secret key, because the key signs every login token.
    if len(settings.SECRET_KEY) < 32:
        raise RuntimeError("Set SECRET_KEY to a random value of at least 32 characters in backend/.env")
    print("1. Initializing and seeding database...")
    # Create the tables and add any new guides.
    seed_database()
    print("2. Initializing optional RAG vector retriever...")
    try:
        # Load the retriever and the passage vectors once, before any chat request.
        RAGEngine.get_instance()
        print("RAG retriever is ready.")
    except Exception as exc:
        # Core API routes (including structured career assessment) can run
        # without the optional trained retriever assets.
        print(f"[RAG] Retriever unavailable; continuing without resource retrieval: {exc}")
    print("3. Loading the career recommender in the background...")
    # Load the recommender in a background thread so the server is ready sooner.
    threading.Thread(target=recommender.warm_up, daemon=True).start()
    # Read the career catalogue now too, so the first visit to the Career Explorer does not wait for it.
    threading.Thread(target=career_catalogue.load_catalogue, daemon=True).start()
    print("System initialization complete. API is ready to accept requests.")
    print("=" * 60)
    # Everything above runs at start-up; the server handles requests from here.
    yield
    print("Shutting down API server.")


# The FastAPI app; its automatic documentation is at /docs.
app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Backend API supporting the Strathmore University Intelligent Career Guidance Assistant using RAG.",
    lifespan=lifespan,
)

# Native Android clients do not use CORS. Add trusted browser origins via CORS_ORIGINS if needed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API Routers
# Every endpoint starts with /api, e.g. /api/career/assess.
app.include_router(auth.router, prefix=settings.API_PREFIX)
app.include_router(chat.router, prefix=settings.API_PREFIX)
app.include_router(resources.router, prefix=settings.API_PREFIX)
app.include_router(feedback.router, prefix=settings.API_PREFIX)
app.include_router(admin.router, prefix=settings.API_PREFIX)
app.include_router(career.router, prefix=settings.API_PREFIX)
app.include_router(careers.router, prefix=settings.API_PREFIX)
app.include_router(interviews.router, prefix=settings.API_PREFIX)


@app.get("/")
def root():
    """Simple welcome message so you can see the API is running."""
    return {
        "status": "online",
        "service": settings.PROJECT_NAME,
        "docs_url": "/docs",
        "health_check": f"{settings.API_PREFIX}/health",
    }


@app.get(f"{settings.API_PREFIX}/health")
def health_check():
    """Used by the app's connection screen to check the backend is reachable."""
    try:
        # Run a tiny query to prove the database is reachable.
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database is unavailable") from exc
    return {
        "status": "healthy",
        "version": settings.VERSION,
        "retriever_loaded": RAGEngine._instance is not None,
    }
