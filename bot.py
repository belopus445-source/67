#!/usr/bin/env python3
"""
Telegram guarantee bot for gift deals (single-file version).

Features:
- Deal creation in group chats
- Seller/buyer role selection
- Telegram Business connection check (gift management rights)
- Unique gift selection from seller's business account
- Admin-controlled confirmation and gift transfer

Run:
    python bot.py
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BusinessConnection
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.types import User as TgUser
from aiogram.utils.keyboard import InlineKeyboardBuilder

logger = logging.getLogger("guarantor-bot")


# =========================
# НАСТРОЙКИ БОТА (заполните здесь)
# =========================

# Токен бота от @BotFather
BOT_TOKEN = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"

# Юзернейм(ы) админа, который может контролировать всё (без @).
# Можно указать одного или несколько:
# ADMIN_USERNAMES = ["my_admin"]
# ADMIN_USERNAMES = ["admin1", "admin2"]
ADMIN_USERNAMES = ["your_admin_username"]

# Числовые Telegram ID админов (необязательно, можно оставить пустым списком).
# Пример: ADMIN_IDS = [123456789]
ADMIN_IDS: list[int] = []

# Путь к файлу базы данных SQLite
DB_PATH = "bot.db"


# =========================
# Config (внутренняя логика)
# =========================


def _normalize_usernames(raw: str | list[str] | tuple[str, ...] | set[str]) -> set[str]:
    """Normalize usernames to lowercase without @."""
    if isinstance(raw, str):
        parts = raw.replace(";", ",").replace(" ", ",").split(",")
    else:
        parts = list(raw)
    result: set[str] = set()
    for part in parts:
        name = str(part).strip().lstrip("@").lower()
        if name:
            result.add(name)
    return result


def _normalize_ids(raw: int | str | list[int] | tuple[int, ...] | set[int]) -> set[int]:
    if isinstance(raw, int):
        return {raw}
    if isinstance(raw, str):
        parts = raw.replace(";", ",").replace(" ", ",").split(",")
        values: list[Any] = [p.strip() for p in parts if p.strip()]
    else:
        values = list(raw)
    result: set[int] = set()
    for value in values:
        try:
            result.add(int(value))
        except (TypeError, ValueError):
            continue
    return result


@dataclass(slots=True)
class Config:
    bot_token: str
    admin_usernames: set[str] = field(default_factory=set)
    admin_ids: set[int] = field(default_factory=set)
    db_path: Path = field(default_factory=lambda: Path("bot.db"))

    @classmethod
    def load(cls) -> "Config":
        token = str(BOT_TOKEN).strip()
        if not token or token == "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11":
            raise RuntimeError(
                "Укажите BOT_TOKEN в bot.py (в блоке НАСТРОЙКИ БОТА)."
            )

        admin_usernames = _normalize_usernames(ADMIN_USERNAMES)
        admin_ids = _normalize_ids(ADMIN_IDS)
        db_path = Path(str(DB_PATH).strip() or "bot.db")

        return cls(
            bot_token=token,
            admin_usernames=admin_usernames,
            admin_ids=admin_ids,
            db_path=db_path,
        )

    def is_admin(self, *, user_id: int | None = None, username: str | None = None) -> bool:
        if user_id is not None and user_id in self.admin_ids:
            return True
        if username:
            normalized = username.strip().lstrip("@").lower()
            if normalized and normalized in self.admin_usernames:
                return True
        return False


# =========================
# Database
# =========================

DEAL_STATUS_PENDING_ROLES = "pending_roles"
DEAL_STATUS_AWAITING_CONNECTION = "awaiting_connection"
DEAL_STATUS_AWAITING_GIFT = "awaiting_gift"
DEAL_STATUS_AWAITING_TERMS = "awaiting_terms"
DEAL_STATUS_AWAITING_CONFIRMATION = "awaiting_confirmation"
DEAL_STATUS_READY_TO_TRANSFER = "ready_to_transfer"
DEAL_STATUS_COMPLETED = "completed"
DEAL_STATUS_CANCELLED = "cancelled"
DEAL_STATUS_FAILED = "failed"

ACTIVE_DEAL_STATUSES = (
    DEAL_STATUS_PENDING_ROLES,
    DEAL_STATUS_AWAITING_CONNECTION,
    DEAL_STATUS_AWAITING_GIFT,
    DEAL_STATUS_AWAITING_TERMS,
    DEAL_STATUS_AWAITING_CONFIRMATION,
    DEAL_STATUS_READY_TO_TRANSFER,
    DEAL_STATUS_FAILED,
)


@dataclass(slots=True)
class User:
    user_id: int
    username: str | None
    full_name: str
    updated_at: int


@dataclass(slots=True)
class BusinessConnection:
    user_id: int
    connection_id: str
    can_view_gifts_and_stars: bool
    can_transfer_and_upgrade_gifts: bool
    can_transfer_stars: bool
    is_enabled: bool
    raw_json: str
    updated_at: int


@dataclass(slots=True)
class Deal:
    id: int
    chat_id: int
    chat_title: str | None
    creator_id: int
    seller_id: int | None
    seller_username: str | None
    buyer_id: int | None
    buyer_username: str | None
    status: str
    gift_owner_user_id: int | None
    gift_owned_gift_id: str | None
    gift_title: str | None
    gift_slug: str | None
    gift_unique_id: str | None
    terms: str | None
    price_text: str | None
    seller_confirmed: int
    buyer_confirmed: int
    admin_confirmed: int
    created_at: int
    updated_at: int
    completed_at: int | None
    cancelled_at: int | None
    cancel_reason: str | None
    last_error: str | None


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._migrate()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _migrate(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS business_connections (
                user_id INTEGER NOT NULL,
                connection_id TEXT NOT NULL,
                can_view_gifts_and_stars INTEGER NOT NULL DEFAULT 0,
                can_transfer_and_upgrade_gifts INTEGER NOT NULL DEFAULT 0,
                can_transfer_stars INTEGER NOT NULL DEFAULT 0,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                raw_json TEXT NOT NULL DEFAULT '{}',
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, connection_id)
            );

            CREATE INDEX IF NOT EXISTS idx_bc_user_enabled
                ON business_connections(user_id, is_enabled, updated_at DESC);

            CREATE TABLE IF NOT EXISTS deals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                chat_title TEXT,
                creator_id INTEGER NOT NULL,
                seller_id INTEGER,
                seller_username TEXT,
                buyer_id INTEGER,
                buyer_username TEXT,
                status TEXT NOT NULL,
                gift_owner_user_id INTEGER,
                gift_owned_gift_id TEXT,
                gift_title TEXT,
                gift_slug TEXT,
                gift_unique_id TEXT,
                terms TEXT,
                price_text TEXT,
                seller_confirmed INTEGER NOT NULL DEFAULT 0,
                buyer_confirmed INTEGER NOT NULL DEFAULT 0,
                admin_confirmed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                completed_at INTEGER,
                cancelled_at INTEGER,
                cancel_reason TEXT,
                last_error TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_deals_chat_status
                ON deals(chat_id, status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_deals_seller
                ON deals(seller_id, status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_deals_buyer
                ON deals(buyer_id, status, updated_at DESC);

            CREATE TABLE IF NOT EXISTS deal_messages (
                deal_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'card',
                PRIMARY KEY (deal_id, chat_id, message_id),
                FOREIGN KEY (deal_id) REFERENCES deals(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS gift_cache (
                user_id INTEGER NOT NULL,
                deal_id INTEGER NOT NULL,
                idx INTEGER NOT NULL,
                owned_gift_id TEXT NOT NULL,
                gift_title TEXT NOT NULL DEFAULT '',
                gift_slug TEXT,
                gift_unique_id TEXT,
                transfer_star_count INTEGER,
                can_transfer INTEGER NOT NULL DEFAULT 1,
                raw_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, deal_id, idx)
            );
            """
        )
        await self.conn.commit()

    # -------------------- users --------------------

    async def upsert_user(self, *, user_id: int, username: str | None, full_name: str) -> None:
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                updated_at=excluded.updated_at
            """,
            (user_id, username.lower() if username else None, full_name, now),
        )
        await self.conn.commit()

    async def get_user(self, user_id: int) -> User | None:
        cur = await self.conn.execute(
            "SELECT user_id, username, full_name, updated_at FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return User(**dict(row))

    async def get_user_by_username(self, username: str) -> User | None:
        normalized = username.strip().lstrip("@").lower()
        if not normalized:
            return None
        cur = await self.conn.execute(
            "SELECT user_id, username, full_name, updated_at FROM users WHERE username = ?",
            (normalized,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return User(**dict(row))

    # -------------------- business connections --------------------

    async def upsert_business_connection(
        self,
        *,
        user_id: int,
        connection_id: str,
        can_view_gifts_and_stars: bool,
        can_transfer_and_upgrade_gifts: bool,
        can_transfer_stars: bool,
        is_enabled: bool,
        raw: dict[str, Any],
    ) -> None:
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO business_connections (
                user_id, connection_id, can_view_gifts_and_stars,
                can_transfer_and_upgrade_gifts, can_transfer_stars,
                is_enabled, raw_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, connection_id) DO UPDATE SET
                can_view_gifts_and_stars=excluded.can_view_gifts_and_stars,
                can_transfer_and_upgrade_gifts=excluded.can_transfer_and_upgrade_gifts,
                can_transfer_stars=excluded.can_transfer_stars,
                is_enabled=excluded.is_enabled,
                raw_json=excluded.raw_json,
                updated_at=excluded.updated_at
            """,
            (
                user_id,
                connection_id,
                int(can_view_gifts_and_stars),
                int(can_transfer_and_upgrade_gifts),
                int(can_transfer_stars),
                int(is_enabled),
                json.dumps(raw, ensure_ascii=False, default=str),
                now,
            ),
        )
        await self.conn.commit()

    async def disable_business_connection(self, *, user_id: int, connection_id: str) -> None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE business_connections
            SET is_enabled = 0, updated_at = ?
            WHERE user_id = ? AND connection_id = ?
            """,
            (now, user_id, connection_id),
        )
        await self.conn.commit()

    async def get_active_business_connection(self, user_id: int) -> BusinessConnection | None:
        cur = await self.conn.execute(
            """
            SELECT user_id, connection_id, can_view_gifts_and_stars,
                   can_transfer_and_upgrade_gifts, can_transfer_stars,
                   is_enabled, raw_json, updated_at
            FROM business_connections
            WHERE user_id = ? AND is_enabled = 1
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (user_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        data = dict(row)
        for key in (
            "can_view_gifts_and_stars",
            "can_transfer_and_upgrade_gifts",
            "can_transfer_stars",
            "is_enabled",
        ):
            data[key] = bool(data[key])
        return BusinessConnection(**data)

    # -------------------- deals --------------------

    def _row_to_deal(self, row: aiosqlite.Row) -> Deal:
        return Deal(**dict(row))

    async def create_deal(
        self,
        *,
        chat_id: int,
        chat_title: str | None,
        creator_id: int,
    ) -> Deal:
        now = int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO deals (
                chat_id, chat_title, creator_id, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (chat_id, chat_title, creator_id, DEAL_STATUS_PENDING_ROLES, now, now),
        )
        await self.conn.commit()
        deal_id = int(cur.lastrowid)
        deal = await self.get_deal(deal_id)
        assert deal is not None
        return deal

    async def get_deal(self, deal_id: int) -> Deal | None:
        cur = await self.conn.execute("SELECT * FROM deals WHERE id = ?", (deal_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_deal(row)

    async def get_active_deal_for_chat(self, chat_id: int) -> Deal | None:
        placeholders = ",".join("?" for _ in ACTIVE_DEAL_STATUSES)
        cur = await self.conn.execute(
            f"""
            SELECT * FROM deals
            WHERE chat_id = ? AND status IN ({placeholders})
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (chat_id, *ACTIVE_DEAL_STATUSES),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_deal(row)

    async def list_deals_for_user(self, user_id: int, limit: int = 20) -> list[Deal]:
        cur = await self.conn.execute(
            """
            SELECT * FROM deals
            WHERE seller_id = ? OR buyer_id = ? OR creator_id = ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (user_id, user_id, user_id, limit),
        )
        rows = await cur.fetchall()
        return [self._row_to_deal(r) for r in rows]

    async def list_active_deals(self, limit: int = 50) -> list[Deal]:
        placeholders = ",".join("?" for _ in ACTIVE_DEAL_STATUSES)
        cur = await self.conn.execute(
            f"""
            SELECT * FROM deals
            WHERE status IN ({placeholders})
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (*ACTIVE_DEAL_STATUSES, limit),
        )
        rows = await cur.fetchall()
        return [self._row_to_deal(r) for r in rows]

    async def list_recent_deals(self, limit: int = 30) -> list[Deal]:
        cur = await self.conn.execute(
            "SELECT * FROM deals ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [self._row_to_deal(r) for r in rows]

    async def set_deal_roles(
        self,
        deal_id: int,
        *,
        seller_id: int | None = None,
        seller_username: str | None = None,
        buyer_id: int | None = None,
        buyer_username: str | None = None,
    ) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET seller_id = COALESCE(?, seller_id),
                seller_username = COALESCE(?, seller_username),
                buyer_id = COALESCE(?, buyer_id),
                buyer_username = COALESCE(?, buyer_username),
                updated_at = ?
            WHERE id = ?
            """,
            (
                seller_id,
                seller_username.lower().lstrip("@") if seller_username else None,
                buyer_id,
                buyer_username.lower().lstrip("@") if buyer_username else None,
                now,
                deal_id,
            ),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def clear_role(self, deal_id: int, role: str) -> Deal | None:
        now = int(time.time())
        if role == "seller":
            await self.conn.execute(
                "UPDATE deals SET seller_id=NULL, seller_username=NULL, updated_at=? WHERE id=?",
                (now, deal_id),
            )
        elif role == "buyer":
            await self.conn.execute(
                "UPDATE deals SET buyer_id=NULL, buyer_username=NULL, updated_at=? WHERE id=?",
                (now, deal_id),
            )
        else:
            raise ValueError(f"Unknown role: {role}")
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def set_deal_status(self, deal_id: int, status: str, *, last_error: str | None = None) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            "UPDATE deals SET status = ?, updated_at = ?, last_error = COALESCE(?, last_error) WHERE id = ?",
            (status, now, last_error, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def set_deal_gift(
        self,
        deal_id: int,
        *,
        owner_user_id: int,
        owned_gift_id: str,
        gift_title: str | None,
        gift_slug: str | None,
        gift_unique_id: str | None,
    ) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET gift_owner_user_id = ?,
                gift_owned_gift_id = ?,
                gift_title = ?,
                gift_slug = ?,
                gift_unique_id = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (owner_user_id, owned_gift_id, gift_title, gift_slug, gift_unique_id, now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def clear_deal_gift(self, deal_id: int) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET gift_owner_user_id=NULL, gift_owned_gift_id=NULL, gift_title=NULL,
                gift_slug=NULL, gift_unique_id=NULL, updated_at=?
            WHERE id=?
            """,
            (now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def set_terms(self, deal_id: int, *, terms: str | None = None, price_text: str | None = None) -> Deal | None:
        now = int(time.time())
        # Use explicit flags to allow clearing
        if terms is None and price_text is None:
            return await self.get_deal(deal_id)
        if terms is not None and price_text is not None:
            await self.conn.execute(
                "UPDATE deals SET terms=?, price_text=?, updated_at=? WHERE id=?",
                (terms, price_text, now, deal_id),
            )
        elif terms is not None:
            await self.conn.execute(
                "UPDATE deals SET terms=?, updated_at=? WHERE id=?",
                (terms, now, deal_id),
            )
        else:
            await self.conn.execute(
                "UPDATE deals SET price_text=?, updated_at=? WHERE id=?",
                (price_text, now, deal_id),
            )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def set_confirmation(self, deal_id: int, *, role: str, value: bool) -> Deal | None:
        now = int(time.time())
        column = {
            "seller": "seller_confirmed",
            "buyer": "buyer_confirmed",
            "admin": "admin_confirmed",
        }.get(role)
        if column is None:
            raise ValueError(f"Unknown role: {role}")
        await self.conn.execute(
            f"UPDATE deals SET {column} = ?, updated_at = ? WHERE id = ?",
            (int(value), now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def reset_confirmations(self, deal_id: int) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET seller_confirmed=0, buyer_confirmed=0, admin_confirmed=0, updated_at=?
            WHERE id=?
            """,
            (now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def mark_completed(self, deal_id: int) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET status=?, completed_at=?, updated_at=?, last_error=NULL
            WHERE id=?
            """,
            (DEAL_STATUS_COMPLETED, now, now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def mark_cancelled(self, deal_id: int, *, reason: str | None = None) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET status=?, cancelled_at=?, cancel_reason=?, updated_at=?
            WHERE id=?
            """,
            (DEAL_STATUS_CANCELLED, now, reason, now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def mark_failed(self, deal_id: int, *, error: str) -> Deal | None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE deals
            SET status=?, last_error=?, updated_at=?
            WHERE id=?
            """,
            (DEAL_STATUS_FAILED, error[:4000], now, deal_id),
        )
        await self.conn.commit()
        return await self.get_deal(deal_id)

    async def touch_deal(self, deal_id: int) -> None:
        now = int(time.time())
        await self.conn.execute("UPDATE deals SET updated_at=? WHERE id=?", (now, deal_id))
        await self.conn.commit()

    # -------------------- deal messages --------------------

    async def bind_deal_message(self, *, deal_id: int, chat_id: int, message_id: int, kind: str = "card") -> None:
        await self.conn.execute(
            """
            INSERT OR REPLACE INTO deal_messages (deal_id, chat_id, message_id, kind)
            VALUES (?, ?, ?, ?)
            """,
            (deal_id, chat_id, message_id, kind),
        )
        await self.conn.commit()

    async def get_deal_messages(self, deal_id: int) -> list[tuple[int, int, str]]:
        cur = await self.conn.execute(
            "SELECT chat_id, message_id, kind FROM deal_messages WHERE deal_id = ?",
            (deal_id,),
        )
        rows = await cur.fetchall()
        return [(int(r["chat_id"]), int(r["message_id"]), str(r["kind"])) for r in rows]

    # -------------------- gift cache --------------------

    async def clear_gift_cache(self, *, user_id: int, deal_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM gift_cache WHERE user_id = ? AND deal_id = ?",
            (user_id, deal_id),
        )
        await self.conn.commit()

    async def save_gift_cache_item(
        self,
        *,
        user_id: int,
        deal_id: int,
        idx: int,
        owned_gift_id: str,
        gift_title: str,
        gift_slug: str | None,
        gift_unique_id: str | None,
        transfer_star_count: int | None,
        can_transfer: bool,
        raw: dict[str, Any],
    ) -> None:
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT OR REPLACE INTO gift_cache (
                user_id, deal_id, idx, owned_gift_id, gift_title, gift_slug,
                gift_unique_id, transfer_star_count, can_transfer, raw_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                deal_id,
                idx,
                owned_gift_id,
                gift_title,
                gift_slug,
                gift_unique_id,
                transfer_star_count,
                int(can_transfer),
                json.dumps(raw, ensure_ascii=False, default=str),
                now,
            ),
        )
        await self.conn.commit()

    async def get_gift_cache_item(self, *, user_id: int, deal_id: int, idx: int) -> dict[str, Any] | None:
        cur = await self.conn.execute(
            """
            SELECT owned_gift_id, gift_title, gift_slug, gift_unique_id, transfer_star_count, can_transfer, raw_json
            FROM gift_cache
            WHERE user_id = ? AND deal_id = ? AND idx = ?
            """,
            (user_id, deal_id, idx),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return dict(row)

    async def count_gift_cache(self, *, user_id: int, deal_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM gift_cache WHERE user_id = ? AND deal_id = ?",
            (user_id, deal_id),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0


# =========================
# Texts
# =========================

STATUS_LABELS: dict[str, str] = {
    DEAL_STATUS_PENDING_ROLES: "⏳ Ожидаем выбор ролей",
    DEAL_STATUS_AWAITING_CONNECTION: "🔌 Ожидаем подключение бизнес-бота продавцом",
    DEAL_STATUS_AWAITING_GIFT: "🎁 Ожидаем выбор подарка",
    DEAL_STATUS_AWAITING_TERMS: "📝 Ожидаем условия сделки",
    DEAL_STATUS_AWAITING_CONFIRMATION: "✅ Ожидаем подтверждение",
    DEAL_STATUS_READY_TO_TRANSFER: "🚀 Готово к передаче подарка",
    DEAL_STATUS_COMPLETED: "🎉 Сделка завершена",
    DEAL_STATUS_CANCELLED: "❌ Сделка отменена",
    DEAL_STATUS_FAILED: "⚠️ Ошибка при передаче",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


START_TEXT = (
    "👋 <b>Гарант-бот для сделок с Telegram-подарками</b>\n\n"
    "Я помогаю безопасно провести обмен/передачу подарка между продавцом и покупателем.\n\n"
    "<b>Как это работает:</b>\n"
    "1) Добавьте меня в чат, где проходит сделка.\n"
    "2) Создайте сделку командой /deal.\n"
    "3) Продавец и покупатель выбирают свои роли.\n"
    "4) Продавец подключает меня как бизнес-бота и выдаёт право управления подарками.\n"
    "5) Продавец выбирает подарок для передачи.\n"
    "6) Стороны подтверждают условия, админ-гарант подтверждает сделку.\n"
    "7) Бот передаёт подарок покупателю.\n\n"
    "<b>Команды:</b>\n"
    "/deal — создать сделку (в группе)\n"
    "/status — статус текущей сделки в чате\n"
    "/mydeals — мои сделки\n"
    "/cancel — отменить текущую сделку (участники/админ)\n"
    "/help — справка\n"
    "/admin — панель администратора\n\n"
    "⚠️ Бот может передавать только уникальные подарки (collectible), доступные для передачи "
    "через Telegram Business."
)

HELP_TEXT = (
    "📖 <b>Справка</b>\n\n"
    "<b>Для покупателя/продавца:</b>\n"
    "• Добавьте бота в групповой чат сделки.\n"
    "• Создайте сделку: /deal\n"
    "• Нажмите кнопку своей роли.\n"
    "• Продавцу нужно подключить бота в Telegram Business и разрешить управление подарками.\n"
    "• После выбора подарка и подтверждения условий бот передаст подарок.\n\n"
    "<b>Подключение бизнес-бота (для продавца):</b>\n"
    "1. Откройте <i>Настройки → Telegram для бизнеса → Чат-боты</i>.\n"
    "2. Добавьте этого бота.\n"
    "3. Выдайте права: <b>Просмотр подарков и звёзд</b> и <b>Передача/улучшение подарков</b> "
    "(и <b>Передача звёзд</b>, если передача подарка платная).\n"
    "4. Вернитесь в чат сделки — бот увидит подключение автоматически.\n\n"
    "<b>Важно:</b>\n"
    "• Получатель подарка должен быть активен в Telegram за последние 24 часа.\n"
    "• Некоторые подарки нельзя передать (заблокированы по времени, из блокчейна и т.п.).\n"
    "• Если передача подарка платная, на бизнес-аккаунте продавца должно хватать звёзд.\n"
    "• Бот не принимает оплату фиатом/криптой — оплату и её проверку контролирует гарант/админ.\n\n"
    "<b>Команды админа:</b>\n"
    "/admin — панель\n"
    "/deals — список активных сделок\n"
    "/dealinfo &lt;id&gt; — детали сделки\n"
    "/force_cancel &lt;id&gt; [причина] — отменить сделку\n"
    "/force_confirm &lt;id&gt; — подтвердить сделку от имени админа\n"
    "/force_transfer &lt;id&gt; — выполнить передачу подарка\n"
    "/set_seller &lt;id&gt; &lt;@username|id&gt; — назначить продавца\n"
    "/set_buyer &lt;id&gt; &lt;@username|id&gt; — назначить покупателя\n"
    "/set_terms &lt;id&gt; | &lt;текст условий&gt; — задать условия\n"
    "/broadcast &lt;id&gt; | &lt;текст&gt; — отправить сообщение в чат сделки"
)

BUSINESS_CONNECT_INSTRUCTIONS = (
    "🔌 <b>Продавцу нужно подключить бота в Telegram Business</b>\n\n"
    "Чтобы я мог увидеть и передать подарок, продавец должен:\n"
    "1. Открыть <i>Настройки → Telegram для бизнеса → Чат-боты</i>\n"
    "2. Добавить этого бота\n"
    "3. Включить права:\n"
    "   • <b>Просмотр подарков и звёзд</b>\n"
    "   • <b>Передача подарков</b> / <b>Передача и улучшение подарков</b>\n"
    "   • <b>Передача звёзд</b> (если потребуется платная передача)\n\n"
    "После подключения я автоматически увижу бизнес-связь и предложу выбрать подарок.\n\n"
    "ℹ️ Функция доступна в Telegram Premium / Telegram Business."
)

DEAL_NOT_FOUND = "Сделка не найдена."
NO_ACTIVE_DEAL = "В этом чате нет активной сделки. Создайте её командой /deal."
NOT_A_PARTICIPANT = "Эта кнопка доступна только участникам сделки или администратору."
NOT_ADMIN = "Эта команда доступна только администратору."
ONLY_IN_GROUP = "Эту команду нужно использовать в групповом чате, куда добавлен бот."
ALREADY_HAS_ROLE = "Эта роль уже занята."
ROLE_TAKEN_BY_YOU = "Вы уже выбрали эту роль."
CANNOT_BE_BOTH = "Один пользователь не может быть и продавцом, и покупателем."
DEAL_CANCELLED_TEXT = "❌ Сделка отменена."
DEAL_COMPLETED_TEXT = "🎉 Сделка завершена! Подарок передан."


# =========================
# Gift service helpers
# =========================

@dataclass(slots=True)
class GiftView:
    owned_gift_id: str
    title: str
    slug: str | None
    unique_id: str | None
    transfer_star_count: int | None
    can_transfer_now: bool
    locked_until: int | None
    raw: dict[str, Any]


def _gift_title_from_unique(gift: Any) -> str:
    # UniqueGift has base_name/name/number/model etc depending on API version.
    # Try to build a readable title.
    parts: list[str] = []
    base_name = getattr(gift, "base_name", None) or getattr(gift, "name", None)
    if base_name:
        parts.append(str(base_name))
    number = getattr(gift, "number", None)
    if number is not None:
        parts.append(f"#{number}")
    if not parts:
        # fallback
        gift_id = getattr(gift, "id", None) or getattr(gift, "gift_id", None)
        if gift_id:
            parts.append(f"Gift {gift_id}")
        else:
            parts.append("Unique gift")
    return " ".join(parts)


def _extract_unique_gift_view(owned: Any) -> GiftView | None:
    # OwnedGiftUnique has .gift (UniqueGift), .owned_gift_id, .transfer_star_count, .next_transfer_date, .can_be_transferred
    owned_gift_id = getattr(owned, "owned_gift_id", None)
    if not owned_gift_id:
        return None

    gift = getattr(owned, "gift", None)
    if gift is None:
        return None

    title = _gift_title_from_unique(gift)
    slug = getattr(gift, "slug", None) or getattr(gift, "name", None)
    # UniqueGift in Bot API has 'id' (string) in newer versions; also sometimes 'gift_id'
    unique_id = getattr(gift, "id", None) or getattr(gift, "gift_id", None)

    transfer_star_count = getattr(owned, "transfer_star_count", None)
    next_transfer_date = getattr(owned, "next_transfer_date", None)
    can_be_transferred = getattr(owned, "can_be_transferred", None)

    now = int(time.time())
    locked_until: int | None = None
    can_transfer_now = True

    if can_be_transferred is False:
        can_transfer_now = False

    if next_transfer_date:
        try:
            ts = int(next_transfer_date.timestamp()) if hasattr(next_transfer_date, "timestamp") else int(next_transfer_date)
        except Exception:
            ts = None
        if ts is not None and ts > now:
            can_transfer_now = False
            locked_until = ts

    # Gifts from blockchain cannot be transferred in Telegram
    if getattr(gift, "is_from_blockchain", False):
        can_transfer_now = False

    raw: dict[str, Any] = {}
    try:
        if hasattr(owned, "model_dump"):
            raw = owned.model_dump(mode="json", exclude_none=True)  # type: ignore[attr-defined]
    except Exception:
        raw = {"owned_gift_id": str(owned_gift_id)}

    return GiftView(
        owned_gift_id=str(owned_gift_id),
        title=title,
        slug=str(slug) if slug else None,
        unique_id=str(unique_id) if unique_id else None,
        transfer_star_count=int(transfer_star_count) if transfer_star_count is not None else None,
        can_transfer_now=can_transfer_now,
        locked_until=locked_until,
        raw=raw,
    )


async def fetch_transferable_unique_gifts(bot: Bot, *, business_connection_id: str) -> list[GiftView]:
    """
    Fetch unique gifts from a managed business account.
    Returns all unique gifts (including temporarily locked), caller can filter/sort.
    """
    result: list[GiftView] = []
    offset: str | None = None

    while True:
        kwargs: dict[str, Any] = {
            "business_connection_id": business_connection_id,
            "limit": 100,
            "exclude_unsaved": False,
            "exclude_saved": False,
            "exclude_unlimited": True,
            "exclude_limited_upgradable": True,
            "exclude_limited_non_upgradable": True,
            "exclude_unique": False,
        }
        if offset:
            kwargs["offset"] = offset

        try:
            owned = await bot.get_business_account_gifts(**kwargs)
        except TypeError:
            # Older aiogram / API schema mismatch: retry with minimal args
            minimal_kwargs: dict[str, Any] = {
                "business_connection_id": business_connection_id,
                "limit": 100,
            }
            if offset:
                minimal_kwargs["offset"] = offset
            owned = await bot.get_business_account_gifts(**minimal_kwargs)

        gifts = getattr(owned, "gifts", None) or []
        for item in gifts:
            # We only want unique gifts
            gift = getattr(item, "gift", None)
            # OwnedGiftUnique has type 'unique' in some versions, or just has .gift of type UniqueGift.
            # Heuristic: UniqueGift has "base_name"/"number"/"slug" etc; regular has "star_count" and no number.
            if gift is None:
                continue
            is_unique = getattr(item, "type", None) == "unique" or hasattr(gift, "base_name") or hasattr(gift, "number")
            if not is_unique:
                continue
            view = _extract_unique_gift_view(item)
            if view is not None:
                result.append(view)

        next_offset = getattr(owned, "next_offset", None)
        if not next_offset:
            break
        offset = str(next_offset)
        if len(result) > 500:
            break

    # Sort: transferable first, then by title
    result.sort(key=lambda g: (0 if g.can_transfer_now else 1, g.title.lower()))
    return result


async def transfer_unique_gift(
    bot: Bot,
    *,
    business_connection_id: str,
    owned_gift_id: str,
    new_owner_chat_id: int,
    star_count: int | None = None,
) -> None:
    kwargs: dict[str, Any] = {
        "business_connection_id": business_connection_id,
        "owned_gift_id": owned_gift_id,
        "new_owner_chat_id": new_owner_chat_id,
    }
    if star_count is not None:
        kwargs["star_count"] = star_count
    await bot.transfer_gift(**kwargs)


def format_transfer_star_count(count: int | None) -> str:
    if count is None:
        return "неизвестно"
    if count == 0:
        return "бесплатно"
    return f"{count} ⭐"


# =========================
# Deal service helpers
# =========================

def mention_html(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def format_user(*, user_id: int | None, username: str | None, full_name: str | None = None) -> str:
    if user_id is not None:
        display = full_name or (f"@{username}" if username else f"ID {user_id}")
        return mention_html(user_id, display)
    if username:
        return "@" + html.escape(username.lstrip("@"))
    return "<i>не назначен</i>"


def deal_participant_ids(deal: Deal) -> set[int]:
    ids: set[int] = set()
    if deal.seller_id:
        ids.add(deal.seller_id)
    if deal.buyer_id:
        ids.add(deal.buyer_id)
    if deal.creator_id:
        ids.add(deal.creator_id)
    return ids


def is_deal_participant(deal: Deal, user_id: int) -> bool:
    return user_id in deal_participant_ids(deal)


def can_manage_deal(deal: Deal, *, user_id: int, config: Config, username: str | None = None) -> bool:
    return config.is_admin(user_id=user_id, username=username) or is_deal_participant(deal, user_id)


def render_deal_card(deal: Deal, *, viewer_is_admin: bool = False) -> str:
    lines: list[str] = []
    lines.append(f"🤝 <b>Сделка #{deal.id}</b>")
    lines.append(f"Статус: <b>{html.escape(status_label(deal.status))}</b>")
    lines.append("")

    seller_name = format_user(user_id=deal.seller_id, username=deal.seller_username)
    buyer_name = format_user(user_id=deal.buyer_id, username=deal.buyer_username)
    lines.append(f"🎁 Продавец: {seller_name}")
    lines.append(f"💰 Покупатель: {buyer_name}")

    if deal.chat_title:
        lines.append(f"💬 Чат: {html.escape(deal.chat_title)}")

    lines.append("")

    if deal.gift_title or deal.gift_owned_gift_id:
        gift_label = deal.gift_title or "Подарок"
        if deal.gift_slug:
            # UniqueGift.name is often like "HexPot-1" which maps to t.me/nft/<name>
            slug = deal.gift_slug.strip()
            # Avoid making wrong links; only link if it looks like a plausible nft slug
            safe_slug = "".join(ch for ch in slug if ch.isalnum() or ch in "-_")
            if safe_slug:
                lines.append(f"🎁 Подарок: <a href=\"https://t.me/nft/{html.escape(safe_slug)}\">{html.escape(gift_label)}</a>")
            else:
                lines.append(f"🎁 Подарок: {html.escape(gift_label)}")
        else:
            lines.append(f"🎁 Подарок: {html.escape(gift_label)}")
        if deal.gift_owned_gift_id:
            lines.append(f"<code>owned_gift_id:</code> <code>{html.escape(deal.gift_owned_gift_id)}</code>")
    else:
        lines.append("🎁 Подарок: <i>не выбран</i>")

    if deal.price_text:
        lines.append(f"💵 Цена/условия оплаты: {html.escape(deal.price_text)}")
    if deal.terms:
        lines.append(f"📝 Условия: {html.escape(deal.terms)}")

    lines.append("")
    lines.append("<b>Подтверждения:</b>")
    lines.append(f"• Продавец: {'✅' if deal.seller_confirmed else '⏳'}")
    lines.append(f"• Покупатель: {'✅' if deal.buyer_confirmed else '⏳'}")
    lines.append(f"• Админ-гарант: {'✅' if deal.admin_confirmed else '⏳'}")

    if deal.last_error and deal.status in {DEAL_STATUS_FAILED, DEAL_STATUS_READY_TO_TRANSFER}:
        lines.append("")
        lines.append(f"⚠️ Последняя ошибка: <code>{html.escape(deal.last_error[:500])}</code>")

    if deal.cancel_reason and deal.status == DEAL_STATUS_CANCELLED:
        lines.append("")
        lines.append(f"Причина отмены: {html.escape(deal.cancel_reason)}")

    lines.append("")
    lines.append("<i>Админ-гарант контролирует сделку и может подтвердить/отменить/передать подарок.</i>")

    if deal.status == DEAL_STATUS_AWAITING_CONNECTION:
        lines.append("")
        lines.append(
            "👉 Продавцу нужно подключить бота как бизнес-бота и выдать право управления подарками."
        )
    elif deal.status == DEAL_STATUS_AWAITING_GIFT:
        lines.append("")
        lines.append("👉 Продавец может нажать «Выбрать подарок» — бот покажет список уникальных подарков.")
    elif deal.status == DEAL_STATUS_AWAITING_TERMS:
        lines.append("")
        lines.append(
            "👉 Укажите условия командой <code>/terms цена/условия</code> в этом чате "
            "или попросите админа задать их через /set_terms."
        )
    elif deal.status == DEAL_STATUS_AWAITING_CONFIRMATION:
        lines.append("")
        lines.append("👉 Когда условия выполнены, стороны подтверждают сделку, а админ запускает передачу.")
    elif deal.status == DEAL_STATUS_READY_TO_TRANSFER:
        lines.append("")
        lines.append("👉 Всё готово. Админ может нажать «Передать подарок».")
    elif deal.status == DEAL_STATUS_COMPLETED:
        lines.append("")
        lines.append("✅ Подарок передан через бота.")

    return "\n".join(lines)


async def refresh_deal_status(db: Database, deal: Deal) -> Deal:
    """Advance deal status based on current data (roles/connection/gift/confirmations)."""
    # Terminal states stay terminal.
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        return deal

    # If roles are not set, stay pending.
    if not deal.seller_id or not deal.buyer_id:
        if deal.status != DEAL_STATUS_PENDING_ROLES:
            updated = await db.set_deal_status(deal.id, DEAL_STATUS_PENDING_ROLES)
            return updated or deal
        return deal

    # Roles set. If no gift selected, check connection.
    if not deal.gift_owned_gift_id:
        conn = await db.get_active_business_connection(deal.seller_id)
        if conn and conn.is_enabled and conn.can_transfer_and_upgrade_gifts and conn.can_view_gifts_and_stars:
            if deal.status in {DEAL_STATUS_PENDING_ROLES, DEAL_STATUS_AWAITING_CONNECTION}:
                updated = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_GIFT)
                return updated or deal
        else:
            if deal.status in {DEAL_STATUS_PENDING_ROLES}:
                updated = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONNECTION)
                return updated or deal
        return deal

    # Gift selected. Terms?
    if not deal.terms and not deal.price_text:
        if deal.status in {DEAL_STATUS_AWAITING_GIFT, DEAL_STATUS_AWAITING_CONNECTION, DEAL_STATUS_PENDING_ROLES}:
            updated = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_TERMS)
            return updated or deal
        # if already awaiting_confirmation/ready/failed, keep
        return deal

    # Terms set.
    if deal.status in {
        DEAL_STATUS_AWAITING_GIFT,
        DEAL_STATUS_AWAITING_CONNECTION,
        DEAL_STATUS_PENDING_ROLES,
        DEAL_STATUS_AWAITING_TERMS,
    }:
        updated = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONFIRMATION)
        return updated or deal

    # If both parties + admin confirmed, mark ready.
    if (
        deal.status == DEAL_STATUS_AWAITING_CONFIRMATION
        and deal.seller_confirmed
        and deal.buyer_confirmed
        and deal.admin_confirmed
    ):
        updated = await db.set_deal_status(deal.id, DEAL_STATUS_READY_TO_TRANSFER)
        return updated or deal

    return deal


def user_display_name(user: TgUser) -> str:
    name = user.full_name or ""
    if user.username and not name:
        name = f"@{user.username}"
    return name or str(user.id)


# =========================
# Keyboards
# =========================

def deal_card_keyboard(deal: Deal) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    deal_id = deal.id

    if deal.status == DEAL_STATUS_PENDING_ROLES:
        if deal.seller_id is None:
            kb.button(text="🎁 Я продавец (отдаю подарок)", callback_data=f"deal:role:{deal_id}:seller")
        if deal.buyer_id is None:
            kb.button(text="💰 Я покупатель (получаю подарок)", callback_data=f"deal:role:{deal_id}:buyer")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_AWAITING_CONNECTION:
        kb.button(text="🔌 Инструкция по подключению", callback_data=f"deal:connect:{deal_id}")
        kb.button(text="✅ Проверить подключение", callback_data=f"deal:checkconn:{deal_id}")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_AWAITING_GIFT:
        kb.button(text="🎁 Выбрать подарок", callback_data=f"deal:pickgift:{deal_id}:0")
        kb.button(text="🔌 Инструкция по подключению", callback_data=f"deal:connect:{deal_id}")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_AWAITING_TERMS:
        kb.button(text="📝 Как указать условия", callback_data=f"deal:termshelp:{deal_id}")
        kb.button(text="✅ Условия согласованы", callback_data=f"deal:termsok:{deal_id}")
        kb.button(text="🎁 Сменить подарок", callback_data=f"deal:pickgift:{deal_id}:0")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_AWAITING_CONFIRMATION:
        kb.button(text="✅ Подтвердить сделку", callback_data=f"deal:confirm:{deal_id}")
        kb.button(text="↩️ Снять подтверждение", callback_data=f"deal:unconfirm:{deal_id}")
        kb.button(text="🚀 Передать подарок", callback_data=f"deal:transfer:{deal_id}")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_READY_TO_TRANSFER:
        kb.button(text="🚀 Передать подарок", callback_data=f"deal:transfer:{deal_id}")
        kb.adjust(1)

    elif deal.status == DEAL_STATUS_FAILED:
        kb.button(text="🚀 Повторить передачу", callback_data=f"deal:transfer:{deal_id}")
        kb.button(text="🎁 Сменить подарок", callback_data=f"deal:pickgift:{deal_id}:0")
        kb.adjust(1)

    # Common buttons
    if deal.status not in (DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED):
        kb.button(text="🔄 Обновить", callback_data=f"deal:refresh:{deal_id}")
        kb.button(text="❌ Отменить", callback_data=f"deal:cancel:{deal_id}")
        # keep refresh/cancel on same row
        # adjust: if there were other 1-wide buttons, last two will form a row
        # We'll handle layout manually below.
    else:
        kb.button(text="🔄 Обновить", callback_data=f"deal:refresh:{deal_id}")

    # Manual layout: make everything 1-column except the last refresh/cancel pair
    buttons = list(kb.buttons)
    # Rebuild with better layout
    kb2 = InlineKeyboardBuilder()
    # Add all except refresh/cancel
    refresh = None
    cancel = None
    others: list[InlineKeyboardButton] = []
    for b in buttons:
        if b.callback_data == f"deal:refresh:{deal_id}":
            refresh = b
        elif b.callback_data == f"deal:cancel:{deal_id}":
            cancel = b
        else:
            others.append(b)
    for b in others:
        kb2.add(b)
    kb2.adjust(*([1] * len(others))) if others else None
    if refresh and cancel:
        kb2.row(refresh, cancel)
    elif refresh:
        kb2.row(refresh)
    return kb2.as_markup()


def gifts_keyboard(*, deal_id: int, page: int, total_pages: int, items: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """
    items: list of (idx, label)
    """
    kb = InlineKeyboardBuilder()
    for idx, label in items:
        kb.button(text=label, callback_data=f"deal:gift:{deal_id}:{idx}")
    kb.adjust(1)

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"deal:pickgift:{deal_id}:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{max(total_pages, 1)}", callback_data=f"deal:noop:{deal_id}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"deal:pickgift:{deal_id}:{page + 1}"))
    if nav:
        kb.row(*nav)

    kb.row(InlineKeyboardButton(text="↩️ Назад к сделке", callback_data=f"deal:refresh:{deal_id}"))
    return kb.as_markup()


def confirm_cancel_keyboard(*, deal_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, отменить", callback_data=f"deal:cancel_yes:{deal_id}")
    kb.button(text="↩️ Нет", callback_data=f"deal:refresh:{deal_id}")
    kb.adjust(2)
    return kb.as_markup()


def admin_deal_keyboard(deal_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Админ: подтвердить", callback_data=f"deal:admin_confirm:{deal_id}")
    kb.button(text="🚀 Админ: передать", callback_data=f"deal:transfer:{deal_id}")
    kb.button(text="❌ Админ: отменить", callback_data=f"deal:cancel:{deal_id}")
    kb.button(text="🔄 Обновить", callback_data=f"deal:refresh:{deal_id}")
    kb.adjust(1)
    return kb.as_markup()


# =========================
# Middleware
# =========================

class ContextMiddleware(BaseMiddleware):
    def __init__(self, *, db: Database, config: Config) -> None:
        self.db = db
        self.config = config

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        data["db"] = self.db
        data["config"] = self.config

        user: TgUser | None = data.get("event_from_user")
        if user is not None:
            try:
                await self.db.upsert_user(
                    user_id=user.id,
                    username=user.username,
                    full_name=user.full_name,
                )
            except Exception:
                # Don't block the handler on a best-effort upsert.
                pass

        return await handler(event, data)


# =========================
# Handlers: common
# =========================

common_router = Router(name="common")


@common_router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    args = (command.args or "").strip()
    if args.startswith("deal_"):
        try:
            deal_id = int(args.split("_", 1)[1])
        except ValueError:
            deal_id = None
        if deal_id is not None:
            deal = await db.get_deal(deal_id)
            if deal:
                deal = await refresh_deal_status(db, deal)
                viewer_is_admin = config.is_admin(
                    user_id=message.from_user.id if message.from_user else None,
                    username=message.from_user.username if message.from_user else None,
                )
                await message.answer(
                    render_deal_card(deal, viewer_is_admin=viewer_is_admin),
                    reply_markup=deal_card_keyboard(deal),
                )
                return
    await message.answer(START_TEXT)


@common_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@common_router.message(Command("mydeals"))
async def cmd_mydeals(message: Message, db: Database) -> None:
    if not message.from_user:
        return
    deals = await db.list_deals_for_user(message.from_user.id, limit=20)
    if not deals:
        await message.answer("У вас пока нет сделок.")
        return

    lines = ["<b>Ваши последние сделки:</b>", ""]
    for deal in deals:
        role = []
        if deal.seller_id == message.from_user.id:
            role.append("продавец")
        if deal.buyer_id == message.from_user.id:
            role.append("покупатель")
        if deal.creator_id == message.from_user.id:
            role.append("создатель")
        role_text = ", ".join(role) if role else "участник"
        gift = html.escape(deal.gift_title or "подарок не выбран")
        lines.append(
            f"• <b>#{deal.id}</b> — {html.escape(deal.status)} — {html.escape(role_text)}\n"
            f"  {gift}"
        )
    lines.append("")
    lines.append("Откройте сделку командой: <code>/dealinfo &lt;id&gt;</code> (для админа) или по кнопке из чата сделки.")
    await message.answer("\n".join(lines))


@common_router.callback_query(F.data.startswith("deal:noop:"))
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@common_router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else None
    parts = [f"chat_id: <code>{chat_id}</code>"]
    if user_id is not None:
        parts.append(f"your_id: <code>{user_id}</code>")
    await message.answer("\n".join(parts))


# =========================
# Handlers: deals
# =========================

deals_router = Router(name="deals")

GIFTS_PER_PAGE = 5


# -------------------- helpers --------------------


def _is_group(message: Message) -> bool:
    return message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}


async def _send_or_edit_deal_card(
    *,
    bot: Bot,
    db: Database,
    deal: Deal,
    chat_id: int,
    message_id: int | None = None,
) -> int:
    text = render_deal_card(deal)
    markup = deal_card_keyboard(deal)
    if message_id is not None:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=markup,
            )
            await db.bind_deal_message(deal_id=deal.id, chat_id=chat_id, message_id=message_id, kind="card")
            return message_id
        except TelegramBadRequest as e:
            # message not modified etc. - ignore "message is not modified"
            if "message is not modified" in str(e).lower():
                return message_id
            # otherwise fall through to send
        except Exception:
            pass

    msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
    await db.bind_deal_message(deal_id=deal.id, chat_id=msg.chat.id, message_id=msg.message_id, kind="card")
    return msg.message_id


async def _refresh_card_for_callback(callback: CallbackQuery, db: Database, deal: Deal) -> None:
    text = render_deal_card(deal)
    markup = deal_card_keyboard(deal)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=markup)
            await db.bind_deal_message(
                deal_id=deal.id,
                chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                kind="card",
            )
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
        except Exception:
            pass
    # fallback
    if callback.message:
        msg = await callback.message.answer(text, reply_markup=markup)
        await db.bind_deal_message(deal_id=deal.id, chat_id=msg.chat.id, message_id=msg.message_id, kind="card")


async def _broadcast_deal_update(bot: Bot, db: Database, deal: Deal) -> None:
    """Best-effort update of all known deal card messages."""
    messages = await db.get_deal_messages(deal.id)
    text = render_deal_card(deal)
    markup = deal_card_keyboard(deal)
    for chat_id, message_id, kind in messages:
        if kind != "card":
            continue
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                continue
        except Exception:
            continue


def _deal_actor_is_admin(config: Config, *, user_id: int | None, username: str | None) -> bool:
    return config.is_admin(user_id=user_id, username=username)


def _ensure_actor(callback: CallbackQuery, config: Config, deal: Deal) -> bool:
    user = callback.from_user
    if user is None:
        return False
    return can_manage_deal(deal, user_id=user.id, config=config, username=user.username)


def _format_gift_button_label(title: str, transfer_star_count: int | None, can_transfer_now: bool) -> str:
    prefix = "" if can_transfer_now else "⛔ "
    suffix = ""
    if transfer_star_count is None:
        suffix = ""
    elif transfer_star_count == 0:
        suffix = " · бесплатно"
    else:
        suffix = f" · {transfer_star_count}⭐"
    label = f"{prefix}{title}{suffix}"
    if len(label) > 60:
        label = label[:57] + "..."
    return label


# -------------------- commands --------------------


@deals_router.message(Command("deal"))
async def cmd_deal(message: Message, bot: Bot, db: Database, config: Config) -> None:
    if not _is_group(message):
        await message.answer(ONLY_IN_GROUP)
        return
    if not message.from_user:
        return

    existing = await db.get_active_deal_for_chat(message.chat.id)
    if existing:
        existing = await refresh_deal_status(db, existing)
        await message.answer(
            f"В этом чате уже есть активная сделка #{existing.id}.",
            reply_markup=deal_card_keyboard(existing),
        )
        await _send_or_edit_deal_card(bot=bot, db=db, deal=existing, chat_id=message.chat.id)
        return

    deal = await db.create_deal(
        chat_id=message.chat.id,
        chat_title=message.chat.title,
        creator_id=message.from_user.id,
    )
    await _send_or_edit_deal_card(bot=bot, db=db, deal=deal, chat_id=message.chat.id)


@deals_router.message(Command("status"))
async def cmd_status(message: Message, bot: Bot, db: Database) -> None:
    if not _is_group(message):
        # In DM show last deal of user
        if not message.from_user:
            return
        deals = await db.list_deals_for_user(message.from_user.id, limit=1)
        if not deals:
            await message.answer("У вас нет сделок.")
            return
        deal = await refresh_deal_status(db, deals[0])
        await _send_or_edit_deal_card(bot=bot, db=db, deal=deal, chat_id=message.chat.id)
        return

    deal = await db.get_active_deal_for_chat(message.chat.id)
    if not deal:
        await message.answer(NO_ACTIVE_DEAL)
        return
    deal = await refresh_deal_status(db, deal)
    await _send_or_edit_deal_card(bot=bot, db=db, deal=deal, chat_id=message.chat.id)


@deals_router.message(Command("cancel"))
async def cmd_cancel(message: Message, db: Database, config: Config, bot: Bot) -> None:
    if not message.from_user:
        return

    # Determine target deal
    deal = None
    if _is_group(message):
        deal = await db.get_active_deal_for_chat(message.chat.id)
    else:
        deals = await db.list_deals_for_user(message.from_user.id, limit=1)
        deal = deals[0] if deals else None

    if not deal:
        await message.answer(NO_ACTIVE_DEAL)
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Эта сделка уже завершена или отменена.")
        return

    if not can_manage_deal(deal, user_id=message.from_user.id, config=config, username=message.from_user.username):
        await message.answer(NOT_A_PARTICIPANT)
        return

    await message.answer(
        f"Отменить сделку #{deal.id}?",
        reply_markup=confirm_cancel_keyboard(deal_id=deal.id),
    )


@deals_router.message(Command("terms"))
async def cmd_terms(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not message.from_user:
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer(
            "Использование: <code>/terms цена/условия</code>\n"
            "Пример: <code>/terms 15 TON, оплата после подтверждения админа</code>"
        )
        return

    if len(text) > 1000:
        await message.answer("Слишком длинный текст условий (макс. 1000 символов).")
        return

    if _is_group(message):
        deal = await db.get_active_deal_for_chat(message.chat.id)
    else:
        deals = await db.list_deals_for_user(message.from_user.id, limit=1)
        deal = deals[0] if deals else None

    if not deal:
        await message.answer(NO_ACTIVE_DEAL)
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return
    if not can_manage_deal(deal, user_id=message.from_user.id, config=config, username=message.from_user.username):
        await message.answer(NOT_A_PARTICIPANT)
        return

    deal = await db.set_terms(deal.id, terms=text) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Условия для сделки #{deal.id} сохранены.")
    await _broadcast_deal_update(bot, db, deal)


@deals_router.message(Command("price"))
async def cmd_price(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not message.from_user:
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("Использование: <code>/price 10 TON</code> или <code>/price 5000 RUB</code>")
        return
    if len(text) > 200:
        await message.answer("Слишком длинный текст цены (макс. 200 символов).")
        return

    deal = await db.get_active_deal_for_chat(message.chat.id) if _is_group(message) else None
    if not deal:
        deals = await db.list_deals_for_user(message.from_user.id, limit=1)
        deal = deals[0] if deals else None
    if not deal:
        await message.answer(NO_ACTIVE_DEAL)
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return
    if not can_manage_deal(deal, user_id=message.from_user.id, config=config, username=message.from_user.username):
        await message.answer(NOT_A_PARTICIPANT)
        return

    deal = await db.set_terms(deal.id, price_text=text) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Цена для сделки #{deal.id} сохранена: {html.escape(text)}")
    await _broadcast_deal_update(bot, db, deal)


# -------------------- callbacks --------------------


async def _get_deal_for_callback(callback: CallbackQuery, db: Database, deal_id: int) -> Deal | None:
    deal = await db.get_deal(deal_id)
    if not deal:
        await callback.answer("Сделка не найдена.", show_alert=True)
        return None
    return deal


def _parse_deal_id(data: str) -> int | None:
    # formats: deal:action:<deal_id>:...
    parts = data.split(":")
    if len(parts) < 3:
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


@deals_router.callback_query(F.data.startswith("deal:refresh:"))
async def cb_refresh(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Обновлено.")


@deals_router.callback_query(F.data.startswith("deal:role:"))
async def cb_role(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    # deal:role:{deal_id}:{role}
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    try:
        deal_id = int(parts[2])
    except ValueError:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    role = parts[3]
    if role not in {"seller", "buyer"}:
        await callback.answer("Некорректная роль.", show_alert=True)
        return

    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status != DEAL_STATUS_PENDING_ROLES:
        await callback.answer("Роли уже зафиксированы для этой сделки.", show_alert=True)
        return

    user = callback.from_user
    if not user:
        await callback.answer("Не удалось определить пользователя.", show_alert=True)
        return

    # Prevent one person taking both roles
    if role == "seller":
        if deal.buyer_id == user.id:
            await callback.answer("Вы уже выбраны покупателем в этой сделке.", show_alert=True)
            return
        if deal.seller_id and deal.seller_id != user.id:
            await callback.answer(ALREADY_HAS_ROLE, show_alert=True)
            return
        deal = await db.set_deal_roles(deal.id, seller_id=user.id, seller_username=user.username) or deal
    else:
        if deal.seller_id == user.id:
            await callback.answer("Вы уже выбраны продавцом в этой сделке.", show_alert=True)
            return
        if deal.buyer_id and deal.buyer_id != user.id:
            await callback.answer(ALREADY_HAS_ROLE, show_alert=True)
            return
        deal = await db.set_deal_roles(deal.id, buyer_id=user.id, buyer_username=user.username) or deal

    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    role_name = "продавца" if role == "seller" else "покупателя"
    await callback.answer(f"Роль {role_name} назначена.")


@deals_router.callback_query(F.data.startswith("deal:connect:"))
async def cb_connect(callback: CallbackQuery, db: Database, bot: Bot) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return

    # Show instructions as alert-like message (send separate message to avoid cluttering)
    await callback.answer()
    if callback.message:
        me = await bot.get_me()
        bot_username = me.username
        text = BUSINESS_CONNECT_INSTRUCTIONS
        if bot_username:
            text += f"\n\n🤖 Бот для подключения: @{bot_username}"
        await callback.message.answer(text)


@deals_router.callback_query(F.data.startswith("deal:checkconn:"))
async def cb_checkconn(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return

    if not deal.seller_id:
        await callback.answer("Сначала выберите продавца.", show_alert=True)
        return

    conn = await db.get_active_business_connection(deal.seller_id)
    if not conn or not conn.is_enabled:
        await callback.answer("Бизнес-подключение не найдено. Продавцу нужно подключить бота в Telegram Business.", show_alert=True)
        return

    missing = []
    if not conn.can_view_gifts_and_stars:
        missing.append("просмотр подарков/звёзд")
    if not conn.can_transfer_and_upgrade_gifts:
        missing.append("передача подарков")
    if missing:
        await callback.answer(
            "Подключение есть, но не хватает прав: " + ", ".join(missing),
            show_alert=True,
        )
        return

    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Подключение найдено! Можно выбирать подарок.")


@deals_router.callback_query(F.data.startswith("deal:pickgift:"))
async def cb_pickgift(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    # deal:pickgift:{deal_id}:{page}
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    try:
        deal_id = int(parts[2])
        page = max(0, int(parts[3]))
    except ValueError:
        await callback.answer("Некорректные данные.", show_alert=True)
        return

    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return

    user = callback.from_user
    if not user:
        await callback.answer("Не удалось определить пользователя.", show_alert=True)
        return

    is_admin = _deal_actor_is_admin(config, user_id=user.id, username=user.username)
    if not is_admin and deal.seller_id != user.id:
        await callback.answer("Выбрать подарок может только продавец (или админ).", show_alert=True)
        return

    if not deal.seller_id:
        await callback.answer("Сначала назначьте продавца.", show_alert=True)
        return

    conn = await db.get_active_business_connection(deal.seller_id)
    if not conn or not conn.is_enabled:
        await callback.answer("У продавца нет активного бизнес-подключения.", show_alert=True)
        return
    if not conn.can_view_gifts_and_stars or not conn.can_transfer_and_upgrade_gifts:
        await callback.answer("У бизнес-подключения не хватает прав на просмотр/передачу подарков.", show_alert=True)
        return

    # Fetch gifts (from seller's business account)
    try:
        gifts = await fetch_transferable_unique_gifts(bot, business_connection_id=conn.connection_id)
    except TelegramBadRequest as e:
        logger.exception("Failed to fetch gifts for deal %s", deal_id)
        await callback.answer(f"Ошибка Telegram API: {e.message[:180]}", show_alert=True)
        return
    except TelegramForbiddenError as e:
        logger.exception("Forbidden fetching gifts for deal %s", deal_id)
        await callback.answer(f"Ошибка доступа: {e.message[:180]}", show_alert=True)
        return
    except Exception:
        logger.exception("Unexpected error fetching gifts for deal %s", deal_id)
        await callback.answer("Не удалось получить список подарков. Попробуйте позже.", show_alert=True)
        return

    if not gifts:
        await callback.answer("У продавца не найдено уникальных подарков для передачи.", show_alert=True)
        return

    # Cache gifts for this (seller user who will click? actually the actor who selects) - use seller_id as cache owner
    cache_owner = deal.seller_id
    await db.clear_gift_cache(user_id=cache_owner, deal_id=deal.id)
    for idx, gift in enumerate(gifts):
        await db.save_gift_cache_item(
            user_id=cache_owner,
            deal_id=deal.id,
            idx=idx,
            owned_gift_id=gift.owned_gift_id,
            gift_title=gift.title,
            gift_slug=gift.slug,
            gift_unique_id=gift.unique_id,
            transfer_star_count=gift.transfer_star_count,
            can_transfer=gift.can_transfer_now,
            raw=gift.raw,
        )

    total_pages = max(1, math.ceil(len(gifts) / GIFTS_PER_PAGE))
    page = min(page, total_pages - 1)
    start = page * GIFTS_PER_PAGE
    end = start + GIFTS_PER_PAGE
    page_items = gifts[start:end]

    items: list[tuple[int, str]] = []
    lines = [f"<b>Выберите подарок для сделки #{deal.id}</b>", ""]
    for i, gift in enumerate(page_items, start=start):
        label = _format_gift_button_label(gift.title, gift.transfer_star_count, gift.can_transfer_now)
        items.append((i, label))
        lock_note = ""
        if not gift.can_transfer_now:
            if gift.locked_until:
                lock_note = f" (заблокирован до <code>{gift.locked_until}</code> unix)"
            else:
                lock_note = " (сейчас недоступен для передачи)"
        star_note = f", стоимость передачи: {format_transfer_star_count(gift.transfer_star_count)}"
        lines.append(f"{i + 1}. <b>{html.escape(gift.title)}</b>{star_note}{lock_note}")

    lines.append("")
    lines.append("Нажмите на подарок ниже, чтобы выбрать его для сделки.")
    lines.append("Если подарок недоступен для передачи сейчас, бот не позволит его выбрать.")

    text = "\n".join(lines)
    markup = gifts_keyboard(deal_id=deal.id, page=page, total_pages=total_pages, items=items)

    # Send list to DM of the clicking user (seller/admin). If fails, fallback to current chat.
    sent_to_dm = False
    try:
        await bot.send_message(chat_id=user.id, text=text, reply_markup=markup)
        sent_to_dm = True
    except Exception:
        sent_to_dm = False

    if sent_to_dm:
        await callback.answer("Список подарков отправил вам в личные сообщения.", show_alert=True)
    else:
        # Fallback: send in the same chat (if it's a private chat or bot can reply)
        if callback.message:
            await callback.message.answer(text, reply_markup=markup)
        await callback.answer("Не смог отправить в ЛС. Список показан здесь.", show_alert=True)


@deals_router.callback_query(F.data.startswith("deal:gift:"))
async def cb_gift_select(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    # deal:gift:{deal_id}:{idx}
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    try:
        deal_id = int(parts[2])
        idx = int(parts[3])
    except ValueError:
        await callback.answer("Некорректные данные.", show_alert=True)
        return

    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return

    user = callback.from_user
    if not user:
        await callback.answer("Не удалось определить пользователя.", show_alert=True)
        return

    is_admin = _deal_actor_is_admin(config, user_id=user.id, username=user.username)
    if not is_admin and deal.seller_id != user.id:
        await callback.answer("Только продавец (или админ) может выбрать подарок.", show_alert=True)
        return

    if not deal.seller_id:
        await callback.answer("У сделки нет продавца.", show_alert=True)
        return

    item = await db.get_gift_cache_item(user_id=deal.seller_id, deal_id=deal.id, idx=idx)
    if not item:
        await callback.answer("Список подарков устарел. Нажмите «Выбрать подарок» ещё раз.", show_alert=True)
        return

    if not bool(item["can_transfer"]):
        await callback.answer("Этот подарок сейчас нельзя передать. Выберите другой.", show_alert=True)
        return

    deal = await db.set_deal_gift(
        deal.id,
        owner_user_id=deal.seller_id,
        owned_gift_id=str(item["owned_gift_id"]),
        gift_title=str(item["gift_title"] or "Подарок"),
        gift_slug=item["gift_slug"],
        gift_unique_id=item["gift_unique_id"],
    ) or deal
    # Reset confirmations when gift changes
    deal = await db.reset_confirmations(deal.id) or deal
    deal = await refresh_deal_status(db, deal)

    # Try to delete/ack the gift list message
    try:
        if callback.message:
            await callback.message.edit_text(
                f"✅ Для сделки #{deal.id} выбран подарок: <b>{html.escape(str(item['gift_title']))}</b>\n"
                f"Вернитесь в чат сделки для продолжения."
            )
    except Exception:
        pass

    await callback.answer("Подарок выбран.")
    await _broadcast_deal_update(bot, db, deal)


@deals_router.callback_query(F.data.startswith("deal:termshelp:"))
async def cb_termshelp(callback: CallbackQuery, db: Database) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            f"📝 Чтобы указать условия сделки #{deal_id}, отправьте в чат сделки команду:\n"
            f"<code>/terms цена/условия</code>\n\n"
            f"Например:\n<code>/terms 15 TON, оплата после подтверждения гаранта</code>\n\n"
            f"Также можно отдельно указать цену:\n<code>/price 15 TON</code>"
        )


@deals_router.callback_query(F.data.startswith("deal:termsok:"))
async def cb_termsok(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status not in {DEAL_STATUS_AWAITING_TERMS, DEAL_STATUS_AWAITING_CONFIRMATION}:
        await callback.answer("Сейчас нельзя подтвердить условия.", show_alert=True)
        return
    user = callback.from_user
    if not user:
        return
    if not can_manage_deal(deal, user_id=user.id, config=config, username=user.username):
        await callback.answer(NOT_A_PARTICIPANT, show_alert=True)
        return

    # If no terms/price set, allow but warn
    if not deal.terms and not deal.price_text:
        # Still allow moving forward, but set a default note
        deal = await db.set_terms(deal.id, terms="Условия согласованы сторонами в чате.") or deal

    deal = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONFIRMATION) or deal
    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Условия отмечены как согласованные.")


@deals_router.callback_query(F.data.startswith("deal:confirm:"))
async def cb_confirm(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status not in {DEAL_STATUS_AWAITING_CONFIRMATION, DEAL_STATUS_READY_TO_TRANSFER}:
        await callback.answer("Сейчас нельзя подтвердить эту сделку.", show_alert=True)
        return

    user = callback.from_user
    if not user:
        return
    is_admin = _deal_actor_is_admin(config, user_id=user.id, username=user.username)

    changed = False
    if is_admin:
        deal = await db.set_confirmation(deal.id, role="admin", value=True) or deal
        changed = True
    if deal.seller_id == user.id:
        deal = await db.set_confirmation(deal.id, role="seller", value=True) or deal
        changed = True
    if deal.buyer_id == user.id:
        deal = await db.set_confirmation(deal.id, role="buyer", value=True) or deal
        changed = True

    if not changed:
        await callback.answer("Подтвердить могут только участники сделки или админ.", show_alert=True)
        return

    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Подтверждение сохранено.")


@deals_router.callback_query(F.data.startswith("deal:unconfirm:"))
async def cb_unconfirm(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status not in {DEAL_STATUS_AWAITING_CONFIRMATION, DEAL_STATUS_READY_TO_TRANSFER, DEAL_STATUS_FAILED}:
        await callback.answer("Сейчас нельзя изменить подтверждение.", show_alert=True)
        return

    user = callback.from_user
    if not user:
        return
    is_admin = _deal_actor_is_admin(config, user_id=user.id, username=user.username)

    changed = False
    if is_admin:
        deal = await db.set_confirmation(deal.id, role="admin", value=False) or deal
        changed = True
    if deal.seller_id == user.id:
        deal = await db.set_confirmation(deal.id, role="seller", value=False) or deal
        changed = True
    if deal.buyer_id == user.id:
        deal = await db.set_confirmation(deal.id, role="buyer", value=False) or deal
        changed = True

    if not changed:
        await callback.answer("Снять подтверждение могут только участники сделки или админ.", show_alert=True)
        return

    # If it was ready, go back to confirmation
    if deal.status == DEAL_STATUS_READY_TO_TRANSFER:
        deal = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONFIRMATION) or deal
    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Подтверждение снято.")


@deals_router.callback_query(F.data.startswith("deal:cancel:"))
async def cb_cancel(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await callback.answer("Сделка уже завершена/отменена.", show_alert=True)
        return

    user = callback.from_user
    if not user:
        return
    if not can_manage_deal(deal, user_id=user.id, config=config, username=user.username):
        await callback.answer(NOT_A_PARTICIPANT, show_alert=True)
        return

    await callback.answer()
    if callback.message:
        await callback.message.answer(
            f"Отменить сделку #{deal.id}?",
            reply_markup=confirm_cancel_keyboard(deal_id=deal.id),
        )


@deals_router.callback_query(F.data.startswith("deal:cancel_yes:"))
async def cb_cancel_yes(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    # deal:cancel_yes:{id}
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    try:
        deal_id = int(parts[2])
    except ValueError:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await callback.answer("Сделка уже завершена/отменена.", show_alert=True)
        return
    user = callback.from_user
    if not user:
        return
    if not can_manage_deal(deal, user_id=user.id, config=config, username=user.username):
        await callback.answer(NOT_A_PARTICIPANT, show_alert=True)
        return

    reason = f"Отменено пользователем {user.id}"
    deal = await db.mark_cancelled(deal.id, reason=reason) or deal
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Сделка отменена.")
    await _broadcast_deal_update(bot, db, deal)


@deals_router.callback_query(F.data.startswith("deal:admin_confirm:"))
async def cb_admin_confirm(callback: CallbackQuery, db: Database, config: Config) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return
    user = callback.from_user
    if not user or not _deal_actor_is_admin(config, user_id=user.id, username=user.username):
        await callback.answer("Только админ-гарант может подтвердить сделку как админ.", show_alert=True)
        return
    if deal.status not in {DEAL_STATUS_AWAITING_CONFIRMATION, DEAL_STATUS_READY_TO_TRANSFER, DEAL_STATUS_AWAITING_TERMS}:
        await callback.answer("Сейчас нельзя подтвердить эту сделку.", show_alert=True)
        return

    # If terms not set, set a default
    if not deal.terms and not deal.price_text:
        deal = await db.set_terms(deal.id, terms="Подтверждено администратором.") or deal

    deal = await db.set_confirmation(deal.id, role="admin", value=True) or deal
    if deal.status == DEAL_STATUS_AWAITING_TERMS:
        deal = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONFIRMATION) or deal
    deal = await refresh_deal_status(db, deal)
    await _refresh_card_for_callback(callback, db, deal)
    await callback.answer("Админ-подтверждение сохранено.")


@deals_router.callback_query(F.data.startswith("deal:transfer:"))
async def cb_transfer(callback: CallbackQuery, db: Database, config: Config, bot: Bot) -> None:
    deal_id = _parse_deal_id(callback.data or "")
    if deal_id is None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    deal = await _get_deal_for_callback(callback, db, deal_id)
    if not deal:
        return

    user = callback.from_user
    if not user:
        return

    # Only admin can execute transfer (guarantor controls everything).
    if not _deal_actor_is_admin(config, user_id=user.id, username=user.username):
        await callback.answer(
            "Передачу подарка может выполнить только админ-гарант.",
            show_alert=True,
        )
        return

    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await callback.answer("Сделка уже завершена/отменена.", show_alert=True)
        return

    if deal.status not in {
        DEAL_STATUS_AWAITING_CONFIRMATION,
        DEAL_STATUS_READY_TO_TRANSFER,
        DEAL_STATUS_FAILED,
        DEAL_STATUS_AWAITING_TERMS,
    }:
        await callback.answer(
            "Передача пока невозможна. Проверьте, что выбраны роли, подарок и условия.",
            show_alert=True,
        )
        return

    if not deal.seller_id or not deal.buyer_id:
        await callback.answer("В сделке должны быть назначены продавец и покупатель.", show_alert=True)
        return
    if not deal.gift_owned_gift_id:
        await callback.answer("Подарок не выбран.", show_alert=True)
        return
    if deal.seller_id == deal.buyer_id:
        await callback.answer("Продавец и покупатель не могут быть одним пользователем.", show_alert=True)
        return

    conn = await db.get_active_business_connection(deal.seller_id)
    if not conn or not conn.is_enabled:
        await callback.answer("У продавца нет активного бизнес-подключения бота.", show_alert=True)
        return
    if not conn.can_transfer_and_upgrade_gifts:
        await callback.answer("У бота нет права передачи подарков у продавца.", show_alert=True)
        return

    # Best-effort: find current gift info to know star_count / transferability
    star_count: int | None = None
    gift_found = False
    gift_transferable = True
    gift_note = None
    try:
        gifts = await fetch_transferable_unique_gifts(bot, business_connection_id=conn.connection_id)
        for g in gifts:
            if g.owned_gift_id == deal.gift_owned_gift_id:
                gift_found = True
                star_count = g.transfer_star_count
                gift_transferable = g.can_transfer_now
                if not gift_transferable:
                    gift_note = "Подарок сейчас заблокирован для передачи (ожидайте окончания периода блокировки)."
                break
    except Exception as e:
        logger.warning("Could not prefetch gift info for deal %s: %s", deal.id, e)

    if gift_found and not gift_transferable:
        await callback.answer(gift_note or "Подарок сейчас нельзя передать.", show_alert=True)
        return

    # If transfer costs stars, make sure we have the right to spend stars.
    if star_count and star_count > 0 and not conn.can_transfer_stars:
        await callback.answer(
            f"Передача этого подарка стоит {star_count}⭐, но у бота нет права «Передача звёзд». "
            f"Попросите продавца выдать это право в настройках бизнес-бота.",
            show_alert=True,
        )
        return

    await callback.answer("Запускаю передачу подарка...", show_alert=False)

    # Mark as in-progress by updating last_error (optional) / keep status
    await db.set_deal_status(deal.id, DEAL_STATUS_READY_TO_TRANSFER, last_error=None)

    try:
        await transfer_unique_gift(
            bot,
            business_connection_id=conn.connection_id,
            owned_gift_id=deal.gift_owned_gift_id,
            new_owner_chat_id=deal.buyer_id,
            star_count=star_count,
        )
    except TelegramBadRequest as e:
        err = f"TelegramBadRequest: {e.message}"
        logger.exception("Transfer failed for deal %s", deal.id)
        deal = await db.mark_failed(deal.id, error=err) or deal
        await _refresh_card_for_callback(callback, db, deal)
        await _broadcast_deal_update(bot, db, deal)
        # Send a clear message to the chat too
        if callback.message:
            hint = _transfer_error_hint(e.message)
            await callback.message.answer(
                f"⚠️ Не удалось передать подарок по сделке #{deal.id}.\n"
                f"Ошибка: <code>{html.escape(str(e.message))}</code>\n\n{html.escape(hint)}"
            )
        return
    except TelegramForbiddenError as e:
        err = f"TelegramForbiddenError: {e.message}"
        logger.exception("Transfer forbidden for deal %s", deal.id)
        deal = await db.mark_failed(deal.id, error=err) or deal
        await _refresh_card_for_callback(callback, db, deal)
        await _broadcast_deal_update(bot, db, deal)
        if callback.message:
            await callback.message.answer(
                f"⚠️ Не удалось передать подарок по сделке #{deal.id}.\n"
                f"Ошибка доступа: <code>{html.escape(str(e.message))}</code>"
            )
        return
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        logger.exception("Unexpected transfer error for deal %s", deal.id)
        deal = await db.mark_failed(deal.id, error=err) or deal
        await _refresh_card_for_callback(callback, db, deal)
        await _broadcast_deal_update(bot, db, deal)
        if callback.message:
            await callback.message.answer(
                f"⚠️ Не удалось передать подарок по сделке #{deal.id}.\n"
                f"Ошибка: <code>{type(e).__name__}</code>"
            )
        return

    deal = await db.mark_completed(deal.id) or deal
    await _refresh_card_for_callback(callback, db, deal)
    await _broadcast_deal_update(bot, db, deal)

    if callback.message:
        await callback.message.answer(
            f"🎉 Подарок по сделке #{deal.id} успешно передан покупателю!"
        )

    # Notify parties in DM (best-effort)
    for uid, text in [
        (deal.seller_id, f"🎉 Подарок по сделке #{deal.id} был передан покупателю. Сделка завершена."),
        (deal.buyer_id, f"🎉 Вам передали подарок по сделке #{deal.id}! Сделка завершена."),
    ]:
        if not uid:
            continue
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass


def _transfer_error_hint(message: str) -> str:
    msg = message.lower()
    if "bot is not a business bot" in msg or "business" in msg and "not" in msg:
        return "Проверьте, что бот подключён как бизнес-бот у продавца и у бота включён Business Mode в @BotFather."
    if "not enough" in msg and "star" in msg:
        return "На бизнес-аккаунте продавца не хватает звёзд для платной передачи подарка."
    if "chat not found" in msg or "user not found" in msg or "peer" in msg:
        return "Покупатель должен открыть бота в личных сообщениях (нажать /start), чтобы бот мог передать ему подарок."
    if "24 hour" in msg or "active" in msg:
        return "Получатель должен быть активен в Telegram за последние 24 часа."
    if "can\'t be transferred" in msg or "cannot be transferred" in msg or "transfer" in msg:
        return "Этот подарок сейчас нельзя передать (возможна блокировка по времени, ограничения Telegram или тип подарка)."
    if "rights" in msg or "permission" in msg:
        return "Проверьте права бизнес-бота: нужны «Просмотр подарков и звёзд» и «Передача подарков»."
    return "Проверьте права бизнес-бота, наличие подарка у продавца и то, что покупатель начал диалог с ботом."


# =========================
# Handlers: admin
# =========================

admin_router = Router(name="admin")


def _is_admin(message: Message, config: Config) -> bool:
    if not message.from_user:
        return False
    return config.is_admin(user_id=message.from_user.id, username=message.from_user.username)


def _parse_id_arg(command: CommandObject) -> int | None:
    args = (command.args or "").strip()
    if not args:
        return None
    # take first token
    token = args.split()[0].lstrip("#")
    try:
        return int(token)
    except ValueError:
        return None


def _parse_id_and_tail(command: CommandObject) -> tuple[int | None, str]:
    args = (command.args or "").strip()
    if not args:
        return None, ""
    # format: <id> | <text>  OR  <id> <text>
    if "|" in args:
        left, right = args.split("|", 1)
        left = left.strip().lstrip("#")
        try:
            return int(left), right.strip()
        except ValueError:
            return None, right.strip()
    parts = args.split(maxsplit=1)
    try:
        deal_id = int(parts[0].lstrip("#"))
    except ValueError:
        return None, args
    tail = parts[1].strip() if len(parts) > 1 else ""
    return deal_id, tail


async def _broadcast_deal_update(bot: Bot, db: Database, deal) -> None:
    messages = await db.get_deal_messages(deal.id)
    text = render_deal_card(deal)
    markup = deal_card_keyboard(deal)
    for chat_id, message_id, kind in messages:
        if kind != "card":
            continue
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup)
        except Exception:
            continue


@admin_router.message(Command("admin"))
async def cmd_admin(message: Message, config: Config) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return

    admin_names = ", ".join(f"@{u}" for u in sorted(config.admin_usernames)) or "(не задано)"
    admin_ids = ", ".join(str(i) for i in sorted(config.admin_ids)) or "(не задано)"
    await message.answer(
        "🛡 <b>Панель администратора</b>\n\n"
        f"Админы по username: {admin_names}\n"
        f"Админы по ID: {admin_ids}\n\n"
        "<b>Команды:</b>\n"
        "/deals — активные сделки\n"
        "/all_deals — последние сделки\n"
        "/dealinfo &lt;id&gt; — детали сделки\n"
        "/force_confirm &lt;id&gt; — подтвердить сделку от имени админа\n"
        "/force_transfer &lt;id&gt; — выполнить передачу подарка\n"
        "/force_cancel &lt;id&gt; [причина] — отменить сделку\n"
        "/set_seller &lt;id&gt; &lt;@username|id&gt; — назначить продавца\n"
        "/set_buyer &lt;id&gt; &lt;@username|id&gt; — назначить покупателя\n"
        "/set_terms &lt;id&gt; | &lt;текст&gt; — задать условия\n"
        "/set_price &lt;id&gt; | &lt;цена&gt; — задать цену\n"
        "/broadcast &lt;id&gt; | &lt;текст&gt; — отправить сообщение в чат сделки\n\n"
        "<i>Админ может управлять любой сделкой через кнопки в карточке сделки.</i>"
    )


@admin_router.message(Command("deals"))
async def cmd_deals(message: Message, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deals = await db.list_active_deals(limit=50)
    if not deals:
        await message.answer("Активных сделок нет.")
        return
    lines = ["<b>Активные сделки:</b>", ""]
    for d in deals:
        gift = html.escape(d.gift_title or "подарок не выбран")
        lines.append(f"• <b>#{d.id}</b> — {html.escape(d.status)} — {gift}")
    await message.answer("\n".join(lines))


@admin_router.message(Command("all_deals"))
async def cmd_all_deals(message: Message, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deals = await db.list_recent_deals(limit=30)
    if not deals:
        await message.answer("Сделок пока нет.")
        return
    lines = ["<b>Последние сделки:</b>", ""]
    for d in deals:
        gift = html.escape(d.gift_title or "подарок не выбран")
        lines.append(f"• <b>#{d.id}</b> — {html.escape(d.status)} — {gift}")
    await message.answer("\n".join(lines))


@admin_router.message(Command("dealinfo"))
async def cmd_dealinfo(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id = _parse_id_arg(command)
    if deal_id is None:
        await message.answer("Использование: <code>/dealinfo 123</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    deal = await refresh_deal_status(db, deal)
    await message.answer(render_deal_card(deal, viewer_is_admin=True), reply_markup=admin_deal_keyboard(deal.id))


@admin_router.message(Command("force_cancel"))
async def cmd_force_cancel(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, reason = _parse_id_and_tail(command)
    if deal_id is None:
        await message.answer("Использование: <code>/force_cancel 123 причина</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return
    deal = await db.mark_cancelled(deal.id, reason=reason or f"Отменено админом {message.from_user.id}") or deal
    await message.answer(f"✅ Сделка #{deal.id} отменена.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("force_confirm"))
async def cmd_force_confirm(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id = _parse_id_arg(command)
    if deal_id is None:
        await message.answer("Использование: <code>/force_confirm 123</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return
    if not deal.terms and not deal.price_text:
        deal = await db.set_terms(deal.id, terms="Подтверждено администратором.") or deal
    deal = await db.set_confirmation(deal.id, role="admin", value=True) or deal
    if deal.status == DEAL_STATUS_AWAITING_TERMS:
        deal = await db.set_deal_status(deal.id, DEAL_STATUS_AWAITING_CONFIRMATION) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Админ-подтверждение для сделки #{deal.id} сохранено.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("set_terms"))
async def cmd_set_terms(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, text = _parse_id_and_tail(command)
    if deal_id is None or not text:
        await message.answer("Использование: <code>/set_terms 123 | условия сделки</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    deal = await db.set_terms(deal.id, terms=text) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Условия для сделки #{deal.id} сохранены.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("set_price"))
async def cmd_set_price(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, text = _parse_id_and_tail(command)
    if deal_id is None or not text:
        await message.answer("Использование: <code>/set_price 123 | 15 TON</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    deal = await db.set_terms(deal.id, price_text=text) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Цена для сделки #{deal.id} сохранена.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, text = _parse_id_and_tail(command)
    if deal_id is None or not text:
        await message.answer("Использование: <code>/broadcast 123 | текст сообщения</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    try:
        safe_text = html.escape(text)
        await bot.send_message(deal.chat_id, f"📢 <b>Сообщение от гаранта по сделке #{deal.id}:</b>\n\n{safe_text}")
        await message.answer("✅ Сообщение отправлено в чат сделки.")
    except Exception as e:
        await message.answer(f"Не удалось отправить сообщение: <code>{html.escape(str(e))}</code>")


def _parse_role_args(command: CommandObject) -> tuple[int | None, str | None]:
    args = (command.args or "").strip()
    if not args:
        return None, None
    parts = args.split()
    if len(parts) < 2:
        return None, None
    try:
        deal_id = int(parts[0].lstrip("#"))
    except ValueError:
        return None, None
    target = parts[1].strip().lstrip("@")
    return deal_id, target


@admin_router.message(Command("set_seller"))
async def cmd_set_seller(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, target = _parse_role_args(command)
    if deal_id is None or not target:
        await message.answer("Использование: <code>/set_seller 123 @username</code> или <code>/set_seller 123 123456789</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return

    user_id = None
    username = None
    if target.isdigit():
        user_id = int(target)
        u = await db.get_user(user_id)
        username = u.username if u else None
    else:
        username = target.lower()
        u = await db.get_user_by_username(username)
        user_id = u.user_id if u else None

    if user_id is None:
        await message.answer(
            "Пользователь не найден в базе бота. Попросите его написать боту /start, "
            "либо назначьте роль кнопкой в чате сделки."
        )
        return
    if deal.buyer_id == user_id:
        await message.answer("Этот пользователь уже назначен покупателем.")
        return

    deal = await db.set_deal_roles(deal.id, seller_id=user_id, seller_username=username) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Продавец для сделки #{deal.id} назначен: <code>{user_id}</code>.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("set_buyer"))
async def cmd_set_buyer(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id, target = _parse_role_args(command)
    if deal_id is None or not target:
        await message.answer("Использование: <code>/set_buyer 123 @username</code> или <code>/set_buyer 123 123456789</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return

    user_id = None
    username = None
    if target.isdigit():
        user_id = int(target)
        u = await db.get_user(user_id)
        username = u.username if u else None
    else:
        username = target.lower()
        u = await db.get_user_by_username(username)
        user_id = u.user_id if u else None

    if user_id is None:
        await message.answer(
            "Пользователь не найден в базе бота. Попросите его написать боту /start, "
            "либо назначьте роль кнопкой в чате сделки."
        )
        return
    if deal.seller_id == user_id:
        await message.answer("Этот пользователь уже назначен продавцом.")
        return

    deal = await db.set_deal_roles(deal.id, buyer_id=user_id, buyer_username=username) or deal
    deal = await refresh_deal_status(db, deal)
    await message.answer(f"✅ Покупатель для сделки #{deal.id} назначен: <code>{user_id}</code>.")
    await _broadcast_deal_update(bot, db, deal)


@admin_router.message(Command("force_transfer"))
async def cmd_force_transfer(message: Message, command: CommandObject, db: Database, config: Config, bot: Bot) -> None:
    if not _is_admin(message, config):
        await message.answer(NOT_ADMIN)
        return
    deal_id = _parse_id_arg(command)
    if deal_id is None:
        await message.answer("Использование: <code>/force_transfer 123</code>")
        return
    deal = await db.get_deal(deal_id)
    if not deal:
        await message.answer("Сделка не найдена.")
        return
    if deal.status in {DEAL_STATUS_COMPLETED, DEAL_STATUS_CANCELLED}:
        await message.answer("Сделка уже завершена/отменена.")
        return
    if not deal.seller_id or not deal.buyer_id or not deal.gift_owned_gift_id:
        await message.answer("В сделке должны быть назначены продавец, покупатель и выбран подарок.")
        return

    conn = await db.get_active_business_connection(deal.seller_id)
    if not conn or not conn.is_enabled:
        await message.answer("У продавца нет активного бизнес-подключения.")
        return
    if not conn.can_transfer_and_upgrade_gifts:
        await message.answer("У бота нет права передачи подарков.")
        return

    # Determine star_count
    star_count = None
    try:
        gifts = await fetch_transferable_unique_gifts(bot, business_connection_id=conn.connection_id)
        for g in gifts:
            if g.owned_gift_id == deal.gift_owned_gift_id:
                star_count = g.transfer_star_count
                if not g.can_transfer_now:
                    await message.answer("Подарок сейчас недоступен для передачи (возможно, заблокирован по времени).")
                    return
                break
    except Exception as e:
        logger.warning("Could not prefetch gift info for deal %s: %s", deal.id, e)

    if star_count and star_count > 0 and not conn.can_transfer_stars:
        await message.answer(
            f"Передача подарка стоит {star_count}⭐, но у бота нет права «Передача звёзд». "
            f"Попросите продавца выдать это право."
        )
        return

    await message.answer(f"⏳ Запускаю передачу подарка по сделке #{deal.id}...")

    try:
        await transfer_unique_gift(
            bot,
            business_connection_id=conn.connection_id,
            owned_gift_id=deal.gift_owned_gift_id,
            new_owner_chat_id=deal.buyer_id,
            star_count=star_count,
        )
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        logger.exception("Force transfer failed for deal %s", deal.id)
        deal = await db.mark_failed(deal.id, error=err) or deal
        await message.answer(f"⚠️ Ошибка передачи: <code>{html.escape(err[:1000])}</code>")
        await _broadcast_deal_update(bot, db, deal)
        return

    deal = await db.mark_completed(deal.id) or deal
    await message.answer(f"🎉 Подарок по сделке #{deal.id} передан.")
    await _broadcast_deal_update(bot, db, deal)

    for uid, text in [
        (deal.seller_id, f"🎉 Подарок по сделке #{deal.id} был передан покупателю. Сделка завершена."),
        (deal.buyer_id, f"🎉 Вам передали подарок по сделке #{deal.id}! Сделка завершена."),
    ]:
        if not uid:
            continue
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass


# =========================
# Handlers: business connection
# =========================

business_router = Router(name="business")


def _rights_flags(bc: BusinessConnection) -> dict[str, bool]:
    rights = getattr(bc, "rights", None)
    def _get(name: str) -> bool:
        if rights is None:
            return False
        return bool(getattr(rights, name, False))

    # Some API versions may use slightly different names; be permissive.
    can_view = _get("can_view_gifts_and_stars")
    can_transfer_gifts = _get("can_transfer_and_upgrade_gifts") or _get("can_transfer_gifts")
    can_transfer_stars = _get("can_transfer_stars")
    return {
        "can_view_gifts_and_stars": can_view,
        "can_transfer_and_upgrade_gifts": can_transfer_gifts,
        "can_transfer_stars": can_transfer_stars,
    }


@business_router.business_connection()
async def on_business_connection(
    business_connection: BusinessConnection,
    bot: Bot,
    db: Database,
    config: Config,
) -> None:
    user = business_connection.user
    flags = _rights_flags(business_connection)
    is_enabled = bool(getattr(business_connection, "is_enabled", True))
    connection_id = business_connection.id

    raw = {}
    try:
        if hasattr(business_connection, "model_dump"):
            raw = business_connection.model_dump(mode="json", exclude_none=True)  # type: ignore[attr-defined]
    except Exception:
        raw = {"id": connection_id, "user_id": user.id}

    await db.upsert_business_connection(
        user_id=user.id,
        connection_id=connection_id,
        can_view_gifts_and_stars=flags["can_view_gifts_and_stars"],
        can_transfer_and_upgrade_gifts=flags["can_transfer_and_upgrade_gifts"],
        can_transfer_stars=flags["can_transfer_stars"],
        is_enabled=is_enabled,
        raw=raw,
    )

    logger.info(
        "Business connection update: user=%s conn=%s enabled=%s flags=%s",
        user.id,
        connection_id,
        is_enabled,
        flags,
    )

    # Notify the user in DM about connection status.
    try:
        if not is_enabled:
            await bot.send_message(
                user.id,
                "🔌 Бизнес-подключение бота отключено. Если это было случайно — подключите бота снова.",
            )
        else:
            missing: list[str] = []
            if not flags["can_view_gifts_and_stars"]:
                missing.append("Просмотр подарков и звёзд")
            if not flags["can_transfer_and_upgrade_gifts"]:
                missing.append("Передача/улучшение подарков")
            if missing:
                await bot.send_message(
                    user.id,
                    "🔌 Бизнес-подключение получено, но не хватает прав:\n"
                    + "\n".join(f"• {m}" for m in missing)
                    + "\n\nЗайдите в настройки бизнес-бота и выдайте недостающие права.",
                )
            else:
                await bot.send_message(
                    user.id,
                    "✅ Бизнес-подключение активно! Права на просмотр и передачу подарков получены.\n"
                    "Теперь вернитесь в чат сделки и нажмите «Проверить подключение» / «Выбрать подарок».",
                )
    except Exception as e:
        logger.warning("Failed to notify user %s about business connection: %s", user.id, e)

    # If this user is a seller in active deals waiting for connection, refresh them.
    try:
        deals = await db.list_deals_for_user(user.id, limit=50)
    except Exception:
        deals = []

    for deal in deals:
        if deal.seller_id != user.id:
            continue
        if deal.status not in {DEAL_STATUS_PENDING_ROLES, DEAL_STATUS_AWAITING_CONNECTION, DEAL_STATUS_AWAITING_GIFT}:
            continue
        updated = await refresh_deal_status(db, deal)
        # Update deal card messages if we have them
        try:
            await _update_deal_cards(bot, db, updated, config)
        except Exception as e:
            logger.debug("Failed to update deal card for deal %s: %s", deal.id, e)


async def _update_deal_cards(bot: Bot, db: Database, deal, config: Config) -> None:
    messages = await db.get_deal_messages(deal.id)
    for chat_id, message_id, kind in messages:
        if kind != "card":
            continue
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=render_deal_card(deal),
                reply_markup=deal_card_keyboard(deal),
            )
        except Exception:
            # Message may be too old / unchanged / deleted
            continue


# =========================
# Main
# =========================


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    config = Config.load()
    db = Database(config.db_path)
    await db.connect()

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    dp = Dispatcher()
    dp.update.middleware(ContextMiddleware(db=db, config=config))

    # Order matters: admin commands should be checked before generic ones where overlaps exist.
    dp.include_router(admin_router)
    dp.include_router(common_router)
    dp.include_router(deals_router)
    dp.include_router(business_router)

    me = await bot.get_me()
    logger.info("Bot started as @%s (id=%s)", me.username, me.id)
    if config.admin_usernames:
        logger.info("Admin usernames: %s", ", ".join(sorted(config.admin_usernames)))
    else:
        logger.warning("ADMIN_USERNAMES is empty. No admin will be recognized by username.")
    if config.admin_ids:
        logger.info("Admin IDs: %s", ", ".join(str(x) for x in sorted(config.admin_ids)))

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
