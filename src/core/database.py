"""Asynchronous database engine and session dependency."""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base
from src.core.config import settings

Base = declarative_base()

# Configure Async Engine
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    future=True,
    pool_pre_ping=True
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)


async def get_db_session() -> AsyncSession:
    """FastAPI dependency for database sessions."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def set_rls_context(
    db: AsyncSession, organization_id: str, project_id: str | None = None,
) -> None:
    """Set transaction-local RLS context for the current session."""
    await db.execute(
        text("SELECT set_config('baseline.organization_id', :oid, true)"),
        {'oid': organization_id},
    )
    if project_id:
        await db.execute(
            text("SELECT set_config('baseline.project_id', :pid, true)"),
            {'pid': project_id},
        )
