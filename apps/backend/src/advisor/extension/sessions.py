"""Advisor chat session and message read queries (moved out of L4 router)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.orm.chat import ChatMessage, ChatSession, ChatSessionStatus
from src.platform import get_owned_or_raise


async def get_active_chat_session_with_messages(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID,
    load_messages: bool = True,
) -> tuple[ChatSession, list[ChatMessage]] | None:
    """Return active chat session and chronologically ordered messages for ``user_id``."""
    session = (
        await db.execute(
            select(ChatSession).where(
                ChatSession.id == session_id,
                ChatSession.user_id == user_id,
                ChatSession.status == ChatSessionStatus.ACTIVE,
            )
        )
    ).scalar_one_or_none()
    if session is None:
        return None
    if not load_messages:
        return session, []
    messages = list(
        (
            await db.execute(
                select(ChatMessage).where(ChatMessage.session_id == session.id).order_by(ChatMessage.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return session, messages


async def list_chat_sessions_with_previews(
    db: AsyncSession,
    *,
    user_id: UUID,
    offset: int,
    limit: int,
) -> list[tuple[ChatSession, int, ChatMessage | None]]:
    """Return ``(session, message_count, last_message)`` rows ordered by recent activity."""
    count_sq = (
        select(func.count(ChatMessage.id))
        .where(ChatMessage.session_id == ChatSession.id)
        .correlate(ChatSession)
        .scalar_subquery()
    )
    last_msg_sq = (
        select(ChatMessage.id)
        .where(ChatMessage.session_id == ChatSession.id)
        .order_by(ChatMessage.created_at.desc())
        .limit(1)
        .correlate(ChatSession)
        .scalar_subquery()
    )
    session_data = (
        await db.execute(
            select(ChatSession, count_sq, last_msg_sq)
            .where(ChatSession.user_id == user_id, ChatSession.status == ChatSessionStatus.ACTIVE)
            .order_by(ChatSession.last_active_at.desc(), ChatSession.created_at.desc(), ChatSession.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    if not session_data:
        return []

    last_ids = [row[2] for row in session_data if row[2] is not None]
    last_map = (
        {
            msg.id: msg
            for msg in (await db.execute(select(ChatMessage).where(ChatMessage.id.in_(last_ids)))).scalars().all()
        }
        if last_ids
        else {}
    )
    return [
        (chat_session, int(msg_count or 0), last_map.get(last_id)) for chat_session, msg_count, last_id in session_data
    ]


async def soft_delete_chat_session(db: AsyncSession, session_id: UUID, user_id: UUID) -> None:
    """Soft-delete an owned chat session and flush within the caller's transaction."""
    session = await get_owned_or_raise(db, ChatSession, session_id, user_id, name="Chat session")
    session.status = ChatSessionStatus.DELETED
    await db.flush()


__all__ = [
    "get_active_chat_session_with_messages",
    "list_chat_sessions_with_previews",
    "soft_delete_chat_session",
]
