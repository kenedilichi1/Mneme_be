from collections.abc import AsyncGenerator

from pgvector.sqlalchemy import Vector  # noqa: F401 – re-exported for model use
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings

engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)

# Autocommit session factory for rate-limit / OTP-lockout / token-reuse
# writes. Each statement commits as it executes, so counters survive failed
# requests (a 4xx raised from a route would roll back the request session)
# and never hold row locks past the write. Only use it for single-statement
# writes: multi-statement work here is not atomic. This is the documented
# exception to "get_db owns the commit" (MNE-23).
def make_security_sessionmaker(
    bind: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=bind.execution_options(isolation_level="AUTOCOMMIT"),
        expire_on_commit=False,
        autoflush=False,
    )


SecuritySessionLocal = make_security_sessionmaker(engine)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session used in FastAPI route dependencies.

    Transaction policy (MNE-23): get_db owns the commit. Services and
    repositories flush but never commit; a raised exception rolls the whole
    request back. The only sanctioned exceptions are:

    1. ``get_security_session`` (below) — rate-limit and OTP-lockout counters
       must survive failed requests, so they use their own autocommit session.
    2. ``DocumentRepository.commit`` in ``DocumentService`` — called out
       explicitly at each call site: the oversized-upload path must
       persist ``status="failed"`` despite raising 413; the normal confirm
       path must commit *before* publishing to RabbitMQ, because the worker
       skips (and acks) messages whose document row is not committed yet;
       and delete_document must commit the row removal *before* removing
       the storage object (MNE-21).
    3. ``ConversationRepository.commit`` in ``ChatService`` — the document
       Q&A endpoint streams its answer, so each turn (question, then
       answer + citations) is committed as it is produced; a client
       disconnect or mid-stream failure must not lose history.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_security_session() -> AsyncGenerator[AsyncSession, None]:
    """Autocommit session for rate-limit hits, OTP-lockout counters and
    refresh-token reuse revocation.

    Every write commits immediately, even when the request then fails, so a
    rejected verify still counts toward the lockout (MNE-11 / MNE-23).
    """
    async with SecuritySessionLocal() as session:
        yield session
