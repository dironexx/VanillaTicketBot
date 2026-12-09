import asyncio
import logging
import sqlite3
import time

import discord

from config import Config


logger = logging.getLogger("VanillaBot.TicketDiagnostics")
_alert_until: dict[tuple[int, str], float] = {}
_alert_interval = 900

_parent_permissions = {
    "view_channel": "Смотреть канал",
    "create_private_threads": "Создавать приватные ветки",
    "send_messages_in_threads": "Отправлять сообщения в ветках",
    "read_message_history": "Читать историю сообщений",
    "manage_threads": "Управлять ветками (закрытие и обслуживание)",
    "manage_roles": "Управлять правами канала (доступ роли создателя)",
}


def ticket_alert_channel_id(db, guild_id: int) -> int:
    stored = db.get_setting(f"ticket_alert_channel_id:{guild_id}") if db is not None else None
    return int(stored) if stored and str(stored).isdigit() else Config.TICKET_ALERT_CHANNEL_ID


def role_issue(guild: discord.Guild, role: discord.Role | None) -> str | None:
    if role is None:
        return "роль не найдена"
    bot_member = guild.me
    if bot_member is None or not bot_member.guild_permissions.manage_roles:
        return "боту нужно право «Управлять ролями»"
    if role.managed or role.is_default():
        return "Discord не позволяет выдавать эту роль вручную"
    if bot_member.top_role <= role:
        return "поднимите роль бота выше этой роли"
    return None


def ticket_diagnostics_text(guild: discord.Guild | None, db) -> str:
    if guild is None or guild.me is None:
        return "Не удалось проверить сервер Discord."

    from cogs.verification import get_unverified_role, get_verified_role

    lines = []
    parent = guild.get_channel(Config.PANEL_CHANNEL_ID)
    if isinstance(parent, discord.TextChannel):
        perms = parent.permissions_for(guild.me)
        missing = [label for name, label in _parent_permissions.items() if not getattr(perms, name)]
        if missing:
            lines.append(f"{parent.mention}: нет прав — {', '.join(missing)}.")
        creator = guild.get_role(Config.TICKET_SUPERVISOR_ROLE_ID)
        if creator is None:
            lines.append("Роль создателя для просмотра всех тикетов не найдена.")
        else:
            access = parent.permissions_for(creator)
            if not (access.view_channel and access.manage_threads and access.read_message_history):
                lines.append(f"{creator.mention}: проверьте просмотр канала, историю и управление ветками в {parent.mention}.")
            if not creator.mentionable and not perms.mention_everyone:
                lines.append(f"{creator.mention}: для пинга разрешите упоминание роли или дайте боту право упоминать все роли в {parent.mention}.")
    else:
        lines.append("Канал `PANEL_CHANNEL_ID` не найден: нельзя проверить создание и добавление в ветки.")

    verified = get_verified_role(guild, db, remember=False)
    issue = role_issue(guild, verified)
    if issue:
        lines.append(f"Выдача роли верификации: {issue}.")
    unverified = get_unverified_role(guild, db)
    if unverified is not None and (issue := role_issue(guild, unverified)):
        lines.append(f"Снятие роли новичка: {issue}.")

    alerts = guild.get_channel(ticket_alert_channel_id(db, guild.id))
    if not isinstance(alerts, discord.TextChannel):
        lines.append("Канал алертов поддержки не найден на этом сервере.")
    else:
        perms = alerts.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages):
            lines.append(f"{alerts.mention}: бот не может отправлять алерты.")
    return "\n".join(lines) if lines else "Права на ветки, роли и канал алертов в порядке."


async def alert_ticket_issue(guild: discord.Guild, db, code: str, detail: str) -> None:
    now = time.monotonic()
    key = (guild.id, code)
    if _alert_until.get(key, 0) > now:
        return
    for expired in [item for item, deadline in _alert_until.items() if deadline <= now]:
        _alert_until.pop(expired)
    _alert_until[key] = now + _alert_interval
    try:
        channel_id = await asyncio.to_thread(ticket_alert_channel_id, db, guild.id)
        channel = guild.get_channel(channel_id)
        if channel is None and channel_id:
            channel = await guild.fetch_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            await channel.send(f"**Диагностика поддержки** • {detail}", allowed_mentions=discord.AllowedMentions.none())
    except (discord.DiscordException, sqlite3.Error) as err:
        logger.warning("Не удалось отправить алерт %s на сервере %s: %s", code, guild.id, err)
