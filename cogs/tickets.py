import asyncio
import json
import logging
import os
import random
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

import discord
from discord import ui, app_commands
from discord.ext import commands, tasks

from config import Config
from cogs.ticket_diagnostics import alert_ticket_issue
from cogs.ticket_lifecycle import (
    TicketChannel, async_db_call as _async_db_call, choose_staff_rotation, finalize_ticket_close, record_staff_rotation,
    is_sqlite_busy as _is_sqlite_busy, resolve_ticket_channel as _resolve_ticket_channel,
)
from database import DatabaseManager, MSK, get_msk_now
from design import AG, Colors

logger = logging.getLogger("VanillaBot.Tickets")

T = TypeVar("T")

SPEC_ROLE_NAMES = ("спек", "спектатор", "spectator", "наблюдатель", "спек тикеты", "тикет спек")


def _db_call(func: Callable[..., T], *args: Any, retries: int = 3, delay: float = 0.04, **kwargs: Any) -> T:
    """Синхронный вызов БД с коротким backoff при конкурентной блокировке SQLite WAL."""
    attempt = 0
    while True:
        try:
            return func(*args, **kwargs)
        except sqlite3.OperationalError as err:
            if not _is_sqlite_busy(err) or attempt >= retries:
                raise
            attempt += 1
            time.sleep(delay * attempt)


async def _safe_defer(interaction: discord.Interaction, *, ephemeral: bool = True) -> bool:
    """Безопасный defer интеракции с защитой от повторных кликов и таймаутов."""
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer(ephemeral=ephemeral)
        return True
    except discord.InteractionResponded:
        return True
    except (discord.NotFound, discord.HTTPException) as err:
        logger.debug("Не удалось выполнить defer интеракции %s: %s", interaction.id, err)
        return False


async def _safe_send_interaction(
    interaction: discord.Interaction,
    content: Optional[str] = None,
    *,
    embed: Optional[discord.Embed] = None,
    view: Optional[ui.View] = None,
    ephemeral: bool = True,
) -> bool:
    """Универсальная отправка ответа на интеракцию (response -> followup) без Unhandled Exceptions."""
    kwargs: dict[str, Any] = {"ephemeral": ephemeral}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view

    if not interaction.response.is_done():
        try:
            await interaction.response.send_message(**kwargs)
            return True
        except discord.InteractionResponded:
            pass
        except (discord.NotFound, discord.HTTPException) as err:
            logger.debug("Ошибка первичного ответа на интеракцию %s: %s", interaction.id, err)
            return False

    try:
        await interaction.followup.send(**kwargs)
        return True
    except (discord.NotFound, discord.HTTPException) as err:
        logger.debug("Ошибка followup-ответа на интеракцию %s: %s", interaction.id, err)
        return False


async def _safe_send_modal(interaction: discord.Interaction, modal: ui.Modal) -> bool:
    """Безопасный вызов модального окна с защитой от double-click."""
    if interaction.response.is_done():
        return False
    try:
        await interaction.response.send_modal(modal)
        return True
    except (discord.InteractionResponded, discord.NotFound, discord.HTTPException) as err:
        logger.debug("Не удалось открыть модальное окно для интеракции %s: %s", interaction.id, err)
        return False


def get_spec_role(guild: Optional[discord.Guild], db: Optional[DatabaseManager] = None) -> Optional[discord.Role]:
    """Возвращает роль спека (наблюдателя тикетов): Config -> база данных -> поиск по имени."""
    if not guild:
        return None

    # 1. Явно заданная роль в Config (1563526341742297158)
    if Config.SPEC_ROLE_ID:
        r = guild.get_role(Config.SPEC_ROLE_ID)
        if r:
            return r

    # 2. По сохраненному ID в базе данных
    if db:
        try:
            saved = _db_call(db.get_setting, "spec_role_id")
        except sqlite3.Error as err:
            logger.warning("Ошибка чтения spec_role_id из БД: %s", err)
            saved = None
        if saved and saved.isdigit() and int(saved) != 0:
            r = guild.get_role(int(saved))
            if r:
                return r

    # 3. Поиск по имени среди существующих ролей
    for role in guild.roles:
        if role.name.strip().lower() in SPEC_ROLE_NAMES:
            return role

    return None


async def get_or_create_spec_role(guild: Optional[discord.Guild], db: Optional[DatabaseManager] = None) -> Optional[discord.Role]:
    """Находит или автоматически создает роль 'Спек' для доступа к тикетам"""
    if not guild:
        return None

    role = await asyncio.to_thread(get_spec_role, guild, db)
    if role:
        if db:
            await _async_db_call(db.set_setting, "spec_role_id", str(role.id))
        Config.SPEC_ROLE_ID = role.id
        return role

    if guild.me and guild.me.guild_permissions.manage_roles:
        try:
            role = await guild.create_role(
                name="Спек",
                color=discord.Color.from_rgb(0, 180, 216),
                mentionable=False,
                reason="Создание роли спека для доступа к тикетам",
            )
            logger.info("Создана роль спека: '%s' (%s)", role.name, role.id)
            if db:
                await _async_db_call(db.set_setting, "spec_role_id", str(role.id))
            Config.SPEC_ROLE_ID = role.id
            return role
        except discord.Forbidden:
            logger.error("Недостаточно прав (Forbidden) для создания роли 'Спек'")
        except Exception as e:
            logger.error(f"Ошибка при создании роли 'Спек': {e}")

    return None


async def sync_spec_role_to_tickets(guild: Optional[discord.Guild], spec_role: Optional[discord.Role], db: DatabaseManager):
    """Синхронизирует права роли спека во всех активных тикетах и категории тикетов"""
    if not guild or not spec_role or not guild.me.guild_permissions.manage_channels:
        return

    # 1. Права на категории тикетов
    cat_id = Config.TICKETS_CATEGORY_ID
    try:
        saved_cat = await _async_db_call(db.get_setting, "tickets_category_id")
        if saved_cat and str(saved_cat).isdigit():
            cat_id = int(saved_cat)
    except Exception:
        pass
    if cat_id:
        category = guild.get_channel(cat_id)
        if category and isinstance(category, discord.CategoryChannel):
            try:
                current_ow = category.overwrites_for(spec_role)
                if current_ow.view_channel is not True:
                    await category.set_permissions(
                        spec_role,
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                        reason="Выдача доступа роли Спек к категории тикетов",
                    )
            except Exception as e:
                logger.error(f"Ошибка настройки категории тикетов для спека: {e}")

    # 2. Права во всех активных тикет-каналах
    active_tickets = await _async_db_call(db.get_all_active_tickets)
    
    # Ограничиваем конкурентность для избежания рейтов
    sem = asyncio.Semaphore(5)

    async def _set_perm(ch):
        async with sem:
            try:
                current_ow = ch.overwrites_for(spec_role)
                if current_ow.view_channel is not True or current_ow.send_messages is not True:
                    await ch.set_permissions(
                        spec_role,
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                        reason="Выдача доступа роли Спек к активному тикету",
                    )
            except Exception as e:
                logger.error(f"Ошибка настройки канала тикета {ch.name} для спека: {e}")

    tasks = []
    for row in active_tickets:
        ch_id = row[0]
        channel = guild.get_channel(ch_id)
        if channel and isinstance(channel, discord.TextChannel):
            tasks.append(_set_perm(channel))

    if tasks:
        await asyncio.gather(*tasks)


_THREAD_MEMBERSHIP_NOTICES = (discord.MessageType.recipient_add, discord.MessageType.recipient_remove)


def get_ticket_ping_role_ids(db: DatabaseManager, topic_key: Optional[str] = None) -> list[int]:
    """Дополнительные роли, которые пингуются в тикетах (по теме или общие).

    Приоритет: настройка конкретной темы в БД -> общая настройка в БД -> Config.TICKET_PING_ROLE_ID.
    Пустая строка в БД отключает дополнительные пинги ролей.
    """
    if topic_key:
        try:
            topic_saved = db.get_setting(f"ticket_ping_role_ids:{topic_key}")
        except Exception:
            topic_saved = None
        if topic_saved is not None:
            return [int(x) for x in str(topic_saved).split(",") if x.strip().isdigit()]

    try:
        saved = db.get_setting("ticket_ping_role_ids")
    except Exception:
        saved = None
    if saved is not None:
        return [int(x) for x in str(saved).split(",") if x.strip().isdigit()]
    if getattr(Config, "TICKET_PING_ROLE_ID", 0):
        return [int(Config.TICKET_PING_ROLE_ID)]
    return []


async def _send_ticket_ping(channel, guild, db, topic_key, invited, *, text="", include_owner=False):
    topic_roles = await _async_db_call(get_ticket_ping_role_ids, db, topic_key)
    role_ids = dict.fromkeys((Config.TICKET_SUPERVISOR_ROLE_ID, *topic_roles) if include_owner else topic_roles)
    roles = []
    for role_id in role_ids:
        role = guild.get_role(role_id) if role_id else None
        if role is not None and not role.is_default():
            roles.append(role)
    mentions = [f"<@{member.id}>" for member in invited] + [role.mention for role in roles]
    if not mentions and not text:
        return
    content = "\n".join(filter(None, (" ".join(mentions), text)))
    await channel.send(
        content,
        allowed_mentions=discord.AllowedMentions(users=invited, roles=roles, everyone=False, replied_user=False),
    )


async def _ticket_topic_for_ping(db, guild_id, channel_id, topic_label):
    saved = await _async_db_call(db.get_setting, f"ticket_topic:{channel_id}")
    if isinstance(saved, str) and saved:
        return saved

    # Тикеты, открытые до сохранения кода темы, хранят только её название.
    label = (topic_label or "").casefold()
    if not label:
        return None
    raw = await _async_db_call(db.get_setting, _topics_key(guild_id))
    topics = _topic_menu(raw)
    matches = set()
    for definition in (TICKET_TOPICS, topics):
        for key, meta in definition.items():
            name = meta["label"].casefold()
            if label == name or label.startswith(name + " ("):
                matches.add(key)
    return matches.pop() if len(matches) == 1 else None


def is_mod_or_admin(interaction_or_ctx) -> bool:
    user = (
        interaction_or_ctx.user
        if hasattr(interaction_or_ctx, "user")
        else interaction_or_ctx.author
    )
    if not isinstance(user, discord.Member):
        return False
    guild = interaction_or_ctx.guild
    if user.guild_permissions.administrator or (guild and user.id == guild.owner_id):
        return True
    user_role_ids = {r.id for r in user.roles}
    if any(mod_role in user_role_ids for mod_role in Config.MOD_ROLE_IDS):
        return True
    if Config.SPEC_ROLE_ID and Config.SPEC_ROLE_ID in user_role_ids:
        return True
    for r in user.roles:
        if r.name.strip().lower() in SPEC_ROLE_NAMES:
            return True
    return False


def can_manage_ticket(ctx: commands.Context, db: DatabaseManager) -> bool:
    """Может ли пользователь управлять данным тикетом (модератор или автор тикета)"""
    if is_mod_or_admin(ctx):
        return True
    ticket_author_id = db.get_ticket_user_id(ctx.channel.id)
    return ticket_author_id is not None and ctx.author.id == ticket_author_id


async def save_transcript_to_file(channel: TicketChannel) -> str:
    directory = Path(Config.TRANSCRIPTS_DIR)
    filename = directory / f"ticket-{channel.id}.txt"
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)

    header = (
        "==================================================\n"
        f" ТРАНСКРИПТ ОБРАЩЕНИЯ: #{channel.name}\n"
        f" Сервер: {channel.guild.name}\n"
        f" Дата закрытия: {get_msk_now().strftime('%d.%m.%Y %H:%M:%S')} (МСК)\n"
        "==================================================\n\n"
    )
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
    tmp_path = Path(output.name)
    try:
        with output:
            await asyncio.to_thread(output.write, header)
            lines: list[str] = []
            wrote_batch = False
            async for msg in channel.history(limit=None, oldest_first=True):
                if getattr(msg, "type", None) in _THREAD_MEMBERSHIP_NOTICES:
                    continue
                msg_time = msg.created_at.astimezone(MSK).strftime("%d.%m %H:%M:%S")
                if msg.author.bot and msg.embeds:
                    for emb in msg.embeds:
                        title = f" [{emb.title}]" if emb.title else ""
                        lines.append(f"[{msg_time}] [СИСТЕМА/БОТ]{title}: {emb.description or ''}")
                elif msg.author.bot:
                    if msg.clean_content:
                        lines.append(f"[{msg_time}] [БОТ] {msg.author.name}: {msg.clean_content}")
                else:
                    content = msg.clean_content or ""
                    if msg.attachments:
                        att_urls = " ".join(a.url for a in msg.attachments)
                        content = f"{content} [Вложения: {att_urls}]".strip()
                    if content:
                        lines.append(f"[{msg_time}] {msg.author.name} ({msg.author.id}): {content}")

                if len(lines) >= 64:
                    await asyncio.to_thread(output.write, "\n".join(lines) + "\n")
                    lines.clear()
                    wrote_batch = True

            if not lines and not wrote_batch:
                lines.append("[В диалоге не было сообщений]")
            if lines:
                await asyncio.to_thread(output.write, "\n".join(lines) + "\n")
            await asyncio.to_thread(output.flush)
        await asyncio.to_thread(os.replace, tmp_path, filename)
    finally:
        try:
            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
        except OSError as err:
            logger.warning("Не удалось убрать временный файл транскрипта %s: %s", channel.id, err)
    return str(filename)


def format_transcript_inline(transcript_path: str, max_chars: int = 3400) -> tuple[str, bool]:
    """Читает транскрипт и возвращает компактный текст переписки для отображения прямо в Embed без .txt."""
    if not transcript_path or max_chars <= 0:
        return "", False
    parts: list[str] = []
    remaining = max_chars
    try:
        with open(transcript_path, "r", encoding="utf-8") as f:
            for _ in range(5):
                next(f, None)
            for line in f:
                line = line.rstrip("\r\n")
                if not line.strip():
                    continue
                line = re.sub(r"\s+\(\d{15,22}\):", ":", line).replace("```", "'''")
                if parts:
                    line = "\n" + line
                parts.append(line[:remaining])
                if len(line) > remaining:
                    suffix = "\n... (полная версия в .txt ниже)"[:max_chars]
                    preview = "".join(parts)[:max_chars - len(suffix)].rstrip()
                    return preview + suffix, True
                remaining -= len(line)
    except (OSError, UnicodeError):
        return "", False
    return "".join(parts), False


# --- КАРТОЧКА НАРУШИТЕЛЯ (SUSPECT SUMMARY ДЛЯ ПЕРСОНАЛА) ---
def build_suspect_embed(bot: commands.Bot, db: DatabaseManager, suspect_nick: str) -> discord.Embed:
    summary = _db_call(db.get_suspect_summary, suspect_nick)
    player = summary["player_name"]
    alts = summary.get("alts", [])
    ips = summary.get("ips", [])
    alerts = summary.get("alerts", [])

    bridge_cog = bot.get_cog("Мост Minecraft")
    is_online = False
    if bridge_cog and hasattr(bridge_cog, "mc_players"):
        is_online = any(p.lower() == player.lower() for p in bridge_cog.mc_players)

    status_str = "В сети" if is_online else "Оффлайн"
    embed = AG.embed(
        title=f"Досье игрока • {player}",
        footer="Vanilla Land • Безопасность",
    )
    embed.add_field(name="Статус", value=status_str, inline=True)

    if ips:
        masked_ips = [f"`{ip[:ip.rfind('.')] + '.***' if '.' in ip else ip}`" for ip in ips[:3]]
        embed.add_field(name="Известные IP", value=", ".join(masked_ips), inline=True)
    else:
        embed.add_field(name="Известные IP", value="*Нет записей*", inline=True)

    if alts:
        alt_names = [f"• `{a['player_name']}` ({a['last_seen']})" for a in alts[:6]]
        embed.add_field(name=f"Обнаруженные твинки ({len(alts)})", value="\n".join(alt_names), inline=False)
    else:
        embed.add_field(name="Связанные аккаунты", value="*Твинков по IP не обнаружено*", inline=False)

    if alerts:
        alert_lines = [f"• Забаненный твинк `{al['banned_nick']}`: {al['reason']}" for al in alerts[:3]]
        embed.add_field(name="Алерты безопасности", value="\n".join(alert_lines), inline=False)

    try:
        from cogs.bridge_views import get_skin_avatar_url

        avatar_url = get_skin_avatar_url(player, None, db)
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)
    except Exception:
        pass

    return embed


_CLOSING_CHANNELS: set[int] = set()


async def get_ticket_log_channel(
    bot: commands.Bot,
    db: Optional[DatabaseManager],
) -> Optional[discord.TextChannel]:
    """Возвращает канал логов тикетов (по умолчанию Config.TICKET_LOG_CHANNEL_ID = 1578702145996456026)."""
    candidates: list[int] = []
    if db is not None:
        try:
            saved_tlog = await _async_db_call(db.get_setting, "ticket_log_channel_id")
            if saved_tlog and str(saved_tlog).strip().isdigit() and int(saved_tlog) > 0:
                candidates.append(int(saved_tlog))
        except Exception:
            pass
    if getattr(Config, "TICKET_LOG_CHANNEL_ID", 0):
        candidates.append(int(Config.TICKET_LOG_CHANNEL_ID))
    if db is not None:
        try:
            saved_log = await _async_db_call(db.get_setting, "log_channel_id")
            if saved_log and str(saved_log).strip().isdigit() and int(saved_log) > 0:
                candidates.append(int(saved_log))
        except Exception:
            pass
    if getattr(Config, "LOG_CHANNEL_ID", 0):
        candidates.append(int(Config.LOG_CHANNEL_ID))

    seen: set[int] = set()
    for cid in candidates:
        if cid in seen:
            continue
        seen.add(cid)
        ch = bot.get_channel(cid)
        if ch is None:
            try:
                ch = await bot.fetch_channel(cid)
            except Exception:
                ch = None
        if isinstance(ch, discord.TextChannel):
            return ch
    return None


