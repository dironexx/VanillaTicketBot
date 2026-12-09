import asyncio
import logging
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


def choose_staff_rotation(
    moderators: list[discord.Member], helpers: list[discord.Member], open_counts: dict[int, int], history: dict,
) -> tuple[discord.Member | None, discord.Member | None]:
    """Балансирует первичные назначения по ролям и чередует сопоставимые пары."""
    mod_counts = history.get('mod', {})
    helper_counts = history.get('helper', {})
    duty = history.get('duty', {})
    moderators = [member for member in moderators if duty.get(str(member.id)) != 'pause']
    helpers = [member for member in helpers if duty.get(str(member.id)) != 'pause']
    last_pairs = {tuple(pair): index for index, pair in enumerate(history.get('recent', []))}

    def rank(pair: tuple[discord.Member | None, discord.Member | None]) -> tuple:
        mod, helper = pair
        ids = (mod.id if mod else 0, helper.id if helper else 0)
        assignments = (mod_counts.get(str(ids[0]), 0), helper_counts.get(str(ids[1]), 0))
        on_duty = sum(duty.get(str(member_id)) == 'active' for member_id in ids)
        active = sum(open_counts.get(member_id, 0) for member_id in ids)
        return (-on_duty, sum(assignments), last_pairs.get(ids, -1), active, assignments, ids)

    pairs = ((mod, helper) for mod in moderators for helper in helpers if mod.id != helper.id)
    best = min(pairs, key=rank, default=None)
    if best is not None:
        return best
    if moderators:
        return min(((mod, None) for mod in moderators), key=rank)
    if helpers:
        return min(((None, helper) for helper in helpers), key=rank)
    return None, None


def record_staff_rotation(history: dict, mod: discord.Member | None, helper: discord.Member | None) -> None:
    for role, member in (('mod', mod), ('helper', helper)):
        if member is not None:
            counts = history.setdefault(role, {})
            key = str(member.id)
            counts[key] = counts.get(key, 0) + 1
    pair = [mod.id if mod else 0, helper.id if helper else 0]
    history['recent'] = (history.get('recent', []) + [pair])[-25:]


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
