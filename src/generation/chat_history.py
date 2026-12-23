import logging
from typing import List, Optional, Sequence

import psycopg
from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from src.config import DATABASE_URL

logger = logging.getLogger(__name__)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('human', 'ai')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_chat_messages_session_id
    ON chat_messages (session_id, id);
"""


def _normalize_psycopg_url(connection: str) -> str:
    return connection.replace("postgresql+psycopg://", "postgresql://")


class PostgresChatMessageHistory(BaseChatMessageHistory):
    """Menyimpan riwayat percakapan LangChain secara persisten di PostgreSQL."""

    def __init__(
        self,
        session_id: str,
        connection: Optional[str] = None,
        ensure_table: bool = True,
    ):
        conn_str = connection or DATABASE_URL
        if not conn_str:
            raise ValueError("DATABASE_URL belum disetel di file .env!")
        self.session_id = session_id
        self._conn_str = _normalize_psycopg_url(conn_str)
        if ensure_table:
            self._ensure_table()

    def _ensure_table(self) -> None:
        with psycopg.connect(self._conn_str) as conn:
            with conn.cursor() as cur:
                cur.execute(_CREATE_TABLE_SQL)
            conn.commit()

    @property
    def messages(self) -> List[BaseMessage]:
        with psycopg.connect(self._conn_str) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT role, content
                    FROM chat_messages
                    WHERE session_id = %s
                    ORDER BY id ASC
                    """,
                    (self.session_id,),
                )
                rows = cur.fetchall()

        history: List[BaseMessage] = []
        for role, content in rows:
            if role == "human":
                history.append(HumanMessage(content=content))
            else:
                history.append(AIMessage(content=content))
        return history

    def add_messages(self, messages: Sequence[BaseMessage]) -> None:
        if not messages:
            return
        rows = [
            (
                self.session_id,
                "human" if isinstance(msg, HumanMessage) else "ai",
                str(msg.content),
            )
            for msg in messages
        ]
        with psycopg.connect(self._conn_str) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO chat_messages (session_id, role, content)
                    VALUES (%s, %s, %s)
                    """,
                    rows,
                )
            conn.commit()

    def clear(self) -> None:
        with psycopg.connect(self._conn_str) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM chat_messages WHERE session_id = %s",
                    (self.session_id,),
                )
            conn.commit()


class FallbackChatMessageHistory(BaseChatMessageHistory):
    """Riwayat di memori sebagai fallback saat PostgreSQL tidak tersedia (mis. unit test offline)."""

    def __init__(self):
        self._messages: List[BaseMessage] = []

    @property
    def messages(self) -> List[BaseMessage]:
        return list(self._messages)

    def add_messages(self, messages: Sequence[BaseMessage]) -> None:
        self._messages.extend(messages)

    def clear(self) -> None:
        self._messages.clear()