async def send_ticket_log(
    bot: commands.Bot,
    db: Optional[DatabaseManager],
    *,
    title: str,
    description: Optional[str] = None,
    color: int = Colors.DARK,
    fields: Optional[list[tuple[str, str, bool]]] = None,
    thumbnail_url: Optional[str] = None,
    guild: Optional[discord.Guild] = None,
    extra_embeds: Optional[list[discord.Embed]] = None,
    file_path: Optional[str] = None,
):
    """Отправляет аккуратно оформленный лог события тикета в канал логов тикетов."""
    log_ch = await get_ticket_log_channel(bot, db)
    if not log_ch:
        return

    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    guild_icon = guild.icon.url if guild and guild.icon else None
    if guild_icon:
        embed.set_author(name="Vanilla Land • Логи тикетов", icon_url=guild_icon)
    else:
        embed.set_author(name="Vanilla Land • Логи тикетов")
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    for name, val, inline in fields or []:
        safe_val = str(val or "—")[:1024]
        embed.add_field(name=str(name)[:256], value=safe_val, inline=inline)
    embed.set_footer(text="Vanilla Land • Система обращений", icon_url=guild_icon)

    embeds_to_send = [embed] + (extra_embeds or [])
    try:
        if file_path and await asyncio.to_thread(os.path.exists, file_path):
            await log_ch.send(embeds=embeds_to_send, file=discord.File(file_path))
        else:
            await log_ch.send(embeds=embeds_to_send)
    except Exception as log_err:
        logger.warning("Не удалось отправить лог тикета в канал %s: %s", log_ch.id, log_err)


async def close_ticket_process(
    bot: commands.Bot,
    db: DatabaseManager,
    channel: TicketChannel,
    closed_by_name: str,
    reason: str = "Не указана",
) -> Optional[str]:
    """Закрывает тикет; при сбое возвращает причину для вызвавшего обработчика."""
    if channel.id in _CLOSING_CHANNELS:
        return "Обращение уже закрывается."
    _CLOSING_CHANNELS.add(channel.id)
    try:
        user_id = await _async_db_call(db.get_ticket_user_id, channel.id)
        if user_id is None:
            return "Это обращение уже не активно."
        if user_id in _CREATING_TICKETS:
            return "Обращение ещё создаётся. Попробуйте закрыть его позже."

        meta = await _async_db_call(db.get_ticket_meta, channel.id)
        close_mode = await get_ticket_close_mode(db)

        saved_file: Optional[str] = None
        channel_already_deleted = False
        try:
            saved_file = await save_transcript_to_file(channel)
        except discord.NotFound:
            channel_already_deleted = True
            logger.info("Канал тикета %s (%s) уже удален до сохранения транскрипта.", channel.name, channel.id)
        except Exception as e:
            logger.error("Ошибка создания txt-транскрипта тикета %s: %s", channel.id, e)
            return "Не удалось сохранить переписку. Обращение осталось открытым; попробуйте закрыть его позже."

        error = await finalize_ticket_close(
            db, channel, mode=close_mode, actor=closed_by_name, reason=reason,
            transcript=saved_file, already_deleted=channel_already_deleted,
        )
        if error:
            return error

        file_exists = bool(saved_file and await asyncio.to_thread(os.path.exists, saved_file))
        inline_text, is_truncated = (
            await asyncio.to_thread(format_transcript_inline, saved_file)
            if file_exists and saved_file
            else ("", False)
        )
        transcript_embed = (
            discord.Embed(
                title=f"Переписка • #{channel.name}",
                description=f"```text\n{inline_text}\n```",
                color=Colors.DARK,
            )
            if inline_text
            else None
        )

        if user_id:
            try:
                user = bot.get_user(user_id) or await bot.fetch_user(user_id)
                if user:
                    guild_icon = channel.guild.icon.url if channel.guild and channel.guild.icon else None
                    closed_ts = int(time.time())
                    file_note = (
                        "Переписка приведена ниже."
                        if inline_text
                        else "Переписка недоступна."
                    )
                    embed = discord.Embed(
                        title=f"Обращение закрыто • #{channel.name}",
                        description=(
                            f"Сотрудник **{closed_by_name}** завершил рассмотрение вашего обращения.\n\n"
                            f"{file_note}"
                        ),
                        color=Colors.GREEN,
                        timestamp=datetime.now(timezone.utc),
                    )
                    if guild_icon:
                        embed.set_author(name="Vanilla Land • Служба поддержки", icon_url=guild_icon)
                        embed.set_thumbnail(url=guild_icon)
                    else:
                        embed.set_author(name="Vanilla Land • Служба поддержки")
                    embed.add_field(name="Обращение", value=f"`#{channel.name}`", inline=True)
                    embed.add_field(name="Закрыл", value=f"**{closed_by_name}**", inline=True)
                    embed.add_field(name="Закрыто", value=f"<t:{closed_ts}:f>", inline=True)
                    embed.add_field(name="Причина закрытия", value=f"```{reason}```", inline=False)
                    embed.set_footer(text="Vanilla Land • Если вопрос остался, создайте новое обращение.")
                    embeds_to_send = [embed] + ([transcript_embed] if transcript_embed else [])
                    if is_truncated and file_exists and saved_file:
                        await user.send(embeds=embeds_to_send, file=discord.File(saved_file))
                    else:
                        await user.send(embeds=embeds_to_send)
            except (discord.Forbidden, discord.NotFound):
                logger.info("Не удалось отправить транскрипт в ЛС пользователю %s (закрыты ЛС или покинул сервер).", user_id)
            except Exception as e:
                logger.warning("Ошибка отправки ЛС %s: %s", user_id, e)

        # Обновление live-карточки в канале логов тикетов (без расшифровки переписки)
        is_auto = "авто" in closed_by_name.lower()
        log_ch = await get_ticket_log_channel(bot, db)
        channel_display = f"`#{channel.name}`" if (close_mode == "delete" or not isinstance(channel, discord.Thread)) else channel.mention
        author_member = channel.guild.get_member(user_id) if (user_id and channel.guild) else None
        author_name = (meta.get("user_name") if meta else None) or (author_member.display_name if author_member else "Игрок")

        if log_ch and meta and meta.get("log_message_id"):
            try:
                log_msg = await log_ch.fetch_message(int(meta["log_message_id"]))
                closed_embed = build_ticket_log_embed(
                    guild=channel.guild,
                    ticket_num=meta.get("ticket_num") or 0,
                    topic_label=meta.get("topic") or "Обращение",
                    channel_display=channel_display,
                    author_id=user_id,
                    author_name=author_name,
                    mod_id=meta.get("assigned_mod_id"),
                    spec_id=meta.get("assigned_spec_id"),
                    form_summary=meta.get("form_summary"),
                    status="closed",
                    closed_by=closed_by_name,
                    close_reason=reason or "Не указана",
                    is_auto=is_auto,
                )
                await log_msg.edit(embed=closed_embed, view=None)
            except Exception as edit_err:
                logger.debug("Не удалось обновить карточку лога тикета %s: %s", channel.id, edit_err)
        else:
            author_label = author_member.mention if author_member else f"**{author_name}**"
            log_fields = [
                ("Обращение", f"`#{channel.name}`", True),
                ("Автор", author_label, True),
                ("Закрыл", f"**{closed_by_name}**", True),
                ("Причина закрытия", reason or "Не указана", False),
            ]
            await send_ticket_log(
                bot,
                db,
                title=f"Тикет закрыт • #{channel.name}",
                color=Colors.YELLOW if is_auto else Colors.GREEN,
                fields=log_fields,
                thumbnail_url=author_member.display_avatar.url if author_member else None,
                guild=channel.guild,
            )

        return None
    finally:
        _CLOSING_CHANNELS.discard(channel.id)


