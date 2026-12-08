import asyncio
import logging
import random
import sqlite3
from typing import Any, Callable, Optional, TypeVar

import discord
from discord.ext import commands

from database import DatabaseManager


logger = logging.getLogger("VanillaBot.Tickets")
T = TypeVar("T")
TicketChannel = discord.TextChannel | discord.Thread


def is_sqlite_busy(err: BaseException) -> bool:
    if not isinstance(err, sqlite3.OperationalError):
        return False
    msg = str(err).lower()
    return "locked" in msg or "busy" in msg


async def async_db_call(func: Callable[..., T], *args: Any, retries: int = 3, delay: float = 0.04, **kwargs: Any) -> T:
    attempt = 0
    while True:
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except sqlite3.OperationalError as err:
            if not is_sqlite_busy(err) or attempt >= retries:
                raise
            attempt += 1
            await asyncio.sleep(delay * attempt)


async def resolve_ticket_channel(
    channel_id: int,
    *,
    bot: Optional[commands.Bot] = None,
    guild: Optional[discord.Guild] = None,
) -> Optional[TicketChannel]:
    channel = guild.get_channel_or_thread(channel_id) if guild is not None else None
    if channel is None and bot is not None:
        channel = bot.get_channel(channel_id)
    if channel is None:
        source = bot if bot is not None else guild
        if source is not None:
            channel = await source.fetch_channel(channel_id)
    return channel if isinstance(channel, (discord.TextChannel, discord.Thread)) else None


def choose_topic_assignee(role: discord.Role | None, author_id: int, open_counts: dict[int, int]) -> discord.Member | None:
    candidates = [member for member in role.members if not member.bot and member.id != author_id] if role else []
    load = min((open_counts.get(member.id, 0) for member in candidates), default=0)
    least_loaded = [member for member in candidates if open_counts.get(member.id, 0) == load]
    return random.choice(least_loaded) if least_loaded else None


async def finalize_ticket_close(
    db: DatabaseManager, channel: TicketChannel, *, mode: str, actor: str, reason: str,
    transcript: str | None, already_deleted: bool,
) -> str | None:
    if transcript:
        try:
            await async_db_call(db.save_ticket_transcript, channel.id, transcript)
        except sqlite3.Error as err:
            logger.error("Не удалось записать путь к транскрипту тикета %s: %s", channel.id, err)
            return "Не удалось записать транскрипт в историю. Обращение осталось открытым."

    if not already_deleted:
        audit_reason = f"Тикет закрыт: {actor} ({reason})"
        try:
            if isinstance(channel, discord.Thread) and mode != "delete":
                try:
                    await channel.edit(archived=True, locked=True, reason=audit_reason)
                except discord.NotFound:
                    pass
                except discord.HTTPException as err:
                    logger.warning("Не удалось заархивировать ветку %s, пробуем удалить: %s", channel.id, err)
                    await channel.delete(reason=audit_reason)
            else:
                await channel.delete(reason=audit_reason)
        except discord.NotFound:
            pass
        except discord.HTTPException as err:
            logger.error("Не удалось закрыть тикет %s в Discord: %s", channel.id, err)
            return "Не удалось закрыть обращение в Discord. Его запись осталась активной; попробуйте позже."

    try:
        await async_db_call(db.close_ticket, channel.id, actor, reason, transcript)
    except sqlite3.Error as err:
        logger.error("Не удалось завершить закрытие тикета %s в БД: %s", channel.id, err)
        return "Канал закрыт, но обновить историю не удалось. Запись будет проверена фоновой задачей."
    return None