class CloseReasonModal(ui.Modal, title="Закрытие обращения"):
    reason_input = ui.TextInput(
        label="Причина закрытия",
        placeholder="Например: Вопрос решен / Помощь оказана",
        default="Вопрос решен",
        max_length=150,
        required=False,
    )

    def __init__(self, db: DatabaseManager):
        super().__init__()
        self.db = db

    async def on_submit(self, interaction: discord.Interaction):
        reason = (self.reason_input.value or "").strip() or "Вопрос решен"
        if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            await _safe_send_interaction(interaction, "Канал обращения не найден.", ephemeral=True)
            return
        if interaction.channel.id in _CLOSING_CHANNELS:
            await _safe_send_interaction(interaction, "Обращение уже закрывается.", ephemeral=True)
            return

        await _safe_send_interaction(interaction, "Закрываем обращение и сохраняем лог переписки...", ephemeral=True)
        error = await close_ticket_process(interaction.client, self.db, interaction.channel, interaction.user.name, reason)
        if error:
            await _safe_send_interaction(interaction, error, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error("Ошибка в модальном окне CloseReasonModal: %s", error, exc_info=error)
        await _safe_send_interaction(interaction, "Не удалось обработать закрытие обращения.", ephemeral=True)


class SuspectCheckModal(ui.Modal, title="Проверка игрока"):
    nick_input = ui.TextInput(
        label="Никнейм игрока",
        placeholder="Введите никнейм для проверки...",
        max_length=32,
        required=True,
    )

    def __init__(self, db: DatabaseManager):
        super().__init__()
        self.db = db

    async def on_submit(self, interaction: discord.Interaction):
        if not is_mod_or_admin(interaction):
            await _safe_send_interaction(interaction, "Эта функция доступна только персоналу.", ephemeral=True)
            return
        nick = (self.nick_input.value or "").strip()
        if not nick:
            await _safe_send_interaction(interaction, "Укажите никнейм игрока.", ephemeral=True)
            return

        await _safe_defer(interaction, ephemeral=True)
        embed = build_suspect_embed(interaction.client, self.db, nick)
        await _safe_send_interaction(interaction, embed=embed, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error("Ошибка в модальном окне SuspectCheckModal: %s", error, exc_info=error)
        await _safe_send_interaction(interaction, "Не удалось сформировать досье игрока.", ephemeral=True)


class InsideTicketView(ui.View):
    def __init__(self, db: DatabaseManager):
        super().__init__(timeout=None)
        self.db = db

    @ui.button(label="Закрыть обращение", style=discord.ButtonStyle.danger, custom_id="persistent_close_btn")
    async def request_close(self, interaction: discord.Interaction, button: ui.Button):
        if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            return await _safe_send_interaction(interaction, "Канал обращения не найден.", ephemeral=True)
        if not is_mod_or_admin(interaction):
            creator_id = await _async_db_call(self.db.get_ticket_user_id, interaction.channel.id)
            if creator_id is None or interaction.user.id != creator_id:
                return await _safe_send_interaction(
                    interaction,
                    "Закрывать обращение может только его создатель или персонал.",
                    ephemeral=True,
                )
        if interaction.channel.id in _CLOSING_CHANNELS:
            await _safe_send_interaction(interaction, "Обращение уже закрывается.", ephemeral=True)
            return
        opened = await _safe_send_modal(interaction, CloseReasonModal(self.db))
        if not opened:
            await _safe_send_interaction(interaction, "Не удалось открыть форму закрытия. Попробуйте снова.", ephemeral=True)

    @ui.button(label="Передать", style=discord.ButtonStyle.secondary, custom_id="persistent_transfer_btn")
    async def transfer_ticket(self, interaction: discord.Interaction, button: ui.Button):
        if not isinstance(interaction.user, discord.Member) or not _can_transfer_ticket(interaction.user, interaction.guild):
            return await _safe_send_interaction(
                interaction,
                "Передавать тикет могут только модераторы и администраторы (спекам передача недоступна).",
                ephemeral=True,
            )
        if not interaction.guild or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            return await _safe_send_interaction(interaction, "Команда доступна только внутри тикета.", ephemeral=True)

        await _safe_defer(interaction, ephemeral=True)
        ok, msg = await transfer_ticket_staff(interaction.client, self.db, interaction.guild, interaction.channel, interaction.user)
        await _safe_send_interaction(interaction, msg, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: ui.Item[Any]) -> None:
        logger.error("Ошибка в InsideTicketView (%s): %s", getattr(item, "custom_id", item), error, exc_info=error)
        await _safe_send_interaction(interaction, "Произошла ошибка при обработке кнопки.", ephemeral=True)


_CREATING_TICKETS: set[int] = set()
_TICKET_CREATE_LOCK = asyncio.Lock()
_STAFF_ASSIGN_LOCK = asyncio.Lock()


TICKET_TOPICS: dict[str, dict[str, Any]] = {
    "help": {
        "label": "Помощь",
        "emoji": "🆘",
        "desc": "Вопросы о сервере, правилах, игровом процессе, технические проблемы и предложения",
        "hints": [
            "Ваш никнейм на сервере",
            "Подробное описание вопроса или предложения",
            "Скриншоты или ссылки (если требуются)",
        ],
    },
    "report": {
        "label": "Жалоба на игрока",
        "emoji": "⚠️",
        "desc": "Сообщи о нарушении правил. Укажи ник игрока, время и приложи доказательства",
        "hints": [
            "Ваш никнейм и никнейм нарушителя",
            "Примерное время и описание ситуации",
            "Скриншоты, видео или координаты (если есть)",
        ],
    },
    "mod_report": {
        "label": "Жалоба на модерацию",
        "emoji": "⚖️",
        "desc": "Обжалование действий сотрудника или сообщение о некорректной работе модерации",
        "hints": [
            "Ваш никнейм и ник сотрудника модерации",
            "Дата, время и суть ситуации или выданного наказания",
            "Скриншоты переписки или другие доказательства",
        ],
    },
    "account": {
        "label": "Аккаунт",
        "emoji": "👤",
        "desc": "Проблемы со входом, привязкой, сменой ника или переносом покупок",
        "hints": [
            "Ваш текущий и прошлый (если менялся) никнейм",
            "В чём именно заключается проблема с аккаунтом",
            "Чек или подтверждение владения (если требуется)",
        ],
    },
    "shop_rent": {
        "label": "Аренда магазина",
        "emoji": "🛒",
        "desc": "Аренда или продление места на рынке. Здесь же можно предложить общественную постройку",
        "hints": [
            "Ваш никнейм на сервере",
            "Номер торговой точки, срок аренды или идея постройки",
            "Координаты или скриншоты (если есть)",
        ],
    },
    "event": {
        "label": "Организация ивента",
        "emoji": "🎪",
        "desc": "Предложи собственный ивент, обсуди его проведение и помощь администрации с подготовкой.",
        "hints": [
            "Ваш никнейм и примерная дата проведения",
            "Идея, правила и формат ивента",
            "Какая помощь требуется от администрации",
        ],
    },
    "tech": {
        "label": "Техническая поддержка",
        "emoji": "🛠️",
        "desc": "Проблемы со входом, клиентом, модами, голосовым чатом и другими неисправностями.",
        "hints": [
            "Ваш никнейм на сервере и версия игры/сборки",
            "Описание ошибки, краша или проблемы с подключением",
            "Логи, скриншот ошибки или код ответа (если есть)",
        ],
    },
}


async def _check_user_can_create_ticket(
    guild: discord.Guild,
    user: discord.Member,
    db: DatabaseManager,
    bot: Optional[commands.Bot] = None,
) -> Optional[str]:
    """Проверяет ЧС и наличие уже открытого тикета (заодно чистит удалённые каналы)."""
    bl_reason = await _async_db_call(db.is_ticket_blacklisted, user.id)
    if bl_reason is not None:
        reason_text = bl_reason or "Не указана"
        return f"Вам заблокирован доступ к созданию обращений.\n**Причина:** {reason_text}"

    if await _async_db_call(db.user_has_open_ticket, user.id):
        active_rows = await _async_db_call(db.get_all_active_tickets)
        for row in active_rows:
            row_ch_id, row_user_id = row[0], row[1]
            if row_user_id != user.id:
                continue
            if row_ch_id in _CLOSING_CHANNELS:
                return "Ваше обращение сейчас закрывается. Попробуйте позже."
            try:
                channel = await _resolve_ticket_channel(row_ch_id, bot=bot, guild=guild)
            except discord.NotFound:
                await _async_db_call(db.delete_ticket, row_ch_id)
                continue
            except (discord.HTTPException, discord.InvalidData) as err:
                logger.warning("Не удалось проверить активное обращение %s: %s", row_ch_id, err)
                return "Не удалось проверить ваше активное обращение. Попробуйте позже."
            if isinstance(channel, discord.Thread) and channel.archived and channel.locked:
                await _async_db_call(db.delete_ticket, row_ch_id)
                continue
            if channel is not None and channel.guild.id == guild.id:
                return f"У вас уже есть активное обращение: {channel.mention}."
            return "У вас уже есть активное обращение. Если оно недоступно, обратитесь к персоналу."

    return None


TOPIC_SHORT_NAMES: dict[str, str] = {
    "help": "помощь",
    "report": "жалоба",
    "mod_report": "модерация",
    "account": "аккаунт",
    "shop_rent": "магазин",
    "event": "ивент",
    "tech": "техподдержка",
}


async def get_ticket_close_mode(db: Optional[DatabaseManager]) -> str:
    """Режим закрытия веток тикетов: 'archive' (архивация+блокировка) или 'delete' (удаление)."""
    if db is None:
        return "archive"
    try:
        val = await _async_db_call(db.get_setting, "ticket_close_mode")
        if val and str(val).strip().lower() in ("archive", "delete"):
            return str(val).strip().lower()
    except Exception:
        pass
    return "archive"


def build_ticket_log_embed(
    *,
    guild: Optional[discord.Guild],
    ticket_num: int,
    topic_label: str,
    channel_display: str,
    author_id: Optional[int],
    author_name: Optional[str] = None,
    mod_id: Optional[int],
    spec_id: Optional[int],
    form_summary: Optional[str] = None,
    status: str = "open",
    closed_by: Optional[str] = None,
    close_reason: Optional[str] = None,
    is_auto: bool = False,
) -> discord.Embed:
    """Строит аккуратную mobile-friendly live-карточку тикета без пингов и лишнего текста."""
    is_closed = status == "closed"
    num_str = f"#{ticket_num:03d}" if ticket_num else "Обращение"
    if is_closed:
        color = Colors.YELLOW if is_auto else Colors.GREEN
        title = f"Тикет {num_str} • Закрыт"
    else:
        color = Colors.DARK
        title = f"Тикет {num_str} • Открыт"

    embed = discord.Embed(
        title=title,
        description=f"**Ветка:** {channel_display}\n**Тема:** {topic_label or 'Обращение'}",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    guild_icon = guild.icon.url if guild and guild.icon else None
    if guild_icon:
        embed.set_author(name="Vanilla Land • Логи тикетов", icon_url=guild_icon)
    else:
        embed.set_author(name="Vanilla Land • Логи тикетов")

    author_member = guild.get_member(author_id) if (author_id and guild) else None
    if author_member:
        embed.set_thumbnail(url=author_member.display_avatar.url)
        author_text = f"`@{author_member.name}`"
    elif author_name:
        author_text = f"`@{author_name}`"
    else:
        author_text = "*Неизвестен*"

    def _staff_username(uid: Optional[int]) -> Optional[str]:
        if not uid:
            return None
        m = guild.get_member(uid) if guild else None
        return f"`@{m.name}`" if m else None

    staff_parts = [p for p in (_staff_username(mod_id), _staff_username(spec_id)) if p]
    staff_text = " • ".join(staff_parts) if staff_parts else "Не назначены"

    embed.add_field(name="Автор", value=author_text, inline=True)
    embed.add_field(name="Ответственные", value=staff_text, inline=True)

    if is_closed:
        closed_val = f"**{closed_by}**" if is_auto else f"`@{closed_by or 'Персонал'}`"
        embed.add_field(name="Закрыл", value=closed_val, inline=True)
        embed.add_field(name="Причина", value=(close_reason or "Не указана")[:1024], inline=True)

    embed.set_footer(text="Vanilla Land • Логи тикетов", icon_url=guild_icon)
    return embed


def _can_transfer_ticket(member: discord.Member, guild: Optional[discord.Guild]) -> bool:
    """Передавать тикет могут только модераторы/админы (роль Спек передавать не может)."""
    if member.guild_permissions.administrator or (guild and member.id == guild.owner_id):
        return True
    user_role_ids = {r.id for r in member.roles}
    for rid in getattr(Config, "ADMIN_ROLE_IDS", []):
        if rid in user_role_ids:
            return True
    for rid in Config.MOD_ROLE_IDS:
        if rid in user_role_ids:
            r = guild.get_role(rid) if guild else None
            if r and any(w in r.name.lower() for w in ("смм", "smm")):
                continue
            return True
    return False


async def transfer_ticket_staff(
    bot: commands.Bot,
    db: DatabaseManager,
    guild: discord.Guild,
    channel: TicketChannel,
    actor: discord.Member,
) -> tuple[bool, str]:
    """Передаёт тикет другому модератору/спеку, кикает старых ответственных с ветки и останавливает SLA."""
    meta = await _async_db_call(db.get_ticket_meta, channel.id)
    if not meta:
        return False, "Обращение не найдено среди активных тикетов."

    old_mod_id = meta.get("assigned_mod_id")
    old_spec_id = meta.get("assigned_spec_id")
    spec_role = await get_or_create_spec_role(guild, db)
    open_counts = await _async_db_call(db.get_staff_open_ticket_counts)
    duty = (await _get_staff_rotation(db, guild.id)).get("duty", {})
    exclude_ids = {actor.id}
    if old_mod_id:
        exclude_ids.add(int(old_mod_id))
    if old_spec_id:
        exclude_ids.add(int(old_spec_id))

    author_id = int(meta.get("user_id") or 0)
    new_mod, new_spec = pick_random_staff_for_ticket(
        guild,
        spec_role,
        author_id,
        open_counts=open_counts,
        exclude_ids=exclude_ids,
        duty=duty,
    )
    if not new_mod and not new_spec:
        new_mod, new_spec = pick_random_staff_for_ticket(
            guild,
            spec_role,
            author_id,
            open_counts=open_counts,
            exclude_ids={actor.id},
            duty=duty,
        )
    if not new_mod and not new_spec:
        return False, "Не удалось найти другого свободного модератора или спека."

    new_mod_id = new_mod.id if new_mod else old_mod_id
    new_spec_id = new_spec.id if new_spec else old_spec_id
    # При передаче останавливаем SLA-таймер (staff_replied=1, sla_stage=2)
    await _async_db_call(
        db.update_ticket_meta,
        channel.id,
        assigned_mod_id=new_mod_id,
        assigned_spec_id=new_spec_id,
        staff_replied=1,
        sla_stage=2,
    )

    if isinstance(channel, discord.Thread):
        keep_ids = {author_id}
        if new_mod_id:
            keep_ids.add(int(new_mod_id))
        if new_spec_id:
            keep_ids.add(int(new_spec_id))
        for old_uid in {actor.id, old_mod_id, old_spec_id}:
            if old_uid and int(old_uid) not in keep_ids:
                try:
                    await channel.remove_user(discord.Object(id=int(old_uid)))
                except discord.HTTPException:
                    pass
        for m_add in (new_mod, new_spec):
            if m_add is not None:
                try:
                    await channel.add_user(m_add)
                except discord.HTTPException:
                    pass

    assigned_mentions = " ".join(m.mention for m in (new_mod, new_spec) if m is not None)
    try:
        topic_key = await _ticket_topic_for_ping(db, guild.id, channel.id, meta.get("topic"))
        await _send_ticket_ping(
            channel, guild, db, topic_key, [m for m in (new_mod, new_spec) if m is not None],
            text=f"Сотрудник **{discord.utils.escape_markdown(actor.display_name)}** передал обращение.",
        )
    except discord.HTTPException:
        pass

    if meta.get("log_message_id"):
        log_ch = await get_ticket_log_channel(bot, db)
        if log_ch:
            try:
                log_msg = await log_ch.fetch_message(int(meta["log_message_id"]))
                updated_embed = build_ticket_log_embed(
                    guild=guild,
                    ticket_num=meta.get("ticket_num") or 0,
                    topic_label=meta.get("topic") or "Обращение",
                    channel_display=channel.mention,
                    author_id=meta.get("user_id"),
                    author_name=meta.get("user_name"),
                    mod_id=new_mod_id,
                    spec_id=new_spec_id,
                    form_summary=meta.get("form_summary"),
                    status="open",
                )
                await log_msg.edit(embed=updated_embed, view=None)
            except Exception as err:
                logger.debug("Не удалось обновить карточку лога при передаче тикета %s: %s", channel.id, err)

    return True, f"Тикет передан: {assigned_mentions or 'новому персоналу'}."


def _staff_pools(guild, spec_role, blocked, assigned_role_id=0):
    if assigned_role_id:
        moderator_roles = [guild.get_role(assigned_role_id)]
    else:
        moderator_roles = [
            role for role_id in Config.MOD_ROLE_IDS if (role := guild.get_role(role_id))
            and not any(word in role.name.lower() for word in ("смм", "smm"))
        ]
    moderators = {
        member.id: member for role in moderator_roles if role for member in role.members
        if not member.bot and member.id not in blocked
    }
    helpers = [member for member in spec_role.members if not member.bot and member.id not in blocked] if spec_role else []
    return list(moderators.values()), helpers


def pick_random_staff_for_ticket(
    guild: discord.Guild,
    spec_role: Optional[discord.Role],
    exclude_user_id: int,
    *,
    open_counts: Optional[dict[int, int]] = None,
    exclude_ids: Optional[set[int]] = None,
    duty: Optional[dict[str, str]] = None,
) -> tuple[Optional[discord.Member], Optional[discord.Member]]:
    """Выбирает модератора и спека с учётом смены и нагрузки."""
    counts = open_counts or {}
    duty = duty or {}
    blocked = set(exclude_ids or set())
    blocked.add(exclude_user_id)

    def _pick_balanced(pool: list[discord.Member]) -> Optional[discord.Member]:
        if not pool:
            return None
        on_duty = [m for m in pool if duty.get(str(m.id)) == "active"]
        online = [m for m in pool if m.status != discord.Status.offline]
        active_pool = on_duty or online or pool
        min_load = min(counts.get(m.id, 0) for m in active_pool)
        least_busy = [m for m in active_pool if counts.get(m.id, 0) == min_load]
        return random.choice(least_busy)

    blocked.update(int(member_id) for member_id, state in duty.items() if state == "pause" and member_id.isdigit())
    mod_candidates, spec_candidates = _staff_pools(guild, spec_role, blocked)
    picked_mod = _pick_balanced(mod_candidates)
    if picked_mod:
        spec_candidates = [member for member in spec_candidates if member.id != picked_mod.id]
    picked_spec = _pick_balanced(spec_candidates)
    return picked_mod, picked_spec


def _staff_rotation_key(guild_id: int) -> str:
    return f"ticket_staff_rotation:{guild_id}"


async def _get_staff_rotation(db: DatabaseManager, guild_id: int) -> dict:
    raw = await _async_db_call(db.get_setting, _staff_rotation_key(guild_id))
    return json.loads(raw) if isinstance(raw, str) and raw else {}


async def _assign_initial_staff(guild, db, thread, parent, spec_role, author_id, assigned_role_id, history):
    moderators, helpers = _staff_pools(guild, spec_role, {author_id}, assigned_role_id)
    if not moderators and not helpers:
        return None, None
    counts = await _async_db_call(db.get_staff_open_ticket_counts)
    mod, helper = choose_staff_rotation(moderators, helpers, counts, history)
    added = set()
    for member in (mod, helper):
        if member is None:
            continue
        try:
            await thread.add_user(member)
        except discord.HTTPException as err:
            logger.warning("Не удалось добавить %s в ветку %s: %s", member.id, thread.id, err)
            await alert_ticket_issue(guild, db, f"thread-add:{parent.id}", f"{parent.mention}: Discord не добавил участника тикета (HTTP {err.status}). Проверьте доступ к родителю и управление ветками у бота.")
        else:
            added.add(member.id)
    return mod if mod and mod.id in added else None, helper if helper and helper.id in added else None


async def _ensure_parent_allows_thread_messages(
    parent_channel: discord.TextChannel,
    guild: discord.Guild,
    db: Optional[DatabaseManager] = None,
) -> None:
    """Настраивает права на родительском канале тикетов."""
    if not guild.me:
        return
    is_panel_parent = parent_channel.id == Config.PANEL_CHANNEL_ID
    if not parent_channel.permissions_for(guild.me).manage_roles:
        if is_panel_parent:
            creator = guild.get_role(Config.TICKET_SUPERVISOR_ROLE_ID)
            perms = parent_channel.permissions_for(creator) if creator else None
            if not perms or not (perms.view_channel and perms.manage_threads and perms.read_message_history):
                await alert_ticket_issue(guild, db, f"creator-access:{parent_channel.id}", f"{parent_channel.mention}: роль создателя не видит все тикеты, а бот не может выставить права канала.")
        return
    try:
        ow = parent_channel.overwrites_for(guild.default_role)
        if ow.send_messages_in_threads is not True or ow.read_message_history is not True or ow.attach_files is not True:
            ow.send_messages_in_threads = True
            ow.read_message_history = True
            ow.attach_files = True
            ow.embed_links = True
            await parent_channel.set_permissions(
                guild.default_role,
                overwrite=ow,
                reason="Разрешение участникам писать в приватных ветках тикетов",
            )
    except (discord.Forbidden, discord.HTTPException) as err:
        logger.debug("Не удалось обновить права веток для @everyone на %s: %s", parent_channel.id, err)

    v_role_id = getattr(Config, "VERIFIED_ROLE_ID", 0)
    if v_role_id:
        v_role = guild.get_role(v_role_id)
        if v_role:
            try:
                v_ow = parent_channel.overwrites_for(v_role)
                if v_ow.send_messages_in_threads is not True or v_ow.read_message_history is not True or v_ow.attach_files is not True:
                    v_ow.send_messages_in_threads = True
                    v_ow.read_message_history = True
                    v_ow.attach_files = True
                    v_ow.embed_links = True
                    await parent_channel.set_permissions(
                        v_role,
                        overwrite=v_ow,
                        reason="Разрешение верифицированным писать в ветках тикетов",
                    )
            except (discord.Forbidden, discord.HTTPException):
                pass

    sup_role_id = getattr(Config, "TICKET_SUPERVISOR_ROLE_ID", 0)
    if sup_role_id and is_panel_parent:
        sup_role = guild.get_role(sup_role_id)
        if sup_role:
            try:
                s_ow = parent_channel.overwrites_for(sup_role)
                if s_ow.manage_threads is not True or s_ow.view_channel is not True or s_ow.read_message_history is not True or s_ow.send_messages_in_threads is not True:
                    s_ow.view_channel = True
                    s_ow.manage_threads = True
                    s_ow.send_messages_in_threads = True
                    s_ow.read_message_history = True
                    s_ow.attach_files = True
                    s_ow.embed_links = True
                    await parent_channel.set_permissions(
                        sup_role,
                        overwrite=s_ow,
                        reason="Доступ роли 1472586015259496519 ко всем веткам тикетов",
                    )
            except (discord.Forbidden, discord.HTTPException) as err:
                logger.warning("Не удалось выдать доступ роли %s к веткам: %s", sup_role_id, err)
                await alert_ticket_issue(guild, db, f"creator-access:{parent_channel.id}", f"{parent_channel.mention}: не удалось дать роли создателя доступ к тикетам. Проверьте права бота и иерархию ролей.")
        else:
            await alert_ticket_issue(guild, db, "creator-role", f"Роль создателя `{sup_role_id}` не найдена. Проверьте `TICKET_SUPERVISOR_ROLE_ID`.")


async def _cancel_ticket_creation(
    thread: discord.Thread, db: DatabaseManager, error: Exception | str
) -> tuple[None, str]:
    logger.warning("Не удалось завершить создание тикета %s: %s", thread.id, error)
    try:
        await thread.delete(reason="Не удалось завершить создание обращения")
    except discord.NotFound:
        pass
    except discord.HTTPException as err:
        logger.error("Не удалось удалить незавершённую ветку %s: %s", thread.id, err)
        return None, "Не удалось завершить создание обращения. Сообщите об этом персоналу сервера."

    try:
        await _async_db_call(db.delete_ticket, thread.id)
    except sqlite3.Error as err:
        logger.error("Не удалось убрать запись о незавершённой ветке %s: %s", thread.id, err)
    return None, "Не удалось создать обращение. Попробуйте снова позже."


async def create_ticket_channel(
    guild: discord.Guild,
    user: discord.Member,
    db: DatabaseManager,
    fallback_channel: Optional[discord.TextChannel] = None,
    topic_key: str = "help",
    *,
    form_answers: Optional[list[tuple[str, str]]] = None,
    topic_override_label: Optional[str] = None,
    bot: Optional[commands.Bot] = None,
) -> tuple[Optional[TicketChannel], str]:
    if user.id in _CREATING_TICKETS:
        return None, "Ваше обращение уже создается, пожалуйста подождите пару секунд..."
    _CREATING_TICKETS.add(user.id)
    try:
        block_msg = await _check_user_can_create_ticket(guild, user, db, bot)
        if block_msg:
            return None, block_msg

        raw_topics = await _async_db_call(db.get_setting, _topics_key(guild.id))
        topic_meta = _topic_menu(raw_topics).get(topic_key, TICKET_TOPICS["help"])
        assigned_role_id = topic_meta.get("role_id", 0)
        spec_role = await get_or_create_spec_role(guild, db)

        parent_channel: Optional[discord.TextChannel] = None
        if getattr(Config, "PANEL_CHANNEL_ID", 0):
            cand_panel = guild.get_channel(Config.PANEL_CHANNEL_ID)
            if isinstance(cand_panel, discord.TextChannel):
                parent_channel = cand_panel
        if not parent_channel and isinstance(fallback_channel, discord.TextChannel):
            parent_channel = fallback_channel
        if not parent_channel:
            await alert_ticket_issue(guild, db, "thread-parent-missing", "Не найден текстовый канал для создания тикетов. Проверьте `PANEL_CHANNEL_ID` в `/healthcheck`.")
            return None, "Не найден канал поддержки (`PANEL_CHANNEL_ID`) для создания ветки тикета."

        await _ensure_parent_allows_thread_messages(parent_channel, guild, db)

        default_label = TICKET_TOPICS.get(topic_key, {}).get("label")
        topic_label = (topic_override_label or default_label) if topic_meta["label"] == default_label else topic_meta["label"]
        short_topic = TOPIC_SHORT_NAMES.get(topic_key, "обращение")
        hints_block = "\n".join(f"• {h}" for h in topic_meta.get("hints", ()))

        ticket_thread = None
        try:
            async with _TICKET_CREATE_LOCK:
                ticket_num = await _async_db_call(db.get_next_ticket_number)
                thread_name = f"тикет-{ticket_num:03d} • {short_topic}"
                ticket_thread = await parent_channel.create_thread(
                    name=thread_name[:100],
                    type=discord.ChannelType.private_thread,
                    auto_archive_duration=10080,
                    invitable=False,
                    reason=f"Тикет #{ticket_num:03d} ({topic_label}) от {user.name}",
                )
                await _async_db_call(db.save_ticket, ticket_thread.id, user.id, user.name, ticket_num)
        except discord.HTTPException as err:
            logger.error("Не удалось создать ветку тикета в Discord: %s (код %s)", err, getattr(err, "code", None))
            await alert_ticket_issue(guild, db, f"thread-create:{parent_channel.id}", f"{parent_channel.mention}: Discord не создал приватную ветку (HTTP {err.status}). Проверьте права на ветки в `/healthcheck`.")
            return None, "Ошибка Discord при создании ветки тикета. Проверьте права бота на приватные ветки."
        except sqlite3.Error as err:
            if ticket_thread is not None:
                return await _cancel_ticket_creation(ticket_thread, db, err)
            logger.error("Не удалось зарезервировать номер тикета: %s", err)
            return None, "Не удалось создать обращение. Попробуйте снова позже."

        form_summary = (
            "\n".join(f"**{k}:** {(v or '—')[:180]}" for k, v in form_answers)[:1024]
            if form_answers
            else None
        )
        try:
            await _ensure_member_can_write_in_ticket(user, guild, db)
            user_perms = parent_channel.permissions_for(user)
            if not user_perms.view_channel:
                await alert_ticket_issue(guild, db, f"author-view:{parent_channel.id}", f"{parent_channel.mention}: автор не видит родительский канал. Проверьте право «Смотреть канал» у роли игроков.")
                return await _cancel_ticket_creation(ticket_thread, db, "Автору не виден канал поддержки")
            if not user_perms.send_messages_in_threads:
                if not guild.me or not parent_channel.permissions_for(guild.me).manage_roles:
                    await alert_ticket_issue(guild, db, f"author-write:{parent_channel.id}", f"{parent_channel.mention}: автору нельзя писать в ветках, а бот не может настроить права канала.")
                    return await _cancel_ticket_creation(ticket_thread, db, "Автору нельзя писать в ветке")
                u_ow = parent_channel.overwrites_for(user)
                u_ow.send_messages_in_threads = True
                u_ow.read_message_history = True
                u_ow.attach_files = True
                u_ow.embed_links = True
                await parent_channel.set_permissions(
                    user,
                    overwrite=u_ow,
                    reason="Персональное разрешение писать в своей ветке тикета",
                )

        except (discord.HTTPException, sqlite3.Error) as err:
            return await _cancel_ticket_creation(ticket_thread, db, err)

        desc = f"Здравствуйте, **{user.display_name}**! Ваше обращение принято в работу."
        if not form_answers:
            desc += f"\n\nЧтобы мы помогли быстрее, укажите:\n{hints_block}"

        embed = discord.Embed(
            title=f"Обращение #{ticket_num:03d} • {topic_label}",
            description=desc,
            color=Colors.DARK,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="Vanilla Land • Служба поддержки", icon_url=guild.icon.url if guild.icon else None)
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(name="Автор", value=user.mention, inline=True)
        if form_answers:
            for q_title, q_val in form_answers:
                clean_val = (q_val or "").strip() or "Не указано"
                embed.add_field(name=q_title[:256], value=clean_val[:1024], inline=False)

        embed.set_footer(text="Vanilla Land • Поддержка | Управление: !add, !remove, !rename, !transfer, !close")

        try:
            async with _STAFF_ASSIGN_LOCK:
                history = await _get_staff_rotation(db, guild.id)
                picked_mod, picked_spec = await _assign_initial_staff(
                    guild, db, ticket_thread, parent_channel, spec_role, user.id, assigned_role_id, history,
                )
                await _async_db_call(
                    db.update_ticket_meta,
                    ticket_thread.id,
                    topic_key=topic_key,
                    topic=topic_label,
                    assigned_mod_id=picked_mod.id if picked_mod else None,
                    assigned_spec_id=picked_spec.id if picked_spec else None,
                    form_summary=form_summary,
                    sla_stage=0,
                    staff_replied=0,
                )
                staff_parts = [m.mention for m in (picked_mod, picked_spec) if m is not None]
                embed.insert_field_at(1, name="Ответственные", value=" • ".join(staff_parts) or "Не назначены", inline=True)
                starter_msg = await ticket_thread.send(embed=embed, view=InsideTicketView(db), allowed_mentions=discord.AllowedMentions.none())
                try:
                    await ticket_thread.add_user(user)
                except discord.HTTPException as err:
                    await alert_ticket_issue(guild, db, f"thread-add:{parent_channel.id}", f"{parent_channel.mention}: Discord не добавил автора в приватную ветку (HTTP {err.status}). Проверьте доступ к родительскому каналу и права бота.")
                    raise
                if picked_mod or picked_spec:
                    record_staff_rotation(history, picked_mod, picked_spec)
                    try:
                        await _async_db_call(db.set_setting, _staff_rotation_key(guild.id), json.dumps(history))
                    except sqlite3.Error as err:
                        logger.warning("Тикет %s открыт, но ротацию обновить не удалось: %s", ticket_thread.id, err)
        except (discord.HTTPException, sqlite3.Error) as err:
            return await _cancel_ticket_creation(ticket_thread, db, err)
        if parent_channel.id != Config.PANEL_CHANNEL_ID and guild.me is not None:
            creator_role = guild.get_role(Config.TICKET_SUPERVISOR_ROLE_ID)
            if creator_role:
                already_added = {m.id for m in (user, picked_mod, picked_spec) if m is not None}
                for member in creator_role.members:
                    if member.bot or member.id in already_added:
                        continue
                    try:
                        await ticket_thread.add_user(member)
                    except discord.HTTPException as err:
                        await alert_ticket_issue(guild, db, f"creator-access:{parent_channel.id}", f"{parent_channel.mention}: не удалось добавить создателя в тикет (HTTP {err.status}). Проверьте доступ к родительскому каналу.")
        try:
            invited = [m for m in (user, picked_mod, picked_spec) if m is not None]
            await _send_ticket_ping(ticket_thread, guild, db, topic_key, invited, include_owner=True)
        except discord.HTTPException as err:
            logger.warning("Не удалось отправить пинг в тикет %s: %s", ticket_thread.id, err)
        try:
            await starter_msg.pin(reason="Закрепление анкеты обращения")
        except discord.HTTPException:
            pass

        if bot is not None:
            log_ch = await get_ticket_log_channel(bot, db)
            if log_ch:
                live_embed = build_ticket_log_embed(
                    guild=guild,
                    ticket_num=ticket_num,
                    topic_label=topic_label,
                    channel_display=ticket_thread.mention,
                    author_id=user.id,
                    author_name=user.display_name,
                    mod_id=picked_mod.id if picked_mod else None,
                    spec_id=picked_spec.id if picked_spec else None,
                    form_summary=form_summary,
                    status="open",
                )
                try:
                    log_msg = await log_ch.send(embed=live_embed)
                    await _async_db_call(db.update_ticket_meta, ticket_thread.id, log_message_id=log_msg.id)
                except (discord.HTTPException, sqlite3.Error) as log_err:
                    logger.warning("Не удалось отправить live-карточку тикета в %s: %s", log_ch.id, log_err)

        return ticket_thread, f"Обращение создано: {ticket_thread.mention}"
    finally:
        _CREATING_TICKETS.discard(user.id)


def _extract_label_value(label: ui.Label) -> str:
    comp = label.component
    if isinstance(comp, ui.TextInput):
        return (comp.value or "").strip()
    if isinstance(comp, ui.RadioGroup):
        return (comp.value or "").strip()
    return ""


class HelpTicketModal(ui.Modal, title="Форма №1. Помощь"):
    warning_text = ui.TextDisplay("Не указывайте в обращении пароли, токены и другую конфиденциальную информацию.")
    nick_label = ui.Label(
        text="Игровой ник",
        description="Укажи ник, под которым играешь на сервере.",
        component=ui.TextInput(placeholder="Введи свой ник в Minecraft", max_length=32, required=True),
    )
    direction_label = ui.Label(
        text="Выбери направление обращения.",
        component=ui.RadioGroup(
            options=[
                discord.RadioGroupOption(label="Вопрос по серверу", value="Вопрос по серверу"),
                discord.RadioGroupOption(label="Предложение по улучшению", value="Предложение по улучшению"),
                discord.RadioGroupOption(label="Другая ситуация", value="Другая ситуация"),
            ],
            required=True,
        ),
    )
    desc_label = ui.Label(
        text="Опиши свой вопрос или предложение",
        description="Укажи все детали, которые помогут нам разобраться в ситуации.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Подробно расскажи, с чем нужна помощь",
            max_length=1500,
            required=True,
        ),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        direction = _extract_label_value(self.direction_label) or "Помощь"
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Направление обращения", direction),
            ("Описание", _extract_label_value(self.desc_label)),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="help",
            form_answers=answers,
            topic_override_label=f"Помощь ({direction})",
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class ReportPlayerModal(ui.Modal, title="Форма №2. Жалоба на игрока"):
    nick_label = ui.Label(
        text="Твой игровой ник",
        description="Ник игрока, который подаёт жалобу.",
        component=ui.TextInput(placeholder="Укажи свой ник в Minecraft", max_length=32, required=True),
    )
    target_label = ui.Label(
        text="Ник нарушителя",
        description="Если нарушителей несколько, остальных укажи в описании ситуации.",
        component=ui.TextInput(placeholder="Введи ник игрока, на которого жалуешься...", max_length=64, required=True),
    )
    when_label = ui.Label(
        text="Дата и время нарушения",
        description="Укажи хотя бы примерное время происшествия.",
        component=ui.TextInput(placeholder="Например: 05.12.2026, около 18:30 МСК", max_length=64, required=True),
    )
    desc_label = ui.Label(
        text="Описание нарушения",
        description="Подробно опиши ситуацию и действия игрока.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Расскажи, что произошло и при каких обстоятельствах",
            max_length=1500,
            required=True,
        ),
    )
    proof_label = ui.Label(
        text="Доказательства нарушения",
        description="Если нет ссылок, прикрепи доказательства после создания обращения.",
        component=ui.TextInput(placeholder="Вставь ссылки на скриншоты, видео...", max_length=500, required=False),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Ник нарушителя", _extract_label_value(self.target_label)),
            ("Дата и время нарушения", _extract_label_value(self.when_label)),
            ("Описание нарушения", _extract_label_value(self.desc_label)),
            ("Доказательства", _extract_label_value(self.proof_label) or "Будут приложены в ветке"),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="report",
            form_answers=answers,
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class ReportModModal(ui.Modal, title="4. Жалоба на модерацию"):
    nick_label = ui.Label(
        text="Твой игровой ник",
        description="Ник игрока, который подаёт обращение.",
        component=ui.TextInput(placeholder="Укажи свой ник на Vanilla Land", max_length=32, required=True),
    )
    mod_label = ui.Label(
        text="Ник модератора",
        description="На кого подаётся жалоба или чьи действия обжалуются.",
        component=ui.TextInput(placeholder="Укажи ник модератора или администратора", max_length=64, required=True),
    )
    when_label = ui.Label(
        text="Дата и время ситуации",
        description="Это поможет администрации проверить обстоятельства.",
        component=ui.TextInput(placeholder="Укажи дату и примерное время", max_length=64, required=True),
    )
    desc_label = ui.Label(
        text="Описание ситуации",
        description="Расскажи, что произошло и почему считаешь действия модератора неверными.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Опиши действия модератора и причину жалобы",
            max_length=1500,
            required=True,
        ),
    )
    proof_label = ui.Label(
        text="Доказательства",
        description="Если нет ссылок, прикрепи файлы после создания ветки.",
        component=ui.TextInput(placeholder="Ссылки на скриншоты, видео или переписку...", max_length=500, required=False),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Ник модератора", _extract_label_value(self.mod_label)),
            ("Дата и время ситуации", _extract_label_value(self.when_label)),
            ("Описание ситуации", _extract_label_value(self.desc_label)),
            ("Доказательства", _extract_label_value(self.proof_label) or "Будут приложены в ветке"),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="mod_report",
            form_answers=answers,
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class AccountTicketModal(ui.Modal, title="Обращение: Аккаунт"):
    nick_label = ui.Label(
        text="Текущий игровой ник",
        description="Ник, с которого играешь сейчас.",
        component=ui.TextInput(placeholder="Введи свой ник в Minecraft", max_length=32, required=True),
    )
    issue_type_label = ui.Label(
        text="Тип проблемы",
        component=ui.RadioGroup(
            options=[
                discord.RadioGroupOption(label="Смена ника / перенос", value="Смена ника / перенос"),
                discord.RadioGroupOption(label="Проблема со входом", value="Проблема со входом"),
                discord.RadioGroupOption(label="Покупка / донат", value="Покупка / донат"),
                discord.RadioGroupOption(label="Другое", value="Другое"),
            ],
            required=True,
        ),
    )
    old_nick_label = ui.Label(
        text="Прошлый ник или номер заказа",
        description="Если менялся ник или вопрос касается доната.",
        component=ui.TextInput(placeholder="Прошлый ник / ID чека (если есть)", max_length=80, required=False),
    )
    desc_label = ui.Label(
        text="Описание проблемы",
        description="Подробно расскажи, что произошло.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Опиши проблему с аккаунтом...",
            max_length=1500,
            required=True,
        ),
    )
    proof_label = ui.Label(
        text="Подтверждение / скриншот",
        description="Ссылки на чек или скриншот ошибки (если требуется).",
        component=ui.TextInput(placeholder="Ссылки (или прикрепи файлы в ветке)", max_length=500, required=False),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild, user = interaction.guild, interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        issue_type = _extract_label_value(self.issue_type_label) or "Аккаунт"
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Тип проблемы", issue_type),
            ("Прошлый ник / чек", _extract_label_value(self.old_nick_label) or "Не указано"),
            ("Описание проблемы", _extract_label_value(self.desc_label)),
            ("Подтверждение", _extract_label_value(self.proof_label) or "Не приложено"),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="account",
            form_answers=answers,
            topic_override_label=f"Аккаунт ({issue_type})",
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class EventTicketModal(ui.Modal, title="Обращение: Организация ивента"):
    nick_label = ui.Label(
        text="Твой игровой ник",
        description="Ник организатора ивента.",
        component=ui.TextInput(placeholder="Введи свой ник в Minecraft", max_length=32, required=True),
    )
    format_label = ui.Label(
        text="Формат ивента",
        component=ui.RadioGroup(
            options=[
                discord.RadioGroupOption(label="PvP / турнир", value="PvP / турнир"),
                discord.RadioGroupOption(label="Строительный / творческий", value="Строительный / творческий"),
                discord.RadioGroupOption(label="Квест / мини-игра", value="Квест / мини-игра"),
                discord.RadioGroupOption(label="Другое", value="Другое"),
            ],
            required=True,
        ),
    )
    date_label = ui.Label(
        text="Название и примерная дата",
        description="Когда планируешь провести событие.",
        component=ui.TextInput(placeholder="Например: Турнир Лучников, 12.12 в 18:00 МСК", max_length=100, required=True),
    )
    idea_label = ui.Label(
        text="Идея и правила ивента",
        description="Кратко опиши суть, локацию и правила.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Подробно опиши идею и сценарий...",
            max_length=1500,
            required=True,
        ),
    )
    help_label = ui.Label(
        text="Какая помощь нужна",
        description="Ресурсы, арена, призы, анонс в новостях.",
        component=ui.TextInput(placeholder="Укажи, чем помочь администрации", max_length=400, required=False),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild, user = interaction.guild, interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        ev_format = _extract_label_value(self.format_label) or "Ивент"
        answers = [
            ("Организатор", _extract_label_value(self.nick_label)),
            ("Формат", ev_format),
            ("Название и дата", _extract_label_value(self.date_label)),
            ("Идея и правила", _extract_label_value(self.idea_label)),
            ("Помощь администрации", _extract_label_value(self.help_label) or "Не требуется"),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="event",
            form_answers=answers,
            topic_override_label=f"Ивент ({ev_format})",
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class ShopRentTicketModal(ui.Modal, title="Обращение: Аренда магазина"):
    nick_label = ui.Label(
        text="Твой игровой ник",
        description="Ник арендатора или строителя.",
        component=ui.TextInput(placeholder="Введи свой ник в Minecraft", max_length=32, required=True),
    )
    goal_label = ui.Label(
        text="Цель обращения",
        component=ui.RadioGroup(
            options=[
                discord.RadioGroupOption(label="Арендовать новую точку", value="Арендовать новую точку"),
                discord.RadioGroupOption(label="Продлить аренду", value="Продлить аренду"),
                discord.RadioGroupOption(label="Общественная постройка", value="Общественная постройка"),
            ],
            required=True,
        ),
    )
    spot_label = ui.Label(
        text="Номер точки / координаты / срок",
        description="Укажи номер торгового места и на какой срок.",
        component=ui.TextInput(placeholder="Например: Точка #4, на 2 недели", max_length=100, required=True),
    )
    desc_label = ui.Label(
        text="Подробности",
        description="Ассортимент магазина или идея общественной постройки.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Расскажи о товарах или проекте...",
            max_length=1500,
            required=True,
        ),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild, user = interaction.guild, interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        goal = _extract_label_value(self.goal_label) or "Магазин"
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Цель", goal),
            ("Точка / срок / координаты", _extract_label_value(self.spot_label)),
            ("Подробности", _extract_label_value(self.desc_label)),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="shop_rent",
            form_answers=answers,
            topic_override_label=f"Магазин ({goal})",
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


class TechTicketModal(ui.Modal, title="Обращение: Техническая поддержка"):
    nick_label = ui.Label(
        text="Твой игровой ник",
        description="Ник в Minecraft.",
        component=ui.TextInput(placeholder="Введи свой ник в Minecraft", max_length=32, required=True),
    )
    cat_label = ui.Label(
        text="С чем связана проблема",
        component=ui.RadioGroup(
            options=[
                discord.RadioGroupOption(label="Вылеты / краши клиента", value="Вылеты / краши клиента"),
                discord.RadioGroupOption(label="Подключение / пинг", value="Подключение / пинг"),
                discord.RadioGroupOption(label="Моды / голосовой чат", value="Моды / голосовой чат"),
                discord.RadioGroupOption(label="Баг на сервере", value="Баг на сервере"),
            ],
            required=True,
        ),
    )
    ver_label = ui.Label(
        text="Версия игры и моды",
        description="Например: 1.21.4 Fabric, Simple Voice Chat.",
        component=ui.TextInput(placeholder="Укажи версию и лаунчер", max_length=100, required=True),
    )
    desc_label = ui.Label(
        text="Описание ошибки или бага",
        description="Что именно происходит и как воспроизвести.",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Подробно опиши проблему или текст ошибки...",
            max_length=1500,
            required=True,
        ),
    )
    logs_label = ui.Label(
        text="Логи / скриншот",
        description="Ссылка на mclo.gs или скриншот (можно прикрепить в ветке).",
        component=ui.TextInput(placeholder="Ссылка на краш-лог / скриншот", max_length=500, required=False),
    )

    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel]):
        super().__init__()
        self.db = db
        self.fallback_channel = fallback_channel

    async def on_submit(self, interaction: discord.Interaction):
        guild, user = interaction.guild, interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
        await _safe_defer(interaction, ephemeral=True)
        cat = _extract_label_value(self.cat_label) or "Техподдержка"
        answers = [
            ("Игровой ник", _extract_label_value(self.nick_label)),
            ("Категория", cat),
            ("Версия и моды", _extract_label_value(self.ver_label)),
            ("Описание ошибки", _extract_label_value(self.desc_label)),
            ("Логи / скриншот", _extract_label_value(self.logs_label) or "Будут приложены в ветке"),
        ]
        _ch, msg = await create_ticket_channel(
            guild,
            user,
            self.db,
            self.fallback_channel,
            topic_key="tech",
            form_answers=answers,
            topic_override_label=f"Техподдержка ({cat})",
            bot=interaction.client,
        )
        await _safe_send_interaction(interaction, msg, ephemeral=True)


def build_ticket_modal(
    topic_key: str,
    db: DatabaseManager,
    fallback_channel: Optional[discord.TextChannel],
) -> ui.Modal:
    if topic_key == "help":
        return HelpTicketModal(db, fallback_channel)
    if topic_key == "report":
        return ReportPlayerModal(db, fallback_channel)
    if topic_key == "mod_report":
        return ReportModModal(db, fallback_channel)
    if topic_key == "account":
        return AccountTicketModal(db, fallback_channel)
    if topic_key == "event":
        return EventTicketModal(db, fallback_channel)
    if topic_key == "shop_rent":
        return ShopRentTicketModal(db, fallback_channel)
    return TechTicketModal(db, fallback_channel)


def _topic_menu(raw: Optional[str]) -> dict:
    stored = json.loads(raw) if raw else {}
    overrides = stored.get("topics", {})
    topics = {key: {**meta, **overrides.get(key, {})} for key, meta in TICKET_TOPICS.items()}
    topics.update({key: meta for key, meta in overrides.items() if key not in topics})
    order = dict.fromkeys([*stored.get("order", []), *topics])
    return {key: topics[key] for key in order if key in topics}


def _topics_key(guild_id: int) -> str:
    return f"ticket_topics:{guild_id}"


def _standard_ticket_labels(topic_key: str) -> dict[str, ui.Label]:
    if topic_key not in TICKET_TOPICS:
        return {}
    modal = build_ticket_modal(topic_key, None, None)
    labels = {item.text: item for item in modal.children if isinstance(item, ui.Label)}
    for label in labels.values():
        modal.remove_item(label)
    return labels


async def _open_ticket_topic(interaction: discord.Interaction, db: DatabaseManager, fallback, topic_key: str):
    raw = await _async_db_call(db.get_setting, _topics_key(interaction.guild_id))
    meta = _topic_menu(raw).get(topic_key)
    if meta is None:
        return await _safe_send_interaction(interaction, "Тема не найдена. Откройте меню ещё раз.")
    if meta.get("questions"):
        modal = ConfiguredTicketModal(db, fallback, topic_key, meta)
    else:
        modal = build_ticket_modal(topic_key, db, fallback)
        if meta["label"] != TICKET_TOPICS[topic_key]["label"]:
            modal.title = meta["label"]
    await _safe_send_modal(interaction, modal)


class ConfiguredTicketModal(ui.Modal):
    def __init__(self, db, fallback, key, meta):
        super().__init__(title=meta["label"][:45])
        self.db, self.fallback, self.key, self.meta = db, fallback, key, meta
        questions = meta["questions"]
        if len(questions) < 5:
            self.add_item(ui.TextDisplay("Не указывайте пароли, токены и другие секреты."))
        standard = _standard_ticket_labels(key)
        self.fields = []
        for question in questions:
            label = standard.pop(question, None)
            if label is None:
                field = ui.TextInput(style=discord.TextStyle.paragraph, max_length=1000)
                label = ui.Label(text=question, component=field)
            self.fields.append((question, label))
            self.add_item(label)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.")
        if not await _safe_defer(interaction):
            return
        _, result = await create_ticket_channel(
            interaction.guild, interaction.user, self.db, self.fallback, self.key,
            form_answers=[(question, _extract_label_value(label)) for question, label in self.fields],
            topic_override_label=self.meta["label"], bot=interaction.client,
        )
        await _safe_send_interaction(interaction, result)


_topic_edit_lock = asyncio.Lock()


class TicketTopicDraft(ui.View):
    def __init__(self, interaction, db, original, saved):
        super().__init__(timeout=180)
        self.author_id = interaction.user.id
        self.guild_id = interaction.guild_id
        self.db, self.original, self.saved = db, original, saved

    @ui.button(label="Сохранить изменения", style=discord.ButtonStyle.success)
    async def apply(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.author_id or not interaction.permissions.administrator:
            return await _safe_send_interaction(interaction, "Доступно только администратору, который открыл редактор.")
        async with _topic_edit_lock:
            setting = _topics_key(self.guild_id)
            if await _async_db_call(self.db.get_setting, setting) != self.original:
                return await _safe_send_interaction(interaction, "Темы изменились. Откройте редактор заново.")
            await _async_db_call(self.db.set_setting, setting, self.saved)
        self.stop()
        await interaction.response.edit_message(content="Сохранено. Новые обращения используют обновлённые темы.", embed=None, view=None)


class EditTicketTopicModal(ui.Modal, title="Редактор темы тикета"):
    def __init__(self, db, key, raw, topics):
        super().__init__()
        self.db, self.key, self.raw, self.topics = db, key, raw, topics
        meta = topics.get(key, {})
        self.standard_questions = list(_standard_ticket_labels(key))
        current_questions = meta.get("questions") or self.standard_questions
        self.title_input = ui.TextInput(label="Название темы", default=meta.get("label"), max_length=45)
        self.questions = ui.TextInput(label="Вопросы (по одному на строку, до 5)", style=discord.TextStyle.paragraph,
                                      default="\n".join(current_questions), max_length=400)
        position = list(topics).index(key) + 1 if key in topics else len(topics) + 1
        self.position = ui.TextInput(label="Позиция в меню", default=str(position), max_length=2)
        self.role = ui.TextInput(label="ID роли персонала (0 — стандартно)", default=str(meta.get("role_id", 0)), max_length=20)
        for field in (self.title_input, self.questions, self.position, self.role):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild or not interaction.permissions.administrator:
            return await _safe_send_interaction(interaction, "Редактор доступен только администратору.")
        title = self.title_input.value.strip()
        questions = [line.strip() for line in self.questions.value.splitlines() if line.strip()]
        if not title or not 1 <= len(questions) <= 5 or any(len(question) > 45 for question in questions):
            return await _safe_send_interaction(interaction, "Укажите название и от 1 до 5 вопросов по 45 символов.")
        if not self.position.value.isascii() or not self.position.value.isdigit() or not self.role.value.isascii() or not self.role.value.isdigit():
            return await _safe_send_interaction(interaction, "Позиция и ID роли должны быть числами.")
        order = [key for key in self.topics if key != self.key]
        position = int(self.position.value)
        role_id = int(self.role.value)
        role = interaction.guild.get_role(role_id) if role_id else None
        if not 1 <= position <= len(order) + 1 or (role_id and (role is None or role.is_default())):
            return await _safe_send_interaction(interaction, "Проверьте позицию и укажите реальную роль персонала (не @everyone).")
        order.insert(position - 1, self.key)
        saved = json.loads(self.raw) if self.raw else {}
        saved["order"] = order
        override = {"label": title, "role_id": role_id}
        if questions != self.standard_questions:
            override["questions"] = questions
        saved.setdefault("topics", {})[self.key] = override
        if self.key not in TICKET_TOPICS:
            saved["topics"][self.key]["desc"] = "Обращение в поддержку"
        description = "\n".join(f"• {line}" for line in questions) or "Используются стандартные вопросы темы."
        embed = discord.Embed(title=f"Предпросмотр • {title}", description=description, color=Colors.BLUE)
        embed.add_field(name="Позиция", value=str(position))
        embed.add_field(name="Назначение", value=role.mention if role else "Стандартное")
        await _safe_send_interaction(interaction, embed=embed, view=TicketTopicDraft(interaction, self.db, self.raw, json.dumps(saved, ensure_ascii=False)))


class TicketTopicEditor(ui.View):
    def __init__(self, author_id, db, key, raw, topics):
        super().__init__(timeout=120)
        self.author_id, self.db, self.key, self.raw, self.topics = author_id, db, key, raw, topics

    @ui.button(label="Редактировать тему", style=discord.ButtonStyle.primary)
    async def open_editor(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.author_id or not interaction.permissions.administrator:
            return await _safe_send_interaction(interaction, "Редактор доступен только администратору, который его открыл.")
        await _safe_send_modal(interaction, EditTicketTopicModal(self.db, self.key, self.raw, self.topics))


class TicketTopicSelect(ui.Select):
    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel], topics: Optional[dict] = None):
        options = [
            discord.SelectOption(
                label=meta["label"],
                value=key,
                description=meta["desc"],
                emoji=meta.get("emoji"),
            )
            for key, meta in (topics or TICKET_TOPICS).items()
        ]
        super().__init__(placeholder="Выберите тему обращения...", min_values=1, max_values=1, options=options)
        self.db = db
        self.fallback_channel = fallback_channel

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)

        topic_key = self.values[0]
        await _open_ticket_topic(interaction, self.db, self.fallback_channel, topic_key)


class TicketTopicView(ui.View):
    def __init__(self, db: DatabaseManager, fallback_channel: Optional[discord.TextChannel], topics: Optional[dict] = None):
        super().__init__(timeout=120)
        self.add_item(TicketTopicSelect(db, fallback_channel, topics))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: ui.Item[Any]) -> None:
        logger.error("Ошибка в TicketTopicView (%s): %s", getattr(item, "custom_id", item), error, exc_info=error)
        await _safe_send_interaction(interaction, "Не удалось создать обращение. Попробуйте снова.", ephemeral=True)


class TicketPanel(ui.View):
    def __init__(self, db: DatabaseManager):
        super().__init__(timeout=None)
        self.db = db

    @ui.select(
        placeholder="Выберите тему обращения...",
        min_values=1,
        max_values=1,
        custom_id="persistent_ticket_topic_select",
        options=[
            discord.SelectOption(
                label=meta["label"],
                value=key,
                description=meta["desc"],
                emoji=meta.get("emoji"),
            )
            for key, meta in TICKET_TOPICS.items()
        ],
    )
    async def select_topic(self, interaction: discord.Interaction, select: ui.Select):
        user = interaction.user
        guild = interaction.guild

        if not guild or not isinstance(user, discord.Member):
            await _safe_send_interaction(interaction, "Команда доступна только на сервере.", ephemeral=True)
            return

        topic_key = select.values[0]
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        await _open_ticket_topic(interaction, self.db, fallback, topic_key)


class OpenTicketPanel(ui.View):
    def __init__(self, db: DatabaseManager):
        super().__init__(timeout=None)
        self.db = db

    @ui.button(label="Создать обращение", style=discord.ButtonStyle.primary, custom_id="persistent_ticket_open_menu")
    async def open_menu(self, interaction: discord.Interaction, button: ui.Button):
        if not interaction.guild or not await _safe_defer(interaction):
            return
        raw = await _async_db_call(self.db.get_setting, _topics_key(interaction.guild_id))
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        await _safe_send_interaction(interaction, "Выберите тему обращения:", view=TicketTopicView(self.db, fallback, _topic_menu(raw)))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: ui.Item[Any]) -> None:
        logger.error("Ошибка в TicketPanel (%s): %s", getattr(item, "custom_id", item), error, exc_info=error)
        await _safe_send_interaction(interaction, "Не удалось обработать запрос. Попробуйте через пару секунд.", ephemeral=True)


class TicketAutoReplyModal(ui.Modal, title="Добавить автоответ в тикетах"):
    trigger_input = ui.TextInput(
        label="Когда отвечать (фразы через | )",
        placeholder="Например: как привязать аккаунт | не работает link | привязка",
        max_length=250,
        required=True,
    )
    response_input = ui.TextInput(
        label="Текст ответа бота",
        style=discord.TextStyle.paragraph,
        placeholder="Подробный ответ, который бот отправит игроку в тикет...",
        max_length=1500,
        required=True,
    )

    def __init__(self, db: DatabaseManager):
        super().__init__()
        self.db = db

    async def on_submit(self, interaction: discord.Interaction):
        trigger = (self.trigger_input.value or "").strip()
        response = (self.response_input.value or "").strip()
        if not trigger or not response:
            return await _safe_send_interaction(interaction, "Укажите и триггер, и текст ответа.", ephemeral=True)
        rule_id = await _async_db_call(
            self.db.add_ticket_auto_reply, trigger, response, 0.68, interaction.user.name
        )
        embed = AG.success(
            f"Автоответ #{rule_id} добавлен",
            f"• **Когда отвечает:** `{trigger}`\n• **Ответ:**\n{response[:400]}",
        )
        await _safe_send_interaction(interaction, embed=embed, ephemeral=True)


def _paginate_transcript_text(text: str, page_size: int = 1600) -> list[str]:
    """Разбивает текст переписки тикета на аккуратные страницы по границам строк."""
    clean = (text or "").strip()
    if not clean:
        return ["В этом тикете нет сохранённых сообщений."]

    pages: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in clean.splitlines():
        safe_line = line.replace("```", "'''")
        while len(safe_line) > page_size:
            chunk = safe_line[:page_size]
            if current_lines:
                pages.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            pages.append(chunk)
            safe_line = safe_line[page_size:]

        line_len = len(safe_line) + 1
        if current_lines and current_len + line_len > page_size:
            pages.append("\n".join(current_lines))
            current_lines = [safe_line]
            current_len = line_len
        else:
            current_lines.append(safe_line)
            current_len += line_len

    if current_lines:
        pages.append("\n".join(current_lines))

    return pages or ["В этом тикете нет сохранённых сообщений."]


async def _load_ticket_transcript_pages(
    guild: Optional[discord.Guild],
    ticket: dict,
) -> tuple[list[str], Optional[str]]:
    """Загружает содержимое тикета (из .txt файла или живого канала) и возвращает (страницы, путь_к_файлу)."""
    t_path = ticket.get("transcript_file")
    if ticket.get("status") != "open" and t_path and await asyncio.to_thread(os.path.isfile, t_path):
        if str(t_path).lower().endswith(".txt"):
            def _read_txt() -> str:
                with open(t_path, "r", encoding="utf-8", errors="replace") as f:
                    raw_lines = f.read().splitlines()
                # Пропускаем шапку ====...==== в начале .txt файла
                body_start = 0
                for idx, ln in enumerate(raw_lines[:10]):
                    if ln.startswith("====") and idx > 0:
                        body_start = idx + 1
                        break
                return "\n".join(raw_lines[body_start:]).strip()

            body = await asyncio.to_thread(_read_txt)
            return _paginate_transcript_text(body), t_path
        return [
            "Для этого старого обращения сохранён HTML-транскрипт.\n"
            "Нажмите кнопку «Скачать файл» ниже, чтобы открыть полную переписку."
        ], t_path

    # Если тикет открыт в Discord — читаем последние сообщения прямо из канала
    ch_id = ticket.get("dc_channel_id")
    if guild and ch_id:
        try:
            ch = await _resolve_ticket_channel(int(ch_id), guild=guild)
        except (discord.HTTPException, discord.InvalidData) as err:
            logger.debug("Не удалось найти канал обращения %s: %s", ch_id, err)
            ch = None
        if ch is not None:
            live_lines: list[str] = []
            try:
                msgs = [m async for m in ch.history(limit=30, oldest_first=False)]
                for msg in reversed(msgs):
                    msg_time = msg.created_at.astimezone(MSK).strftime("%d.%m %H:%M")
                    if msg.author.bot:
                        if msg.embeds and msg.embeds[0].title:
                            live_lines.append(f"[{msg_time}] [БОТ] {msg.embeds[0].title}")
                        continue
                    content = msg.clean_content or ""
                    if msg.attachments:
                        att_str = " ".join(a.filename for a in msg.attachments)
                        content = f"{content} [Файлы: {att_str}]".strip()
                    if content:
                        live_lines.append(f"[{msg_time}] {msg.author.name}: {content}")
                if live_lines:
                    return _paginate_transcript_text("\n".join(live_lines)), None
            except Exception as err:
                logger.debug("Не удалось прочитать сообщения канала %s: %s", ch_id, err)

    return ["Транскрипт не найден на диске (возможно, тикет был удалён без сохранения лога)."], None


class UserTicketSelect(ui.Select):
    def __init__(self, tickets: list[dict], selected_num: Optional[int] = None):
        options: list[discord.SelectOption] = []
        for t in tickets[:25]:
            t_num = int(t.get("ticket_num") or 0)
            is_open = t.get("status") == "open"
            status_label = "Открыт" if is_open else "Закрыт"
            created = str(t.get("created_at") or "?")[:16]
            reason = str(t.get("close_reason") or ("Активное обращение" if is_open else "Без причины")).strip()
            desc = f"{created} • {reason}"
            if len(desc) > 95:
                desc = desc[:92] + "..."
            options.append(
                discord.SelectOption(
                    label=f"Тикет #{t_num:03d} ({status_label})",
                    description=desc,
                    value=str(t_num) if t_num > 0 else f"ch:{t.get('dc_channel_id')}",
                    default=(selected_num is not None and t_num == selected_num),
                )
            )
        super().__init__(
            placeholder="Выберите тикет для просмотра содержимого...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if not isinstance(view, UserTicketsView):
            return
        val = self.values[0]
        chosen = None
        for t in view.tickets:
            t_num = int(t.get("ticket_num") or 0)
            key = str(t_num) if t_num > 0 else f"ch:{t.get('dc_channel_id')}"
            if key == val:
                chosen = t
                break
        if not chosen:
            return await interaction.response.send_message("Тикет не найден.", ephemeral=True)

        await interaction.response.defer()
        await view.select_ticket(chosen, interaction)


class UserTicketsView(ui.View):
    """Интерактивный просмотр всех тикетов пользователя и их содержимого."""

    def __init__(
        self,
        tickets: list[dict],
        target_label: str,
        target_id: Optional[int],
        guild: Optional[discord.Guild],
    ):
        super().__init__(timeout=300)
        self.tickets = tickets[:25]
        self.target_label = target_label
        self.target_id = target_id
        self.guild = guild
        self.selected_ticket: Optional[dict] = None
        self.pages: list[str] = []
        self.page_idx: int = 0
        self.transcript_path: Optional[str] = None
        self._rebuild_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_mod_or_admin(interaction):
            await interaction.response.send_message("Эта панель доступна только персоналу сервера.", ephemeral=True)
            return False
        return True

    def _rebuild_items(self):
        self.clear_items()
        sel_num = int(self.selected_ticket.get("ticket_num") or 0) if self.selected_ticket else None
        self.add_item(UserTicketSelect(self.tickets, selected_num=sel_num))

        if self.selected_ticket is not None:
            total_pages = max(1, len(self.pages))
            prev_btn = ui.Button(
                label="Назад",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page_idx <= 0),
                row=1,
            )
            page_btn = ui.Button(
                label=f"Стр. {self.page_idx + 1}/{total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                row=1,
            )
            next_btn = ui.Button(
                label="Вперёд",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page_idx >= total_pages - 1),
                row=1,
            )
            prev_btn.callback = self._on_prev
            next_btn.callback = self._on_next
            self.add_item(prev_btn)
            self.add_item(page_btn)
            self.add_item(next_btn)

            if self.transcript_path:
                dl_btn = ui.Button(
                    label="Скачать файл",
                    style=discord.ButtonStyle.primary,
                    row=1,
                )
                dl_btn.callback = self._on_download
                self.add_item(dl_btn)

    async def _on_prev(self, interaction: discord.Interaction):
        if self.page_idx > 0:
            self.page_idx -= 1
        self._rebuild_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _on_next(self, interaction: discord.Interaction):
        if self.page_idx < len(self.pages) - 1:
            self.page_idx += 1
        self._rebuild_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _on_download(self, interaction: discord.Interaction):
        if not self.transcript_path or not await asyncio.to_thread(os.path.isfile, self.transcript_path):
            return await interaction.response.send_message("Файл транскрипта не найден на сервере.", ephemeral=True)
        await interaction.response.send_message(
            content=f"Транскрипт тикета `#{int(self.selected_ticket.get('ticket_num') or 0):03d}`:",
            file=discord.File(self.transcript_path),
            ephemeral=True,
        )

    async def select_ticket(self, ticket: dict, interaction: discord.Interaction):
        self.selected_ticket = ticket
        self.pages, self.transcript_path = await _load_ticket_transcript_pages(self.guild, ticket)
        self.page_idx = 0
        self._rebuild_items()
        await interaction.edit_original_response(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        if self.selected_ticket is None:
            lines = []
            for t in self.tickets[:15]:
                t_num = int(t.get("ticket_num") or 0)
                is_open = t.get("status") == "open"
                st = "Открыт" if is_open else "Закрыт"
                created = t.get("created_at") or "?"
                if is_open:
                    extra = f"<#{t['dc_channel_id']}>"
                else:
                    closed_by = t.get("closed_by") or "—"
                    reason = (t.get("close_reason") or "Без причины")[:60]
                    extra = f"Закрыл: **{closed_by}** • {reason}"
                lines.append(f"• **`#{t_num:03d}`** [`{st}`] — `{created}`\n  {extra}")

            if len(self.tickets) > 15:
                lines.append(f"\n*И ещё {len(self.tickets) - 15} тикетов доступны в списке ниже.*")

            id_part = f" (`{self.target_id}`)" if self.target_id else ""
            embed = AG.embed(
                title=f"Тикеты пользователя • {self.target_label}",
                description=(
                    f"Найдено обращений: **{len(self.tickets)}**{id_part}\n"
                    "Выберите тикет в выпадающем меню ниже, чтобы открыть его содержимое.\n\n"
                    + "\n".join(lines)
                ),
                color=Colors.BLUE,
                footer="Vanilla Land • Архив обращений",
            )
            return embed

        t = self.selected_ticket
        t_num = int(t.get("ticket_num") or 0)
        is_open = t.get("status") == "open"
        st_label = "Открыт" if is_open else "Закрыт"
        page_text = self.pages[self.page_idx] if self.pages else "Пусто"

        embed = AG.embed(
            title=f"Тикет #{t_num:03d} • {t.get('user_name') or self.target_label}",
            description=f"```txt\n{page_text}\n```",
            color=Colors.GREEN if is_open else Colors.DARK,
            footer=f"Vanilla Land • Страница {self.page_idx + 1}/{max(1, len(self.pages))}",
        )
        embed.add_field(name="Статус", value=f"`{st_label}`", inline=True)
        embed.add_field(name="Автор", value=f"<@{t['user_id']}> (`{t['user_id']}`)", inline=True)
        embed.add_field(name="Создан", value=f"`{t.get('created_at') or '—'}`", inline=True)
        if not is_open:
            embed.add_field(name="Закрыл", value=f"**{t.get('closed_by') or '—'}**", inline=True)
            embed.add_field(name="Закрыт", value=f"`{t.get('closed_at') or '—'}`", inline=True)
            embed.add_field(name="Причина", value=(t.get("close_reason") or "Не указана")[:250], inline=True)
        else:
            embed.add_field(name="Канал", value=f"<#{t['dc_channel_id']}>", inline=True)
        return embed


class TicketPingTopicSelect(ui.Select):
    def __init__(self, parent_view: "TicketPingConfigView"):
        options = []
        for key, meta in parent_view.topics.items():
            options.append(
                discord.SelectOption(
                    label=meta["label"],
                    value=key,
                    description=meta["desc"][:100],
                    emoji=meta.get("emoji"),
                    default=(parent_view.selected_topic == key),
                )
            )
        super().__init__(placeholder="Выберите категорию тикетов...", min_values=1, max_values=1, options=options, row=0)
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.author_id:
            return await _safe_send_interaction(interaction, "Это меню открыто другим администратором.", ephemeral=True)
        self.parent_view.selected_topic = self.values[0]
        self.parent_view.sync_options()
        await interaction.response.edit_message(embed=self.parent_view.build_embed(), view=self.parent_view)


class TicketPingRoleSelect(ui.RoleSelect):
    def __init__(self, parent_view: "TicketPingConfigView"):
        super().__init__(
            placeholder="Выберите роли для пинга в выбранной категории...",
            min_values=0,
            max_values=10,
            row=1,
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.author_id:
            return await _safe_send_interaction(interaction, "Это меню открыто другим администратором.", ephemeral=True)

        role_ids = [r.id for r in self.values if not r.is_default()]
        setting_key = (
            "ticket_ping_role_ids"
            if self.parent_view.selected_topic == "__default__"
            else f"ticket_ping_role_ids:{self.parent_view.selected_topic}"
        )
        await _async_db_call(self.parent_view.db.set_setting, setting_key, ",".join(str(i) for i in role_ids))
        self.parent_view.sync_options()
        await interaction.response.edit_message(embed=self.parent_view.build_embed(), view=self.parent_view)


class TicketPingConfigView(ui.View):
    def __init__(self, db: DatabaseManager, guild: discord.Guild, author_id: int):
        super().__init__(timeout=180)
        self.db = db
        self.guild = guild
        self.author_id = author_id
        self.topics = _topic_menu(db.get_setting(_topics_key(guild.id)))
        self.selected_topic = "__default__"
        self.topic_select = TicketPingTopicSelect(self)
        self.role_select = TicketPingRoleSelect(self)
        self.add_item(self.topic_select)
        self.add_item(self.role_select)
        self.sync_options()

    def sync_options(self) -> None:
        for opt in self.topic_select.options:
            opt.default = (opt.value == self.selected_topic)
        topic = None if self.selected_topic == "__default__" else self.selected_topic
        roles = (self.guild.get_role(rid) for rid in get_ticket_ping_role_ids(self.db, topic))
        self.role_select.default_values = [role for role in roles if role is not None and not role.is_default()][:10]

    def _format_roles(self, role_ids: list[int]) -> str:
        if not role_ids:
            return "Без пинга"
        parts = []
        for rid in role_ids:
            r = self.guild.get_role(rid)
            parts.append(r.mention if r else f"`{rid}`")
        return ", ".join(parts)

    def build_embed(self) -> discord.Embed:
        selected_name = (
            "Общие роли (по умолчанию)"
            if self.selected_topic == "__default__"
            else self.topics[self.selected_topic]["label"]
        )
        lines = []
        default_ids = get_ticket_ping_role_ids(self.db)
        lines.append(f"• **По умолчанию:** {self._format_roles(default_ids)}")
        budget = 3600 - len(lines[0])
        for key, meta in self.topics.items():
            custom_raw = self.db.get_setting(f"ticket_ping_role_ids:{key}")
            if custom_raw is not None:
                ids = [int(x) for x in str(custom_raw).split(",") if x.strip().isdigit()]
                line = f"• **{meta['label']}:** {self._format_roles(ids)}"
            else:
                line = f"• **{meta['label']}:** *по умолчанию*"
            if len(line) + 1 > budget:
                lines.append("… Остальные темы доступны в меню ниже.")
                break
            lines.append(line)
            budget -= len(line) + 1

        return AG.embed(
            title="Настройка пинга ролей по категориям тикетов",
            description=(
                f"Выбрано: **{selected_name}**\n\n"
                + "\n".join(lines)
                + "\n\nРоли применяются при открытии, напоминаниях и передаче тикета. В открытых тикетах настройки действуют на следующий пинг."
            ),
            color=Colors.BLUE,
            footer="Vanilla Land • Настройка тикетов",
        )

    @ui.button(label="Общие роли", style=discord.ButtonStyle.primary, row=2)
    async def default_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.author_id:
            return await _safe_send_interaction(interaction, "Это меню открыто другим администратором.", ephemeral=True)
        self.selected_topic = "__default__"
        self.sync_options()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @ui.button(label="Сбросить категорию", style=discord.ButtonStyle.secondary, row=2)
    async def reset_btn(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.author_id:
            return await _safe_send_interaction(interaction, "Это меню открыто другим администратором.", ephemeral=True)
        if self.selected_topic == "__default__":
            await _async_db_call(self.db.set_setting, "ticket_ping_role_ids", "")
        else:
            await _async_db_call(self.db.delete_setting, f"ticket_ping_role_ids:{self.selected_topic}")
        self.sync_options()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


class TicketsCog(commands.Cog, name="Тикеты"):
    def __init__(self, bot: commands.Bot, db: DatabaseManager):
        self.bot = bot
        self.db = db
        self._non_ticket_cache: dict[int, float] = {}
        self._auto_reply_cooldowns: dict[tuple[int, int], float] = {}
        self.auto_close_task.start()
        self.ticket_sla_task.start()
        self._init_spec_task: Optional[asyncio.Task[None]] = asyncio.create_task(self.init_spec_role_on_start())

    def cog_unload(self):
        self.auto_close_task.cancel()
        self.ticket_sla_task.cancel()
        if self._init_spec_task and not self._init_spec_task.done():
            self._init_spec_task.cancel()

    async def init_spec_role_on_start(self):
        """Автоматическая инициализация роли спека и синхронизация тикетов при старте"""
        await self.bot.wait_until_ready()
        await asyncio.sleep(2)
        for guild in self.bot.guilds:
            try:
                # Синхронизируем счётчик тикетов с существующими каналами тикетов в Discord (тикет-NNN, ticket-NNN)
                max_found = 0
                for ch in guild.text_channels:
                    m = re.match(r"^(?:тикет|ticket)[-_]?0*(\d+)$", ch.name, re.IGNORECASE)
                    if m:
                        num = int(m.group(1))
                        if num > max_found:
                            max_found = num
                if max_found > 0:
                    await _async_db_call(self.db.ensure_ticket_counter_at_least, max_found)

                spec_role = await get_or_create_spec_role(guild, self.db)
                if spec_role:
                    await sync_spec_role_to_tickets(guild, spec_role, self.db)
                if getattr(Config, "PANEL_CHANNEL_ID", 0):
                    p_ch = guild.get_channel(Config.PANEL_CHANNEL_ID)
                    if isinstance(p_ch, discord.TextChannel):
                        await _ensure_parent_allows_thread_messages(p_ch, guild, self.db)
            except Exception as e:
                logger.debug("Ошибка авто-инициализации в %s: %s", guild.name, e)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Discord не позволяет удалять уведомления о составе ветки.
        if message.type in _THREAD_MEMBERSHIP_NOTICES:
            return

        if message.author.bot or not message.guild or not isinstance(message.channel, (discord.TextChannel, discord.Thread)):
            return

        ch_id = message.channel.id
        now_mono = time.monotonic()
        cached_until = self._non_ticket_cache.get(ch_id)
        if cached_until is not None and now_mono < cached_until:
            return

        try:
            if await _async_db_call(self.db.is_ticket_channel, ch_id):
                self._non_ticket_cache.pop(ch_id, None)
                await _async_db_call(self.db.update_ticket_activity, ch_id)
                if is_mod_or_admin(message):
                    await _async_db_call(self.db.update_ticket_meta, ch_id, staff_replied=1)

                # Умный автоответ в тикетах для сообщений от игроков (не персонала и не команд)
                content = (message.content or "").strip()
                if content and not content.startswith(tuple(Config.COMMAND_PREFIXES)) and not is_mod_or_admin(message):
                    match = await _async_db_call(self.db.find_matching_auto_reply, content)
                    if match:
                        rule = match["rule"]
                        r_id = int(rule["id"])
                        cd_key = (ch_id, r_id)
                        if (now_mono - self._auto_reply_cooldowns.get(cd_key, 0.0)) >= 120.0:
                            self._auto_reply_cooldowns[cd_key] = now_mono
                            if len(self._auto_reply_cooldowns) > 1000:
                                self._auto_reply_cooldowns.clear()
                            pct = int(round(match["score"] * 100))
                            emb = discord.Embed(
                                title="Быстрая подсказка • Vanilla Land",
                                description=rule["response_text"],
                                color=Colors.INDIGO,
                            )
                            emb.set_footer(text=f"Автоответ #{r_id} (совпадение {pct}%) • Если вопрос не решён, дождитесь ответа персонала")
                            try:
                                await message.reply(embed=emb, mention_author=False)
                            except Exception as send_err:
                                logger.debug("Ticket auto-reply send failed in %s: %s", ch_id, send_err)
            else:
                if len(self._non_ticket_cache) >= 2048:
                    self._non_ticket_cache.clear()
                self._non_ticket_cache[ch_id] = now_mono + 60.0
        except sqlite3.Error as err:
            logger.warning("Ошибка SQLite при обновлении активности канала %s: %s", ch_id, err)

    @tasks.loop(hours=1)
    async def auto_close_task(self):
        try:
            tickets = await _async_db_call(self.db.get_all_active_tickets)
        except sqlite3.Error as err:
            logger.error("Ошибка чтения активных тикетов в auto_close_task: %s", err)
            return

        now = get_msk_now()
        timeout = timedelta(hours=Config.AUTO_CLOSE_HOURS)

        for row in tickets:
            ch_id, user_id, user_name, last_act_str, created = row
            if ch_id in _CLOSING_CHANNELS:
                continue
            try:
                try:
                    channel = await _resolve_ticket_channel(ch_id, bot=self.bot)
                except discord.NotFound:
                    await _async_db_call(self.db.delete_ticket, ch_id)
                    continue
                except discord.HTTPException:
                    continue
                if channel is None:
                    continue
                if isinstance(channel, discord.Thread) and channel.archived and channel.locked:
                    await _async_db_call(self.db.delete_ticket, ch_id)
                    continue

                target_time_str = last_act_str or created
                if target_time_str:
                    last_act = datetime.strptime(target_time_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=MSK)
                    if now - last_act > timeout:
                        await close_ticket_process(
                            self.bot,
                            self.db,
                            channel,
                            "Авто-закрытие",
                            f"Неактивность более {Config.AUTO_CLOSE_HOURS}ч",
                        )
            except Exception as e:
                logger.error("Ошибка авто-закрытия %s: %s", ch_id, e)

    @auto_close_task.before_loop
    async def before_auto_close_task(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def ticket_sla_task(self):
        """SLA-контроль: через 2 часа повторный пинг, через 4 часа автосмена и кик старых ответственных."""
        try:
            sla_rows = await _async_db_call(self.db.get_tickets_for_sla)
        except sqlite3.Error as err:
            logger.debug("Ошибка чтения SLA-тикетов: %s", err)
            return

        now = get_msk_now()
        for meta in sla_rows:
            ch_id = int(meta["dc_channel_id"])
            try:
                created_str = meta.get("created_at")
                if not created_str:
                    continue
                created_dt = datetime.strptime(created_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=MSK)
                elapsed_min = (now - created_dt).total_seconds() / 60.0
                stage = int(meta.get("sla_stage") or 0)

                channel = self.bot.get_channel(ch_id)
                if channel is None:
                    for g in self.bot.guilds:
                        channel = g.get_channel_or_thread(ch_id)
                        if channel is not None:
                            break
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(ch_id)
                    except (discord.NotFound, discord.HTTPException):
                        continue
                if not isinstance(channel, (discord.TextChannel, discord.Thread)) or (
                    isinstance(channel, discord.Thread) and channel.archived
                ):
                    continue

                if stage == 0 and elapsed_min >= 120:
                    topic_key = await _ticket_topic_for_ping(self.db, channel.guild.id, ch_id, meta.get("topic"))
                    assigned = [discord.Object(id=uid) for uid in (meta.get("assigned_mod_id"), meta.get("assigned_spec_id")) if uid]
                    await _send_ticket_ping(
                        channel, channel.guild, self.db, topic_key, assigned,
                        text="Обращение ожидает ответа персонала уже 2 часа.",
                    )
                    await _async_db_call(self.db.update_ticket_meta, ch_id, sla_stage=1)

                elif stage == 1 and elapsed_min >= 240:
                    old_mod_id = meta.get("assigned_mod_id")
                    old_spec_id = meta.get("assigned_spec_id")
                    author_id = int(meta.get("user_id") or 0)
                    spec_role = await get_or_create_spec_role(channel.guild, self.db)
                    open_counts = await _async_db_call(self.db.get_staff_open_ticket_counts)
                    duty = (await _get_staff_rotation(self.db, channel.guild.id)).get("duty", {})
                    exclude_ids: set[int] = set()
                    if old_mod_id:
                        exclude_ids.add(int(old_mod_id))
                    if old_spec_id:
                        exclude_ids.add(int(old_spec_id))

                    new_mod, new_spec = pick_random_staff_for_ticket(
                        channel.guild,
                        spec_role,
                        author_id,
                        open_counts=open_counts,
                        exclude_ids=exclude_ids,
                        duty=duty,
                    )
                    if not new_mod and not new_spec:
                        continue
                    new_mod_id = new_mod.id if new_mod else old_mod_id
                    new_spec_id = new_spec.id if new_spec else old_spec_id
                    await _async_db_call(
                        self.db.update_ticket_meta,
                        ch_id,
                        assigned_mod_id=new_mod_id,
                        assigned_spec_id=new_spec_id,
                        sla_stage=2,
                    )

                    if isinstance(channel, discord.Thread):
                        keep_ids = {author_id}
                        if new_mod_id:
                            keep_ids.add(int(new_mod_id))
                        if new_spec_id:
                            keep_ids.add(int(new_spec_id))
                        for old_uid in (old_mod_id, old_spec_id):
                            if old_uid and int(old_uid) not in keep_ids:
                                try:
                                    await channel.remove_user(discord.Object(id=int(old_uid)))
                                except discord.HTTPException:
                                    pass
                        for m_add in (new_mod, new_spec):
                            if m_add is not None:
                                try:
                                    await channel.add_user(m_add)
                                except discord.HTTPException:
                                    pass

                    topic_key = await _ticket_topic_for_ping(self.db, channel.guild.id, ch_id, meta.get("topic"))
                    await _send_ticket_ping(
                        channel, channel.guild, self.db, topic_key, [m for m in (new_mod, new_spec) if m is not None],
                        text="Ответственные не ответили в течение 4 часов — назначены новые сотрудники.",
                    )

                    if meta.get("log_message_id"):
                        log_ch = await get_ticket_log_channel(self.bot, self.db)
                        if log_ch:
                            try:
                                log_msg = await log_ch.fetch_message(int(meta["log_message_id"]))
                                updated_embed = build_ticket_log_embed(
                                    guild=channel.guild,
                                    ticket_num=meta.get("ticket_num") or 0,
                                    topic_label=meta.get("topic") or "Обращение",
                                    channel_display=channel.mention,
                                    author_id=meta.get("user_id"),
                                    author_name=meta.get("user_name"),
                                    mod_id=new_mod_id,
                                    spec_id=new_spec_id,
                                    form_summary=meta.get("form_summary"),
                                    status="open",
                                )
                                await log_msg.edit(embed=updated_embed, view=None)
                            except Exception:
                                pass
            except Exception as sla_err:
                logger.debug("Ошибка в ticket_sla_task для %s: %s", ch_id, sla_err)

    @ticket_sla_task.before_loop
    async def before_ticket_sla_task(self):
        await self.bot.wait_until_ready()

    @commands.command(name="transfer", aliases=["передать", "передать_тикет"])
    async def transfer_ticket_cmd(self, ctx: commands.Context):
        if not isinstance(ctx.author, discord.Member) or not _can_transfer_ticket(ctx.author, ctx.guild):
            return await ctx.send(
                "Передавать тикет могут только модераторы и администраторы (спекам передача недоступна).",
                ephemeral=True,
            )
        if not ctx.guild or not isinstance(ctx.channel, (discord.TextChannel, discord.Thread)):
            return await ctx.send("Команда доступна только внутри активного тикета.", ephemeral=True)
        if not await _async_db_call(self.db.is_ticket_channel, ctx.channel.id):
            return await ctx.send("Команда доступна только внутри активного тикета.", ephemeral=True)
        _ok, msg = await transfer_ticket_staff(self.bot, self.db, ctx.guild, ctx.channel, ctx.author)
        await ctx.send(msg, ephemeral=True)

    @commands.command(name="ticket_close_mode", aliases=["режим_закрытия_тикетов"])
    @commands.has_permissions(administrator=True)
    async def ticket_close_mode_cmd(self, ctx: commands.Context, mode: Optional[str] = None):
        if not mode:
            cur = await get_ticket_close_mode(self.db)
            return await ctx.send(
                f"Текущий режим закрытия веток тикетов: **`{cur}`** (`archive` — архивировать, `delete` — удалять)."
            )
        clean = mode.strip().lower()
        if clean not in ("archive", "delete"):
            return await ctx.send("Укажите `archive` (архивация) или `delete` (удаление).")
        await _async_db_call(self.db.set_setting, "ticket_close_mode", clean)
        await ctx.send(f"Режим закрытия веток тикетов переключён на **`{clean}`**.")

    # --- СОЗДАНИЕ ТИКЕТА ---
    @commands.hybrid_command(
        name="ticket",
        aliases=["тикет", "обращение", "поддержка", "создать_тикет"],
        description="Создать новое обращение в службу поддержки",
    )
    async def ticket_cmd(self, ctx: commands.Context):
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return await ctx.send("Команда доступна только на сервере.", ephemeral=True)

        if self.db.is_ticket_channel(ctx.channel.id):
            return await ctx.send("Вы уже находитесь внутри обращения.", ephemeral=True)

        block_msg = await _check_user_can_create_ticket(ctx.guild, ctx.author, self.db, self.bot)
        if block_msg:
            return await ctx.send(block_msg, ephemeral=True)

        fallback = ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None
        topics = _topic_menu(await _async_db_call(self.db.get_setting, _topics_key(ctx.guild.id)))
        view = TicketTopicView(self.db, fallback, topics)
        await ctx.send("Выберите тему обращения из списка ниже:", view=view, ephemeral=True)

    # --- ЗАКРЫТИЕ ТИКЕТА ---
    @commands.hybrid_command(name="close", aliases=["закрыть", "клоз"], description="Закрыть текущее обращение")
    @app_commands.describe(reason="Причина закрытия тикета")
    async def close_cmd(self, ctx: commands.Context, *, reason: Optional[str] = "Не указана"):
        if not await _async_db_call(self.db.is_ticket_channel, ctx.channel.id):
            return await ctx.send("Эта команда доступна только внутри активного тикета.", ephemeral=True, delete_after=5)

        if not can_manage_ticket(ctx, self.db):
            return await ctx.send("Закрывать обращение может только его создатель или персонал.", ephemeral=True)

        if ctx.channel.id in _CLOSING_CHANNELS:
            return await ctx.send("Обращение уже закрывается.", ephemeral=True)

        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        actual_reason = reason or "Не указана"
        actor_label = f"сотрудником **{ctx.author.name}**" if is_mod_or_admin(ctx) else f"автором **{ctx.author.name}**"
        try:
            await ctx.send(f"Закрытие обращения {actor_label}...", ephemeral=bool(ctx.interaction))
        except discord.HTTPException:
            pass
        if isinstance(ctx.channel, (discord.TextChannel, discord.Thread)):
            error = await close_ticket_process(self.bot, self.db, ctx.channel, ctx.author.name, actual_reason)
            if error and ctx.interaction:
                await _safe_send_interaction(ctx.interaction, error, ephemeral=True)
            elif error:
                await ctx.send(error)

    # --- ДОБАВИТЬ УЧАСТНИКА В ТИКЕТ (МОЖЕТ И АВТОР ТИКЕТА) ---
    @commands.hybrid_command(name="add", aliases=["добавить"], description="Добавить пользователя в текущий тикет")
    @app_commands.describe(member="Пользователь для добавления")
    async def add_user_cmd(self, ctx: commands.Context, member: discord.Member):
        if not await _async_db_call(self.db.is_ticket_channel, ctx.channel.id):
            return await ctx.send("Команда доступна только внутри активного тикета.", ephemeral=True, delete_after=5)

        if not can_manage_ticket(ctx, self.db):
            return await ctx.send("Управлять участниками тикета может только его создатель или персонал.", ephemeral=True)

        if isinstance(ctx.channel, discord.Thread):
            try:
                await ctx.channel.add_user(member)
                await _ensure_member_can_write_in_ticket(member, ctx.guild, self.db)
                await ctx.send(member.mention, allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False, replied_user=False))
                await send_ticket_log(
                    self.bot,
                    self.db,
                    title=f"Участник добавлен • #{ctx.channel.name}",
                    color=Colors.DARK,
                    fields=[
                        ("Обращение", ctx.channel.mention, True),
                        ("Добавил", ctx.author.mention, True),
                        ("Участник", f"{member.mention} (`{member.id}`)", True),
                    ],
                    guild=ctx.guild,
                )
            except discord.Forbidden:
                await alert_ticket_issue(ctx.guild, self.db, f"thread-add:{ctx.channel.parent_id}", f"<#{ctx.channel.parent_id}>: Discord запретил добавление в ветку тикета. Проверьте управление ветками и видимость родительского канала.")
                await ctx.send("Недостаточно прав для добавления участника в эту ветку.", ephemeral=True)
            except discord.HTTPException as err:
                logger.warning("Ошибка добавления участника в ветку %s: %s", ctx.channel.id, err)
                await ctx.send("Не удалось добавить пользователя в обращение.", ephemeral=True)
        elif isinstance(ctx.channel, discord.TextChannel):
            try:
                await ctx.channel.set_permissions(member, view_channel=True, send_messages=True, attach_files=True, read_message_history=True)
                await _ensure_member_can_write_in_ticket(member, ctx.guild, self.db)
                await ctx.send(f"Пользователь {member.mention} добавлен в обращение.")
            except discord.Forbidden:
                await ctx.send("Недостаточно прав для изменения доступа в этом канале.", ephemeral=True)
            except discord.HTTPException as err:
                logger.warning("Ошибка добавления участника в тикет %s: %s", ctx.channel.id, err)
                await ctx.send("Не удалось добавить пользователя в обращение.", ephemeral=True)

    # --- ИСКЛЮЧИТЬ УЧАСТНИКА ИЗ ТИКЕТА (МОЖЕТ И АВТОР ТИКЕТА) ---
    @commands.hybrid_command(name="remove", aliases=["удалить", "исключить"], description="Исключить пользователя из текущего тикета")
    @app_commands.describe(member="Пользователь для удаления")
    async def remove_user_cmd(self, ctx: commands.Context, member: discord.Member):
        if not await _async_db_call(self.db.is_ticket_channel, ctx.channel.id):
            return await ctx.send("Команда доступна только внутри активного тикета.", ephemeral=True, delete_after=5)

        if not can_manage_ticket(ctx, self.db):
            return await ctx.send("Управлять участниками тикета может только его создатель или персонал.", ephemeral=True)

        if ctx.guild and ctx.guild.me and member.id == ctx.guild.me.id:
            return await ctx.send("Нельзя исключить бота из обращения.", ephemeral=True)

        # Нельзя удалить создателя тикета
        creator_id = await _async_db_call(self.db.get_ticket_user_id, ctx.channel.id)
        if member.id == creator_id:
            return await ctx.send("Нельзя исключить автора тикета.", ephemeral=True)

        if isinstance(ctx.channel, discord.Thread):
            try:
                await ctx.channel.remove_user(member)
                await ctx.send(f"Пользователь {member.mention} исключен из обращения.")
                await send_ticket_log(
                    self.bot,
                    self.db,
                    title=f"Участник исключён • #{ctx.channel.name}",
                    color=Colors.YELLOW,
                    fields=[
                        ("Обращение", ctx.channel.mention, True),
                        ("Исключил", ctx.author.mention, True),
                        ("Участник", f"{member.mention} (`{member.id}`)", True),
                    ],
                    guild=ctx.guild,
                )
            except discord.Forbidden:
                await ctx.send("Недостаточно прав для исключения участника из этой ветки.", ephemeral=True)
            except discord.HTTPException as err:
                logger.warning("Ошибка исключения участника из ветки %s: %s", ctx.channel.id, err)
                await ctx.send("Не удалось исключить пользователя из обращения.", ephemeral=True)
        elif isinstance(ctx.channel, discord.TextChannel):
            try:
                await ctx.channel.set_permissions(member, overwrite=None)
                await ctx.send(f"Пользователь {member.mention} исключен из обращения.")
            except discord.Forbidden:
                await ctx.send("Недостаточно прав для изменения доступа в этом канале.", ephemeral=True)
            except discord.HTTPException as err:
                logger.warning("Ошибка исключения участника из тикета %s: %s", ctx.channel.id, err)
                await ctx.send("Не удалось исключить пользователя из обращения.", ephemeral=True)

    # --- ПЕРЕИМЕНОВАНИЕ ТИКЕТА ---
    @commands.hybrid_command(name="rename", aliases=["переименовать"], description="Переименовать текущий тикет")
    @app_commands.describe(new_name="Новое название канала тикета")
    async def rename_ticket_cmd(self, ctx: commands.Context, *, new_name: str):
        if not self.db.is_ticket_channel(ctx.channel.id):
            return await ctx.send("Команда доступна только внутри активного тикета.", ephemeral=True, delete_after=5)

        if not can_manage_ticket(ctx, self.db):
            return await ctx.send("Переименовывать тикет может только его создатель или персонал.", ephemeral=True)

        clean_name = re.sub(r"[^a-zа-яё0-9\-_]", "-", new_name.strip().lower()).strip("-")[:32]
        if not clean_name:
            return await ctx.send("Укажите корректное название (буквы или цифры).", ephemeral=True)

        try:
            old_name = ctx.channel.name
            await ctx.channel.edit(name=clean_name)
            await ctx.send(f"Канал переименован: `#{old_name}` ➔ `#{clean_name}`")
        except Exception as e:
            await ctx.send(f"Ошибка переименования: {e}", ephemeral=True)

    # --- СПИСОК АКТИВНЫХ ТИКЕТОВ ---
    @commands.hybrid_command(name="history", aliases=["история"], description="Список всех активных обращений")
    async def history_cmd(self, ctx: commands.Context):
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только персоналу.", ephemeral=True)
        interaction = ctx.interaction
        if interaction is None:
            return await ctx.send("Для приватного списка активных обращений используйте `/history`.")
        if not await _safe_defer(interaction):
            return

        tickets = await _async_db_call(self.db.get_all_active_tickets)
        embed = AG.embed(
            title="Активные обращения • Vanilla Land",
            footer=f"Всего открыто: {len(tickets)}",
        )

        if not tickets:
            embed.description = "В данный момент нет открытых обращений."
            return await _safe_send_interaction(interaction, embed=embed)

        lines = []
        for ch_id, _u_id, u_name, last_act, _created in tickets:
            channel = self.bot.get_channel(ch_id)
            ch_mention = channel.mention if channel else f"`#{ch_id}` (не в кэше)"
            lines.append(f"• {ch_mention} — {u_name} | Посл. активность: `{last_act}`")

        embed.description = "\n".join(lines[:25])
        await _safe_send_interaction(interaction, embed=embed)

    @commands.hybrid_command(name="ticket_duty", description="Установить свою доступность для назначения на тикеты")
    @commands.guild_only()
    @app_commands.choices(state=[
        app_commands.Choice(name="На смене — получать тикеты в приоритете", value="active"),
        app_commands.Choice(name="Пауза — не получать новые назначения", value="pause"),
        app_commands.Choice(name="Обычная очередь", value="auto"),
    ])
    async def ticket_duty_cmd(self, ctx: commands.Context, state: Optional[str] = None):
        guild = ctx.guild
        if guild is None or not isinstance(ctx.author, discord.Member):
            return await ctx.send("Настройка смены доступна персоналу на сервере.", ephemeral=True)
        if not is_mod_or_admin(ctx):
            raw = await _async_db_call(self.db.get_setting, _topics_key(guild.id))
            role_ids = {role.id for role in ctx.author.roles}
            if not any(topic.get("role_id") in role_ids for topic in _topic_menu(raw).values()):
                return await ctx.send("Настройка смены доступна только сотрудникам поддержки.", ephemeral=True)

        labels = {"active": "На смене", "pause": "Пауза", "auto": "Обычная очередь"}
        if state is not None and state not in labels:
            return await ctx.send("Укажите `active`, `pause` или `auto`.", ephemeral=True)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        member_key = str(ctx.author.id)
        async with _STAFF_ASSIGN_LOCK:
            history = await _get_staff_rotation(self.db, guild.id)
            duty = history.setdefault("duty", {})
            if state is not None:
                if state == "auto":
                    duty.pop(member_key, None)
                else:
                    duty[member_key] = state
                await _async_db_call(self.db.set_setting, _staff_rotation_key(guild.id), json.dumps(history))
            current = duty.get(member_key, "auto")
        await ctx.send(f"Ваша смена в тикетах: **{labels[current]}**.", ephemeral=True)

    # --- БЛОКИРОВКА СОЗДАНИЯ ТИКЕТОВ (TICKETBAN) ---
    @commands.hybrid_command(name="ticketban", aliases=["тикетбан", "чстикетов"], description="Запретить пользователю создавать тикеты")
    @app_commands.describe(target="Пользователь (@упоминание или ID)", reason="Причина блокировки")
    async def ticket_ban_cmd(self, ctx: commands.Context, target: discord.User, *, reason: Optional[str] = "Не указана"):
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только персоналу сервера.", ephemeral=True)

        actual_reason = reason or "Не указана"
        self.db.add_ticket_blacklist(target.id, actual_reason, ctx.author.name)

        embed = AG.mod_action(
            action="Блокировка тикетов",
            target_str=f"{target.mention} (`{target.id}`)",
            moderator_str=ctx.author.mention,
            reason=actual_reason,
            color=Colors.RED,
            icon=target.display_avatar.url,
        )
        await ctx.send(embed=embed)

    # --- РАЗБЛОКИРОВКА СОЗДАНИЯ ТИКЕТОВ (TICKETUNBAN) ---
    @commands.hybrid_command(name="ticketunban", aliases=["тикетразбан"], description="Снять запрет на создание тикетов")
    @app_commands.describe(target="Пользователь (@упоминание или ID)")
    async def ticket_unban_cmd(self, ctx: commands.Context, target: discord.User):
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только персоналу сервера.", ephemeral=True)

        if not self.db.is_ticket_blacklisted(target.id):
            return await ctx.send(f"Пользователь {target.mention} не находится в черном списке тикетов.", ephemeral=True)

        self.db.remove_ticket_blacklist(target.id)

        embed = AG.mod_action(
            action="Разблокировка тикетов",
            target_str=f"{target.mention} (`{target.id}`)",
            moderator_str=ctx.author.mention,
            reason="Досрочная разблокировка доступа к тикетам",
            color=Colors.GREEN,
            icon=target.display_avatar.url,
        )
        await ctx.send(embed=embed)

    # --- СОЗДАНИЕ ПАНЕЛИ (ТОЛЬКО ДЛЯ АДМИНА) ---
    @commands.command(name="ticket_panel", aliases=["панель_тикетов", "тикет_панель"])
    @commands.has_permissions(administrator=True)
    async def send_ticket_panel(self, ctx: commands.Context):
        if Config.PANEL_CHANNEL_ID and ctx.channel.id != Config.PANEL_CHANNEL_ID:
            return await ctx.send(f"Панель можно создать только в канале: <#{Config.PANEL_CHANNEL_ID}>", delete_after=5)

        guild_icon = ctx.guild.icon.url if ctx.guild and ctx.guild.icon else None
        embed = AG.embed(
            title="Служба поддержки • Vanilla Land",
            description=(
                "Возникли трудности или есть вопрос к администрации?\n"
                "Нажмите кнопку ниже, чтобы создать обращение."
            ),
            footer="Vanilla Land • Поддержка",
            footer_icon=guild_icon,
            thumbnail=guild_icon,
        )
        await ctx.send(embed=embed, view=OpenTicketPanel(self.db))
        try:
            await ctx.message.delete()
        except Exception:
            pass

    @commands.hybrid_command(name="ticket_topics", aliases=["темы_тикетов"], description="Настроить формы, порядок и ответственных тем тикетов")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def ticket_topics_cmd(self, ctx: commands.Context, key: Optional[str] = None):
        raw = await _async_db_call(self.db.get_setting, _topics_key(ctx.guild.id))
        topics = _topic_menu(raw)
        if key is None:
            lines = [f"{idx}. `{code}` — {meta['label']}" for idx, (code, meta) in enumerate(topics.items(), 1)]
            lines.append("Редактирование или создание: `/ticket_topics key:код_темы`.")
            return await ctx.send("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", key) or (key not in topics and len(topics) >= 25):
            return await ctx.send("Код темы: латинские буквы, цифры, дефис или подчёркивание (до 24 символов). Максимум 25 тем.", ephemeral=True)
        await ctx.send(f"Редактор темы `{key}`.", view=TicketTopicEditor(ctx.author.id, self.db, key, raw, topics), ephemeral=True)

    # --- НАСТРОЙКА И СИНХРОНИЗАЦИЯ РОЛИ СПЕКА ---
    @commands.hybrid_command(
        name="spec_role",
        aliases=["роль_спека", "создать_спека", "sync_spec", "спек"],
        description="Настройка и синхронизация роли Спек (наблюдатель тикетов)",
    )
    @app_commands.describe(role="Опционально: роль для назначения спеком (если не указана — создаст или найдет автоматически)")
    @commands.has_permissions(administrator=True)
    async def spec_role_cmd(self, ctx: commands.Context, role: Optional[discord.Role] = None):
        if not ctx.guild:
            return await ctx.send("Команда доступна только на сервере.", ephemeral=True)

        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        if role:
            self.db.set_setting("spec_role_id", str(role.id))
            Config.SPEC_ROLE_ID = role.id
            spec_role = role
            action_desc = f"Назначена роль: {role.mention} `(ID: {role.id})`"
        else:
            spec_role = await get_or_create_spec_role(ctx.guild, self.db)
            if not spec_role:
                return await ctx.send("Не удалось найти или создать роль спека. Проверьте права бота (Управление ролями).", ephemeral=True)
            action_desc = f"Используется роль: {spec_role.mention} `(ID: {spec_role.id})`"

        await sync_spec_role_to_tickets(ctx.guild, spec_role, self.db)

        embed = discord.Embed(
            title="Роль Спека (Наблюдателя тикетов) • Vanilla Land",
            description=(
                f"{action_desc}\n\n"
                "Права на просмотр и ответы в тикетах успешно синхронизированы для категории и всех активных обращений."
            ),
            color=discord.Color.from_rgb(0, 180, 216),
        )
        embed.set_footer(text="Vanilla Land • Поддержка")
        await ctx.send(embed=embed, ephemeral=True)

    # --- РОЛИ, КОТОРЫЕ ПИНГУЮТСЯ В ТИКЕТАХ (ВЛАДЕЛЕЦ) ---
    @commands.hybrid_command(
        name="ticket_ping_role",
        aliases=["роль_пинга", "ticket_ping", "пинг_тикет"],
        description="Управление ролями, которые пингуются в новых тикетах (владелец/админ)",
    )
    @app_commands.describe(
        action="add / remove / list / clear",
        role="Роль для add или remove",
    )
    async def ticket_ping_role_cmd(
        self,
        ctx: commands.Context,
        action: str = "list",
        role: Optional[discord.Role] = None,
    ):
        if not ctx.guild:
            return await ctx.send("Команда доступна только на сервере.", ephemeral=True)

        allowed = ctx.author.id == ctx.guild.owner_id
        if not allowed and isinstance(ctx.author, discord.Member):
            allowed = ctx.author.guild_permissions.administrator
        if not allowed:
            try:
                allowed = await self.bot.is_owner(ctx.author)
            except Exception:
                allowed = False
        if not allowed:
            return await ctx.send(
                "Только владелец сервера (или администратор) может менять роли пинга в тикетах.",
                ephemeral=True,
            )

        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        act = (action or "list").strip().lower()
        raw_saved = None
        try:
            raw_saved = self.db.get_setting("ticket_ping_role_ids")
        except Exception:
            raw_saved = None
        current_ids = get_ticket_ping_role_ids(self.db)

        def _save(ids: list[int]) -> None:
            self.db.set_setting("ticket_ping_role_ids", ",".join(str(i) for i in ids))

        if act in ("add", "добавить", "+"):
            if not role:
                return await ctx.send("Укажите роль: `!ticket_ping_role add @роль`", ephemeral=True)
            if role.id in current_ids:
                return await ctx.send(f"Роль {role.mention} уже пингуется в тикетах.", ephemeral=True)
            ids = current_ids + [role.id]
            _save(ids)
            # Даём доступ к уже открытым тикетам (без повторного пинга)
            updated = 0
            for row in self.db.get_all_active_tickets():
                ch = self.bot.get_channel(row[0])
                if isinstance(ch, discord.TextChannel):
                    try:
                        await ch.set_permissions(
                            role,
                            view_channel=True,
                            send_messages=True,
                            attach_files=True,
                            read_message_history=True,
                            reason=f"Роль пинга тикетов добавлена ({ctx.author.name})",
                        )
                        updated += 1
                    except Exception:
                        pass
            embed = AG.embed(
                title="Роль пинга тикетов добавлена",
                description=(
                    f"{role.mention} будет пинговаться в новых тикетах.\n"
                    f"Доступ выдан в активных тикетах: **{updated}**.\n\n"
                    f"Всего ролей пинга: **{len(ids)}**"
                ),
                color=Colors.GREEN,
            )
            return await ctx.send(embed=embed, ephemeral=True)

        if act in ("remove", "убрать", "удалить", "-"):
            if not role:
                return await ctx.send("Укажите роль: `!ticket_ping_role remove @роль`", ephemeral=True)
            if role.id not in current_ids:
                return await ctx.send(f"Роль {role.mention} не настроена для пинга в тикетах.", ephemeral=True)
            ids = [i for i in current_ids if i != role.id]
            _save(ids)
            note = ""
            if role.id in Config.MOD_ROLE_IDS:
                note = "\n*Роль остаётся в MOD_ROLE_IDS — доступ к тикетам у неё сохранится.*"
            embed = AG.embed(
                title="Роль пинга тикетов убрана",
                description=(
                    f"{role.mention} больше не будет пинговаться в новых тикетах.\n"
                    f"Осталось ролей пинга: **{len(ids)}**.{note}"
                ),
                color=Colors.YELLOW,
            )
            return await ctx.send(embed=embed, ephemeral=True)

        if act in ("clear", "сброс", "очистить"):
            _save([])
            return await ctx.send(
                "Роли пинга тикетов очищены: новые тикеты создаются без пинга ролей.",
                ephemeral=True,
            )

        # list / menu
        view = TicketPingConfigView(self.db, ctx.guild, ctx.author.id)
        await ctx.send(embed=view.build_embed(), view=view, ephemeral=True)

    @commands.hybrid_command(
        name="ticket_history",
        aliases=["история_тикетов", "тикеты_история"],
        description="Показать историю последних обращений (тикет, пользователь, статус, дата)",
    )
    async def ticket_history_cmd(self, ctx: commands.Context, limit: int = 10):
        interaction = ctx.interaction
        if interaction is None:
            return await ctx.send("История обращений доступна через `/ticket_history`.")
        if not is_mod_or_admin(ctx):
            return await _safe_send_interaction(interaction, "Эта команда доступна только персоналу сервера.")
        if not await _safe_defer(interaction):
            return

        limit = max(1, min(limit, 25))
        history = await _async_db_call(self.db.get_ticket_history, limit)
        if not history:
            return await _safe_send_interaction(interaction, "История обращений в базе данных пуста.")

        lines = []
        for h in history:
            num = h.get("ticket_num", 0)
            status_emoji = "🟢 Открыт" if h.get("status") == "open" else "🔴 Закрыт"
            u_name = h.get("user_name", "Неизвестен")
            u_id = h.get("user_id", 0)
            c_at = h.get("created_at", "")
            cl_by = h.get("closed_by") or ""
            reason = h.get("close_reason") or ""

            details = f"• **#тикет-{num:03d}** | {status_emoji} | {u_name} (`{u_id}`)\n  Создан: `{c_at}`"
            if cl_by:
                details += f" | Закрыл: **{cl_by}** (`{reason}`)"
            lines.append(details)

        embed = AG.embed(
            title="История обращений в поддержку",
            description="\n\n".join(lines),
            color=Colors.BLUE,
            footer=f"Vanilla Land • Показано {len(history)} последних тикетов",
        )
        await _safe_send_interaction(interaction, embed=embed)

    @commands.hybrid_command(
        name="user_tickets",
        aliases=["тикеты_юзера", "тикеты_игрока", "tickets_user", "проверить_тикеты"],
        description="[Персонал] Показать все тикеты пользователя (по юзернейму или ID) и их содержимое",
    )
    @app_commands.describe(user="Discord @упоминание, ID или юзернейм пользователя")
    async def user_tickets_cmd(self, ctx: commands.Context, *, user: str):
        interaction = ctx.interaction
        if interaction is None:
            return await ctx.send("История пользователя доступна через `/user_tickets`.")
        if not is_mod_or_admin(ctx):
            return await _safe_send_interaction(interaction, "Эта команда доступна только персоналу сервера.")
        if not await _safe_defer(interaction):
            return

        raw = (user or "").strip()
        if not raw:
            return await _safe_send_interaction(interaction, "Укажите `@упоминание`, Discord ID или юзернейм пользователя.")

        clean_id = raw.strip("<@!>").strip()
        target_id: Optional[int] = None
        target_label = raw

        if clean_id.isdigit():
            target_id = int(clean_id)
            u_obj = ctx.guild.get_member(target_id) if ctx.guild else None
            if not u_obj:
                u_obj = self.bot.get_user(target_id)
            if not u_obj:
                try:
                    u_obj = await self.bot.fetch_user(target_id)
                except Exception:
                    u_obj = None
            if u_obj:
                target_label = f"{u_obj.name}"
        elif ctx.guild:
            q_low = raw.lower().lstrip("@")
            matched = discord.utils.find(
                lambda m: m.name.lower() == q_low or m.display_name.lower() == q_low,
                ctx.guild.members,
            )
            if not matched:
                matched = discord.utils.find(
                    lambda m: q_low in m.name.lower() or q_low in m.display_name.lower(),
                    ctx.guild.members,
                )
            if matched:
                target_id = matched.id
                target_label = matched.name

        tickets = await _async_db_call(
            self.db.get_user_tickets,
            user_id=target_id,
            username=None if target_id is not None else raw.lstrip("@"),
            limit=25,
        )
        if not tickets and target_id is not None:
            # Fallback: если в старых записях user_name совпадает, но поиск шёл по ID — уже покрыто, а если не найдено:
            tickets = []

        if not tickets:
            return await _safe_send_interaction(interaction, f"У пользователя `{raw}` не найдено ни одного обращения в базе.")

        if not target_id and tickets[0].get("user_id"):
            target_id = tickets[0]["user_id"]
        if tickets[0].get("user_name") and target_label == raw and not clean_id.isdigit():
            target_label = tickets[0]["user_name"]

        view = UserTicketsView(tickets, target_label, target_id, ctx.guild)
        await _safe_send_interaction(interaction, embed=view.build_embed(), view=view)

    @commands.command(
        name="ticket_set_counter",
        aliases=["тикет_счетчик", "тикет_номер"],
    )
    @commands.has_permissions(administrator=True)
    async def ticket_set_counter_cmd(self, ctx: commands.Context, number: int):
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только администраторам.", ephemeral=True)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        val = await _async_db_call(self.db.set_ticket_counter, number)
        await ctx.send(f"Счётчик тикетов установлен на **{val}** (следующий тикет: `#тикет-{val + 1:03d}`).", ephemeral=True)

    @commands.hybrid_command(
        name="ticket_roles",
        aliases=["роли_тикетов", "тикет_роли"],
        description="[Персонал] Показать все роли, которые получают доступ или пинг в тикетах",
    )
    async def ticket_roles_cmd(self, ctx: commands.Context):
        if not ctx.guild:
            return await ctx.send("Команда доступна только на сервере.", ephemeral=True)
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только персоналу сервера.", ephemeral=True)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        guild = ctx.guild
        ping_ids = await _async_db_call(get_ticket_ping_role_ids, self.db)
        ping_lines = []
        for rid in ping_ids:
            r = guild.get_role(rid)
            ping_lines.append(f"• {r.mention} (`{rid}`)" if r else f"• *Удалённая роль* (`{rid}`)")

        mod_lines = []
        for rid in Config.MOD_ROLE_IDS:
            r = guild.get_role(rid)
            if r:
                smm_note = " — *не пингуется (СММ)*" if any(w in r.name.lower() for w in ("смм", "smm")) else ""
                mod_lines.append(f"• {r.mention} (`{rid}`){smm_note}")
            else:
                mod_lines.append(f"• *Не найдена на сервере* (`{rid}`)")

        spec_matches = [r for r in guild.roles if r.name.strip().lower() in SPEC_ROLE_NAMES]
        active_spec = get_spec_role(guild, self.db)
        spec_lines = []
        if active_spec:
            spec_lines.append(f"• Активная: {active_spec.mention} (`{active_spec.id}`)")
        else:
            spec_lines.append("• *Не найдена (будет создана при следующем тикете)*")
        if len(spec_matches) > 1:
            dup_str = ", ".join(f"{r.mention} (`{r.id}`)" for r in spec_matches)
            spec_lines.append(f"• **Найдены дубликаты ролей с таким названием:** {dup_str}")

        cat_roles_lines = []
        cat_id = Config.TICKETS_CATEGORY_ID
        saved_cat = await _async_db_call(self.db.get_setting, "tickets_category_id")
        if saved_cat and str(saved_cat).isdigit():
            cat_id = int(saved_cat)
        cat = guild.get_channel(cat_id) if cat_id else None
        if isinstance(cat, discord.CategoryChannel):
            for target_obj, ow in cat.overwrites.items():
                if isinstance(target_obj, discord.Role) and not target_obj.is_default():
                    if ow.view_channel is True:
                        cat_roles_lines.append(f"• {target_obj.mention} (`{target_obj.id}`)")

        embed = AG.embed(
            title="Роли доступа в тикетах • Vanilla Land",
            description="Список всех ролей, которые добавляются в права или пингуются при создании тикета.",
            color=Colors.INDIGO,
            footer="Управление: /ticket_ping_role и /spec_role",
        )
        embed.add_field(
            name="Роли пинга (ticket_ping_role)",
            value="\n".join(ping_lines) if ping_lines else "*Не заданы (пингуются роли модерации)*",
            inline=False,
        )
        embed.add_field(
            name="Роли модерации (MOD_ROLE_IDS)",
            value="\n".join(mod_lines) if mod_lines else "*Не заданы*",
            inline=False,
        )
        embed.add_field(
            name="Роль Спек",
            value="\n".join(spec_lines),
            inline=False,
        )
        if cat_roles_lines:
            embed.add_field(
                name=f"Роли в правах категории ({cat.name})",
                value="\n".join(cat_roles_lines),
                inline=False,
            )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(
        name="ticket_reply",
        aliases=["автоответ", "шаблон", "faq_rule", "snippet"],
        description="[Персонал] Настройка автоответов бота в тикетах (точные и похожие фразы)",
    )
    @app_commands.describe(
        action="Действие: add (добавить), list (список), remove (удалить), test (проверить фразу)",
        trigger="Ключевая фраза (можно несколько через |) или фраза для test / ID для remove",
        response="Текст ответа (если не указать при add — откроется удобная форма)",
        similarity="Порог похожести от 0.50 до 0.95 (по умолчанию 0.68)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Добавить правило (add)", value="add"),
            app_commands.Choice(name="Список правил (list)", value="list"),
            app_commands.Choice(name="Удалить по ID (remove)", value="remove"),
            app_commands.Choice(name="Протестировать фразу (test)", value="test"),
        ]
    )
    async def ticket_reply_cmd(
        self,
        ctx: commands.Context,
        action: Optional[str] = "list",
        trigger: Optional[str] = None,
        response: Optional[str] = None,
        similarity: Optional[float] = 0.68,
    ):
        if not is_mod_or_admin(ctx):
            return await ctx.send("Эта команда доступна только персоналу сервера.", ephemeral=True)

        act = (action or "list").strip().lower()
        if act == "add":
            if ctx.interaction and (not trigger or not response):
                await ctx.interaction.response.send_modal(TicketAutoReplyModal(self.db))
                return
            if not trigger or not response:
                return await ctx.send(
                    "Использование: `/ticket_reply add` (откроет форму) или `!ticket_reply add \"фраза1 | фраза2\" \"ответ\"`",
                    ephemeral=True,
                )
            thr = similarity if similarity is not None else 0.68
            rule_id = await _async_db_call(
                self.db.add_ticket_auto_reply, trigger, response, thr, ctx.author.name
            )
            embed = AG.success(
                f"Автоответ #{rule_id} добавлен",
                f"• **Триггер:** `{trigger}`\n• **Порог похожести:** `{int(round(thr * 100))}%`\n• **Ответ:**\n{response[:500]}",
            )
            return await ctx.send(embed=embed, ephemeral=True)

        if act == "remove":
            if not trigger or not str(trigger).strip().isdigit():
                return await ctx.send("Укажите числовой ID правила для удаления (смотрите `/ticket_reply list`).", ephemeral=True)
            deleted = await _async_db_call(self.db.delete_ticket_auto_reply, int(str(trigger).strip()))
            if deleted:
                return await ctx.send(f"Автоответ `#{trigger.strip()}` удалён.", ephemeral=True)
            return await ctx.send(f"Автоответ `#{trigger.strip()}` не найден.", ephemeral=True)

        if act == "test":
            if not trigger:
                return await ctx.send("Укажите фразу игрока в параметре `trigger` для проверки.", ephemeral=True)
            match = await _async_db_call(self.db.find_matching_auto_reply, trigger)
            if not match:
                return await ctx.send(f"Для фразы `{trigger}` подходящих шаблонов не найдено.", ephemeral=True)
            rule = match["rule"]
            pct = int(round(match["score"] * 100))
            embed = AG.embed(
                title=f"Совпадение найдено • Правило #{rule['id']} ({pct}%)",
                description=(
                    f"• **Фраза:** `{trigger}`\n"
                    f"• **Сработал вариант:** `{match['matched_variant']}`\n\n"
                    f"**Ответ бота:**\n{rule['response_text']}"
                ),
                color=Colors.GREEN,
            )
            return await ctx.send(embed=embed, ephemeral=True)

        # list
        rules = await _async_db_call(self.db.get_ticket_auto_replies)
        if not rules:
            return await ctx.send(
                "Список автоответов в тикетах пуст. Добавьте первый командой `/ticket_reply add`.",
                ephemeral=True,
            )
        lines = []
        for r in rules[:15]:
            preview = r["response_text"].replace("\n", " ")
            if len(preview) > 90:
                preview = preview[:87] + "..."
            lines.append(f"**#{r['id']}** (`{int(round(r['threshold']*100))}%`) — `{r['trigger_phrase']}`\n↳ {preview}")
        embed = AG.embed(
            title="Автоответы в тикетах • Vanilla Land",
            description="\n\n".join(lines),
            color=Colors.INDIGO,
            footer="Удалить: /ticket_reply remove <id> | Проверить: /ticket_reply test <фраза>",
        )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot or before.is_timed_out() or not after.is_timed_out():
            return
        tickets = await _async_db_call(self.db.get_user_tickets, user_id=after.id, limit=10)
        has_open = any(
            t.get("status") == "open"
            and t.get("dc_channel_id")
            and str(t["dc_channel_id"]).isdigit()
            and after.guild.get_channel_or_thread(int(t["dc_channel_id"])) is not None
            for t in tickets
        )
        if has_open:
            await _ensure_member_can_write_in_ticket(after, after.guild, self.db)


async def _ensure_member_can_write_in_ticket(member: discord.Member, guild: discord.Guild, db: DatabaseManager) -> bool:
    """Если участник в нативном Discord-таймауте, переводит его в роль мута, чтобы он мог писать в тикете."""
    if not isinstance(member, discord.Member) or not member.is_timed_out():
        return False

    from cogs.verification import get_mute_role

    mute_role = get_mute_role(guild, db)
    if not mute_role or not guild.me or guild.me.top_role <= mute_role:
        return False

    try:
        if mute_role not in member.roles:
            await member.add_roles(mute_role, reason="Доступ к тикету (сохранение мута через роль)")
        if not await _async_db_call(db.is_user_muted, member.id, guild.id):
            until = member.timed_out_until
            unmute_ts = until.timestamp() if until else (time.time() + 3600)
            await _async_db_call(db.save_mute, member.id, guild.id, unmute_ts, "Перенос таймаута в мут-роль для доступа к тикету")
        await member.timeout(None, reason="Доступ к тикету (мут сохранён через роль)")
        return True
    except discord.HTTPException as err:
        logger.warning("Не удалось перенести таймаут в роль мута для %s: %s", member.id, err)
        return False


async def setup(bot: commands.Bot):
    db: DatabaseManager = bot.db
    await bot.add_cog(TicketsCog(bot, db))
