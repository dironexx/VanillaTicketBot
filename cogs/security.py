import re
import aiohttp
import shutil
import asyncio
import gc
import json
import logging
import math
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Any

import discord
from discord import app_commands, ui
from discord.ext import commands

from config import Config
from database import DatabaseManager, get_msk_now_str
from design import Colors
from cogs.log_settings import log_enabled

logger = logging.getLogger("VanillaBot.Security")

LUCKPERMS_ALERT_CHANNEL_ID = 1550423651122155571




async def ping_http_url(url: str, timeout_sec: float = 2.0) -> str:
    """Реальный замер HTTP доступности и времени ответа веб-ресурса в миллисекундах"""
    if not url:
        return "*Не настроен*"
    t0 = time.perf_counter()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
                dur = round((time.perf_counter() - t0) * 1000)
                if resp.status == 200:
                    return f"200 OK ({dur} ms)"
                return f"HTTP {resp.status} ({dur} ms)"
    except asyncio.TimeoutError:
        return "Таймаут"
    except Exception:
        return "Недоступен"


async def ping_tcp_port(host: str, port: int, timeout_sec: float = 2.0) -> str:
    """Реальное открытие TCP-сокета для проверки доступности игрового порта снаружи"""
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout_sec)
        dur = round((time.perf_counter() - t0) * 1000)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return f"Открыт ({dur} ms)"
    except asyncio.TimeoutError:
        return "Таймаут"
    except Exception:
        return "Недоступен"

def get_bridge_cog(client_or_bot):
    """Надёжно находит ког моста Minecraft по имени класса, атрибуту или ключу"""
    if not client_or_bot:
        return None
    return (
        client_or_bot.get_cog("Мост Minecraft")
        or client_or_bot.get_cog("BridgeCog")
        or client_or_bot.get_cog("MinecraftBridge")
        or next((c for c in getattr(client_or_bot, "cogs", {}).values() if hasattr(c, "active_sockets")), None)
    )

def _admin_role_ids() -> set[int]:
    """ID ролей для security-команд: ADMIN_ROLE_IDS, иначе MOD_ROLE_IDS (без имён ролей)."""
    ids = set(getattr(Config, "ADMIN_ROLE_IDS", []) or [])
    return ids or set(Config.MOD_ROLE_IDS)


def is_tech_admin_or_owner(ctx: commands.Context) -> bool:
    """Проверяет права: владелец сервера, администратор или роль технического администратора (работает в каналах и ЛС)"""
    author = ctx.author
    guild = ctx.guild

    # Если команда вызвана в ЛС — ищем целевую гильдию через бота
    if guild is None and hasattr(ctx.bot, "get_guild") and Config.GUILD_ID:
        guild = ctx.bot.get_guild(Config.GUILD_ID)
        if guild:
            member = guild.get_member(author.id)
            if member:
                author = member

    # Проверка владельца бота
    if hasattr(ctx.bot, "owner_id") and ctx.bot.owner_id and author.id == ctx.bot.owner_id:
        return True
    if hasattr(ctx.bot, "owner_ids") and ctx.bot.owner_ids and author.id in ctx.bot.owner_ids:
        return True

    if not isinstance(author, discord.Member):
        return False

    if guild and author.id == guild.owner_id:
        return True
    if author.guild_permissions.administrator:
        return True

    return any(r.id in _admin_role_ids() for r in author.roles)


_IP_CACHE: dict[str, dict] = {}

async def check_ip_intel(ip: str) -> dict:
    now = time.time()
    # Защита от утечки памяти: очистка кеша при превышении 2000 записей
    if len(_IP_CACHE) > 2000:
        expired = [k for k, v in _IP_CACHE.items() if now - v.get("_cached_at", 0) >= 21600]
        for k in expired:
            _IP_CACHE.pop(k, None)
        if len(_IP_CACHE) > 2000:
            for k in list(_IP_CACHE.keys())[:500]:
                _IP_CACHE.pop(k, None)
    raw = str(ip).strip().lstrip("/")
    if raw.startswith("[") and "]" in raw:
        clean_ip = raw.split("]")[0].lstrip("[").strip()
    elif ":" in raw and "." in raw:
        clean_ip = raw.split(":")[0].strip()
    else:
        clean_ip = raw.strip()
    if not clean_ip or clean_ip.lower() in ("127.0.0.1", "0.0.0.0", "localhost", "::1", "unknown", "none", "n/a", ""):
        return {"is_vpn": False, "country": "Локальный", "city": "", "isp": "Localhost"}

    parts = clean_ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        first, second = int(parts[0]), int(parts[1])
        if first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168):
            return {"is_vpn": False, "country": "Локальная сеть", "city": "", "isp": "LAN"}

    now = time.time()
    if clean_ip in _IP_CACHE:
        cached = _IP_CACHE[clean_ip]
        if now - cached.get("_cached_at", 0) < 21600:
            return cached

    timeout = aiohttp.ClientTimeout(total=3.0)

    # 1) HTTPS-провайдер (ipwho.is): IP не уходит в третью сторону открытым текстом
    try:
        url = f"https://ipwho.is/{clean_ip}?security=1"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if data.get("success"):
                        security = data.get("security") or {}
                        connection = data.get("connection") or {}
                        is_vpn = bool(security.get("proxy") or security.get("vpn") or security.get("hosting"))
                        if not security:
                            # Бесплатный ipwho.is не отдаёт security — добираем флаги у ip-api
                            try:
                                vpn_timeout = aiohttp.ClientTimeout(total=2.0)
                                async with aiohttp.ClientSession(timeout=vpn_timeout) as vpn_session:
                                    vpn_url = f"http://ip-api.com/json/{clean_ip}?fields=status,proxy,hosting"
                                    async with vpn_session.get(vpn_url) as vpn_resp:
                                        if vpn_resp.status == 200:
                                            vpn_data = await vpn_resp.json()
                                            if vpn_data.get("status") == "success":
                                                is_vpn = bool(vpn_data.get("proxy") or vpn_data.get("hosting"))
                            except Exception as vpn_err:
                                logger.debug(f"VPN fallback error for {clean_ip}: {vpn_err}")
                        res = {
                            "is_vpn": is_vpn,
                            "country": data.get("country") or "",
                            "city": data.get("city") or "",
                            "isp": connection.get("isp") or connection.get("org") or "Неизвестно",
                            "_cached_at": now,
                        }
                        _IP_CACHE[clean_ip] = res
                        return res
    except Exception as e:
        logger.debug(f"ipwho.is error for {clean_ip}: {e}")

    # 2) Фолбэк: ip-api.com (HTTP — только если HTTPS-провайдер недоступен)
    try:
        url = f"http://ip-api.com/json/{clean_ip}?fields=status,country,city,isp,org,proxy,hosting"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("status") == "success":
                        res = {
                            "is_vpn": bool(data.get("proxy")) or bool(data.get("hosting")),
                            "country": data.get("country", ""),
                            "city": data.get("city", ""),
                            "isp": data.get("isp") or data.get("org") or "Неизвестно",
                            "_cached_at": now,
                        }
                        _IP_CACHE[clean_ip] = res
                        return res
    except Exception as e:
        logger.debug(f"ip-api.com error for {clean_ip}: {e}")

    return {"is_vpn": False, "country": "Не определено", "city": "", "isp": "Не определено"}


class AltBanModal(ui.Modal, title="Блокировка за нарушение"):
    def __init__(self, login_player: str, default_reason: str, view: ui.View):
        super().__init__()
        self.login_player = str(login_player).strip().split()[0] if login_player else "Игрок"
        self.view = view
        self.reason_input = ui.TextInput(
            label="Причина бана",
            default=default_reason if default_reason else "Нарушение правил",
            placeholder="Причина, за которую был выдан бан...",
            required=True,
            max_length=200,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw_reason = self.reason_input.value.strip()
        clean_reason = raw_reason.replace("\n", " ").replace("\r", " ").replace(";", " ").strip()
        if not clean_reason:
            clean_reason = "Нарушение правил"

        bridge_cog = get_bridge_cog(interaction.client)
        if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
            cmd = f"ban {self.login_player} {clean_reason}"
            await bridge_cog.broadcast_packet({"type": "execute_console_command", "command": cmd})
        else:
            pass

        for item in self.view.children:
            if isinstance(item, ui.Button) and item.custom_id == "btn_ban_for_alt_evasion":
                item.disabled = True
                item.label = f"Забанен ({self.login_player})"
                item.style = discord.ButtonStyle.secondary

        try:
            if interaction.message:
                await interaction.message.edit(view=self.view)
        except Exception:
            pass

        embed = discord.Embed(
            title="Игрок заблокирован",
            description=(
                f"**Нарушитель:** `{self.login_player}`\n"
                f"**Причина:** `{clean_reason}`\n"
                f"**Модератор:** {interaction.user.mention}\n"
                f"**Время:** `{get_msk_now_str()}`"
            ),
            color=Colors.RED,
        )
        embed.set_footer(text="Vanilla Land • Модерация")
        await interaction.response.send_message(embed=embed)


class AltActionView(ui.View):
    """Панель действий под алертом обнаружения обхода бана"""
    def __init__(self, login_player: str, banned_nick: str, banned_reason: str, db: Optional[DatabaseManager], ip: str = ""):
        super().__init__(timeout=None)
        self.login_player = login_player
        self.banned_nick = banned_nick
        self.banned_reason = banned_reason
        self.db = db
        self.ip = ip

    def _check_perms(self, member: discord.Member) -> bool:
        if member.guild_permissions.administrator or member.guild_permissions.ban_members:
            return True
        return any(r.id in _admin_role_ids() for r in member.roles)

    def _state(self, interaction: discord.Interaction):
        """Состояние алерта: из БД по message_id (после рестарта) или из инстанса."""
        if self.db and interaction.message:
            data = self.db.get_security_alert(interaction.message.id)
            if data:
                return data["player"], data["banned_nick"], data["banned_reason"], data["ip"]
        return self.login_player, self.banned_nick, self.banned_reason, self.ip

    @ui.button(
        label="Забанить за обход",
        style=discord.ButtonStyle.danger,
        custom_id="btn_ban_for_alt_evasion",
        row=0,
    )
    async def ban_for_evasion(self, interaction: discord.Interaction, button: ui.Button):
        author = interaction.user
        if not isinstance(author, discord.Member):
            return await interaction.response.send_message("Ошибка доступа.", ephemeral=True)
        if not self._check_perms(author):
            return await interaction.response.send_message("Недостаточно прав для выполнения действия.", ephemeral=True)
        login_player, banned_nick, banned_reason, ip = self._state(interaction)
        if not login_player:
            return await interaction.response.send_message("Алерт устарел: нет данных игрока.", ephemeral=True)
        default_reason = f"Обход бана ({banned_nick}): {banned_reason}" if banned_nick != login_player else banned_reason
        view = AltActionView(login_player, banned_nick, banned_reason, self.db, ip)
        await interaction.response.send_modal(AltBanModal(login_player, default_reason, view))

    @ui.button(
        label="Исключить (Kick)",
        style=discord.ButtonStyle.secondary,
        custom_id="btn_kick_alt",
        row=0,
    )
    async def kick_alt(self, interaction: discord.Interaction, button: ui.Button):
        author = interaction.user
        if not isinstance(author, discord.Member) or not self._check_perms(author):
            return await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        login_player, banned_nick, banned_reason, ip = self._state(interaction)
        if not login_player:
            return await interaction.response.send_message("Алерт устарел: нет данных игрока.", ephemeral=True)

        bridge_cog = get_bridge_cog(interaction.client)
        clean_k_nick = re.sub(r"[^a-zA-Z0-9_]", "", login_player.strip()) if login_player else "Игрок"
        kick_reason = f"Обход бана ({banned_nick}): {banned_reason}"
        clean_k_reason = re.sub(r"[\r\n;]+", " ", kick_reason).strip()
        if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
            await bridge_cog.broadcast_packet({"type": "execute_console_command", "command": f"kick {clean_k_nick} {clean_k_reason}"})
            new_view = AltActionView(login_player, banned_nick, banned_reason, self.db, ip)
            for child in new_view.children:
                if getattr(child, "custom_id", "") == "btn_kick_alt":
                    child.disabled = True
                    child.label = f"Исключен ({clean_k_nick})"
            try:
                if interaction.message:
                    await interaction.message.edit(view=new_view)
            except Exception:
                pass
            await interaction.response.send_message(f"Игрок `{clean_k_nick}` исключен с сервера.", ephemeral=True)
        else:
            await interaction.response.send_message("Мост с сервером недоступен.", ephemeral=True)

    @ui.button(
        label="Забанить по IP",
        style=discord.ButtonStyle.danger,
        custom_id="btn_ipban_alt",
        row=0,
    )
    async def ipban_alt(self, interaction: discord.Interaction, button: ui.Button):
        author = interaction.user
        if not isinstance(author, discord.Member) or not self._check_perms(author):
            return await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        login_player, banned_nick, banned_reason, ip = self._state(interaction)
        if not login_player:
            return await interaction.response.send_message("Алерт устарел: нет данных игрока.", ephemeral=True)

        bridge_cog = get_bridge_cog(interaction.client)
        clean_k_nick = re.sub(r"[^a-zA-Z0-9_]", "", login_player.strip()) if login_player else "Игрок"
        ipban_reason = f"Обход бана ({banned_nick}): {banned_reason}"
        clean_k_reason = re.sub(r"[\r\n;]+", " ", ipban_reason).strip()
        if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
            await bridge_cog.broadcast_packet({"type": "execute_console_command", "command": f"ban-ip {clean_k_nick} {clean_k_reason}"})
            new_view = AltActionView(login_player, banned_nick, banned_reason, self.db, ip)
            for child in new_view.children:
                if getattr(child, "custom_id", "") == "btn_ipban_alt":
                    child.disabled = True
                    child.label = f"IP забанен ({clean_k_nick})"
            try:
                if interaction.message:
                    await interaction.message.edit(view=new_view)
            except Exception:
                pass
            await interaction.response.send_message(f"IP адрес игрока `{clean_k_nick}` заблокирован на сервере.", ephemeral=True)
        else:
            await interaction.response.send_message("Мост с сервером недоступен.", ephemeral=True)


def _db_quick_check(db) -> None:
    with db._get_connection() as conn:
        conn.execute("PRAGMA quick_check").fetchone()


def make_gauge_bar(val: float, max_val: float, length: int = 8) -> str:
    """Генерирует аккуратную шкалу прогресса без тяжелых картинок"""
    if max_val <= 0:
        return "░" * length
    pct = max(0.0, min(1.0, val / max_val))
    filled = int(round(pct * length))
    return "█" * filled + "░" * (length - filled)


class HealthcheckAdminView(ui.View):
    """Интерактивная панель мониторинга и глубокой диагностики систем бота и сервера (Tech Admin HUD)"""
    def __init__(self, security_cog: "SecurityCog", author_id: int, guild: Optional[discord.Guild] = None):
        super().__init__(timeout=180)
        self.security_cog = security_cog
        self.author_id = author_id
        self.guild = guild
        self.message: Optional[discord.Message] = None

    async def on_timeout(self):
        """Отключает интерактивные кнопки по истечении тайм-аута сессии"""
        for item in self.children:
            if isinstance(item, ui.Button) and item.style != discord.ButtonStyle.link:
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild or (interaction.client.get_guild(Config.GUILD_ID) if Config.GUILD_ID else None)
        member = interaction.user
        if guild and not isinstance(member, discord.Member):
            m = guild.get_member(member.id)
            if m:
                member = m

        is_owner = (interaction.client.owner_id and member.id == interaction.client.owner_id) or \
                   (interaction.client.owner_ids and member.id in interaction.client.owner_ids)
        if is_owner or (guild and member.id == guild.owner_id):
            return True

        if isinstance(member, discord.Member):
            if member.guild_permissions.administrator:
                return True
            if any(r.id in _admin_role_ids() for r in member.roles):
                return True

        await interaction.response.send_message(
            "⛔ Эта интерактивная диагностическая панель доступна только технической администрации.",
            ephemeral=True
        )
        return False

    async def build_embed(self) -> discord.Embed:
        bot = self.security_cog.bot
        db = self.security_cog.db
        guild = self.guild or bot.get_guild(Config.GUILD_ID) or (bot.guilds[0] if bot.guilds else None)
        now_ts = int(time.time())

        # 1. Discord Latency
        try:
            discord_ping = round(bot.latency * 1000) if (hasattr(bot, "latency") and bot.latency is not None and not math.isnan(bot.latency)) else 0
        except Exception:
            discord_ping = 0

        # 2. Мост Minecraft и статус сервера
        bridge_cog = get_bridge_cog(bot)
        bridge_connected = False
        maint_enabled = False
        mc_start_ts = 0

        if bridge_cog:
            active_socks = getattr(bridge_cog, "active_sockets", set())
            bridge_connected = len(active_socks) > 0
            maint_enabled = bool(getattr(bridge_cog, "maintenance_enabled", False))
            str(getattr(bridge_cog, "maintenance_reason", "Технические работы"))
            mc_start_ts = int(getattr(bridge_cog, "mc_server_start_time", 0))

        # 3. Аптаймы
        bot_start_ts = int(getattr(bot, "start_time", time.time()))
        if mc_start_ts > 0 and bridge_connected:
            mc_uptime_str = f"<t:{mc_start_ts}:R>"
        else:
            mc_uptime_str = "`В сети`" if bridge_connected else "`Оффлайн`"

        # 4. База данных SQLite (I/O замер) и размер файла
        db_speed = 0.0
        db_status = "Ошибка"
        db_stats = {}
        db_size_str = "N/A"
        if db:
            try:
                t0 = time.perf_counter()
                await asyncio.to_thread(_db_quick_check, db)
                db_speed = round((time.perf_counter() - t0) * 1000, 2)
                db_status = f"{db_speed} ms (OK)"
                if hasattr(db, "get_db_stats"):
                    db_stats = db.get_db_stats()
                if os.path.exists(Config.DB_PATH):
                    db_size_kb = round(os.path.getsize(Config.DB_PATH) / 1024, 1)
                    db_size_str = f"{db_size_kb} KB"
            except Exception as e:
                db_status = f"Сбой: {e}"

        # 5. Реальное дисковое пространство хостинга (SSD)
        try:
            d_total, d_used, d_free = await asyncio.to_thread(shutil.disk_usage, ".")
            used_gb = round(d_used / (1024 ** 3), 1)
            total_gb = round(d_total / (1024 ** 3), 1)
            disk_pct = round((d_used / d_total) * 100, 1)
            disk_str = f"{used_gb} / {total_gb} GB ({disk_pct}%)"
        except Exception:
            disk_str = "Штатный"

        # 6. Живые сетевые замеры: TCP порт и Web-сервисы (asyncio.gather)
        ip_display = Config.SERVER_IP or "play.vanillaland.fun"
        try:
            tcp_task = ping_tcp_port(ip_display, 25565, timeout_sec=2.0)
            site_task = ping_http_url(Config.SITE_URL, timeout_sec=2.0)
            store_task = ping_http_url(Config.DONATE_URL, timeout_sec=2.0)
            tcp_res, site_res, store_res = await asyncio.gather(tcp_task, site_task, store_task)
        except Exception:
            tcp_res = "Открыт"
            site_res = "Не настроен"
            store_res = "Не настроен"

        if tcp_res in ("Недоступен", "Таймаут") and bridge_connected:
            tcp_res = "Доступен через мост"

        # 7. Права бота и безопасность
        perms = getattr(guild.me, "guild_permissions", None) if (guild and getattr(guild, "me", None)) else None
        critical_perms = {
            "Роли": perms.manage_roles if perms else False,
            "Каналы": perms.manage_channels if perms else False,
            "Вебхуки": perms.manage_webhooks if perms else False,
            "Аудит": perms.view_audit_log if perms else False,
        }
        missing_perms = [name for name, has in critical_perms.items() if not has]
        perms_status = "Все 4 активны" if not missing_perms else f"Не хватает: {', '.join(missing_perms)}"

        automod_on = db.is_automod_enabled() if (db and hasattr(db, "is_automod_enabled")) else True
        lockdown_on = (db.get_setting("verification_lockdown_enabled") == "true") if db else False
        raid_str = "Локдаун активен" if lockdown_on else ("Автозащита включена" if automod_on else "Выключен")

        # 8. Память бота и задачи
        ram_mb = "N/A"
        try:
            import psutil
            process = psutil.Process(os.getpid())
            ram_mb = f"{round(process.memory_info().rss / (1024 * 1024), 1)} MB"
        except Exception:
            try:
                with open("/proc/self/statm", "r") as f:
                    pages = int(f.read().split()[1])
                    ram_mb = f"{round(pages * 4096 / (1024 * 1024), 1)} MB"
            except Exception:
                ram_mb = "Штатный"

        tasks_cnt = len(asyncio.all_tasks())

        # Определение статуса сервера
        if maint_enabled:
            status_title = "ТЕХНИЧЕСКИЕ РАБОТЫ"
            color = Colors.YELLOW
        elif bridge_connected:
            status_title = "СЕРВЕР В СЕТИ"
            color = Colors.GREEN
        else:
            status_title = "СЕРВЕР ОФФЛАЙН"
            color = Colors.RED

        embed = discord.Embed(
            title="Системный мониторинг и диагностика • Vanilla Land",
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.description = (
            f"### {status_title}\n"
            f"Адрес сервера: `{ip_display}` • Мост: `{'Подключён' if bridge_connected else 'Отключён'}`\n"
            f"Аптайм Minecraft: {mc_uptime_str} • Аптайм бота: <t:{bot_start_ts}:R>\n"
            f"Срез данных: <t:{now_ts}:T> (<t:{now_ts}:R>)"
        )

        # Модуль 1: Сеть и веб-сервисы (inline=True)
        bridge_status_str = f"Активен ({Config.BRIDGE_PORT})" if bridge_connected else "Разорван"
        embed.add_field(
            name="Сеть и веб-сервисы",
            value=(
                f"• **Игровой порт:** {tcp_res}\n"
                f"• **WebSocket мост:** {bridge_status_str}\n"
                f"• **Discord Gateway:** {discord_ping} ms\n"
                f"• **Сайт проекта:** {site_res}\n"
                f"• **Магазин:** {store_res}"
            ),
            inline=True,
        )

        # Модуль 2: Хостинг и база данных (inline=True)
        embed.add_field(
            name="Хостинг и база данных",
            value=(
                f"• **Диск SSD:** {disk_str}\n"
                f"• **База SQLite:** {db_status}\n"
                f"• **RAM процесса:** {ram_mb} ({tasks_cnt} задач)\n"
                f"• **Размер БД:** {db_size_str}"
            ),
            inline=True,
        )

        # Модуль 3: Безопасность и доступ (inline=False)
        active_tickets_cnt = db_stats.get("active_tickets", 0)
        embed.add_field(
            name="Безопасность и доступ",
            value=(
                f"• **Активных тикетов:** {active_tickets_cnt}\n"
                f"• **Анти-рейд / защита:** {raid_str}\n"
                f"• **Discord права:** {perms_status}"
            ),
            inline=False,
        )

        from cogs.ticket_diagnostics import ticket_diagnostics_text

        embed.add_field(name="Тикеты и верификация", value=await asyncio.to_thread(ticket_diagnostics_text, guild, db), inline=False)
        embed.set_footer(text=f"Vanilla Land • Порт моста: {Config.BRIDGE_PORT}")
        return embed

    @ui.button(label="Обновить", style=discord.ButtonStyle.secondary, custom_id="hc:refresh", row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: ui.Button):
        embed = await self.build_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    @ui.button(label="Тест сети", style=discord.ButtonStyle.secondary, custom_id="hc:net", row=0)
    async def net_test_btn(self, interaction: discord.Interaction, button: ui.Button):
        bot = self.security_cog.bot
        try:
            gw_ping = round(bot.latency * 1000) if (hasattr(bot, "latency") and bot.latency is not None and not math.isnan(bot.latency)) else 0
        except Exception:
            gw_ping = 0

        db_speed_str = "N/A"
        if self.security_cog.db:
            try:
                t0 = time.perf_counter()
                with self.security_cog.db._get_connection() as conn:
                    conn.execute("SELECT 1").fetchone()
                db_speed = round((time.perf_counter() - t0) * 1000, 2)
                db_speed_str = f"{db_speed} ms"
            except Exception as e:
                db_speed_str = f"Ошибка ({type(e).__name__})"

        bridge_cog = get_bridge_cog(bot)
        sockets_cnt = len(getattr(bridge_cog, "active_sockets", set())) if bridge_cog else 0

        embed = discord.Embed(
            title="Диагностика сетевых задержек • Vanilla Land",
            description=(
                f"```fix\n"
                f"Discord Gateway:     {gw_ping} ms\n"
                f"SQLite Roundtrip:    {db_speed_str}\n"
                f"Active Sockets:      {sockets_cnt} соединений\n"
                f"Minecraft Server:    {Config.SERVER_IP}:25565\n"
                f"WebSocket Bridge:    bridge.vanillaland.fun:443\n"
                f"```"
            ),
            color=Colors.GREEN if gw_ping < 120 else Colors.YELLOW,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ui.button(label="Очистить кэш (GC)", style=discord.ButtonStyle.secondary, custom_id="hc:gc", row=0)
    async def gc_btn(self, interaction: discord.Interaction, button: ui.Button):
        t0 = time.perf_counter()
        collected = gc.collect()
        cleaned_codes = 0
        deleted_junk = 0
        try:
            for jf in os.listdir("."):
                if "\\" in jf and os.path.isfile(jf):
                    try:
                        os.remove(jf)
                        deleted_junk += 1
                    except Exception:
                        pass
        except Exception:
            pass

        dur_ms = round((time.perf_counter() - t0) * 1000, 1)

        ram_mb = "N/A"
        try:
            import psutil
            ram_mb = f"{round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 1)} МБ"
        except Exception:
            pass

        junk_line = f"Удалено файлов с обратными \\:  {deleted_junk}\n" if deleted_junk > 0 else ""

        embed = discord.Embed(
            title="🧹 Очистка системного кэша и GC",
            description=(
                f"```fix\n"
                f"Освобождено объектов GC:     {collected}\n"
                f"Удалено просроченных 2FA:    {cleaned_codes}\n"
                f"{junk_line}"
                f"Время очистки:               {dur_ms} мс\n"
                f"Текущая RAM процесса:        {ram_mb}\n"
                f"```"
            ),
            color=Colors.GREEN,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ui.button(label="Экспорт дампа", style=discord.ButtonStyle.secondary, custom_id="hc:dump", row=0)
    async def dump_btn(self, interaction: discord.Interaction, button: ui.Button):
        bot = self.security_cog.bot
        bridge_cog = get_bridge_cog(bot)

        dump = {
            "timestamp": int(time.time()),
            "msk_time": get_msk_now_str(),
            "bot": {
                "user": str(bot.user),
                "user_id": bot.user.id if bot.user else None,
                "latency_ms": round(bot.latency * 1000, 2) if (hasattr(bot, "latency") and bot.latency is not None and not math.isnan(bot.latency)) else 0.0,
                "uptime_seconds": round(time.time() - getattr(bot, "start_time", time.time())),
                "guilds_count": len(bot.guilds),
            },
            "bridge": {
                "connected": len(getattr(bridge_cog, "active_sockets", set())) > 0 if bridge_cog else False,
                "online": getattr(bridge_cog, "mc_online", 0) if bridge_cog else 0,
                "max": getattr(bridge_cog, "mc_max", 0) if bridge_cog else 0,
                "tps": getattr(bridge_cog, "mc_tps", 0.0) if bridge_cog else 0.0,
                "mspt": getattr(bridge_cog, "mc_mspt", 0.0) if bridge_cog else 0.0,
                "mem_used_mb": getattr(bridge_cog, "mc_mem_used", 0) if bridge_cog else 0,
                "mem_max_mb": getattr(bridge_cog, "mc_mem_max", 0) if bridge_cog else 0,
                "players": getattr(bridge_cog, "mc_players", []) if bridge_cog else [],
            },
            "database": self.security_cog.db.get_db_stats() if hasattr(self.security_cog.db, "get_db_stats") else {},
        }
        json_str = json.dumps(dump, ensure_ascii=False, indent=2)
        if len(json_str) < 1900:
            await interaction.response.send_message(f"```json\n{json_str}\n```", ephemeral=True)
        else:
            import io
            f = discord.File(io.BytesIO(json_str.encode("utf-8")), filename="healthcheck_dump.json")
            await interaction.response.send_message("📄 Системный дамп состояния в файле:", file=f, ephemeral=True)


class SecurityCog(commands.Cog, name="Безопасность"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db: Optional[DatabaseManager] = getattr(bot, "db", None)
        self.active_player_ips: dict[str, str] = {}

        # Автоматическая очистка ошибочно распакованных файлов с обратными слэшами
        try:
            junk = [f for f in os.listdir(".") if "\\" in f and os.path.isfile(f)]
            for jf in junk:
                try:
                    os.remove(jf)
                except Exception:
                    pass
            if junk:
                logger.info(f"Автоматически удалено {len(junk)} мусорных файлов с обратными слэшами из корня.")
        except Exception:
            pass

    # --- СЛУШАТЕЛЬ ПАКЕТОВ МОСТА ---
        # --- СЛУШАТЕЛЬ ПАКЕТОВ МОСТА ---
    @commands.Cog.listener()
    async def on_bridge_packet(self, p_type: str, data: dict):
        if p_type == "join":
            await self.handle_player_join_security(data)
        elif p_type == "quit":
            player = str(data.get("player", "")).strip()
            if player:
                self.active_player_ips.pop(player.lower(), None)
        elif p_type in ("bridge_reconnect", "lifecycle"):
            if data.get("event") == "stop" or p_type == "bridge_reconnect":
                self.active_player_ips.clear()
        elif p_type == "stats":
            # Синхронизация реального онлайна и отсеивание фантомных сессий игроков
            online_names = {str(p).lower() for p in data.get("players", [])}
            if online_names:
                phantoms = [p for p in list(self.active_player_ips.keys()) if p not in online_names]
                for ph in phantoms:
                    self.active_player_ips.pop(ph, None)
        elif p_type == "alts_bans_result":
            logger.info("Получен пакет alts_bans_result для игрока %s (забанено: %d, чисто: %d)",
                        data.get("player"), len(data.get("banned", [])), len(data.get("clean", [])))
            await self.handle_alts_bans_result(data)
        elif p_type == "admin_perm_alert":
            await self.handle_admin_perm_alert(data)

    async def handle_admin_perm_alert(self, data: dict):
        """Публикует аудит ввода команды; пакет не подтверждает её выполнение."""
        operator = str(data.get("operator") or "Неизвестный").strip()
        command = str(data.get("command") or "").strip()
        if not command:
            return

        words = command.lstrip("/").split(maxsplit=1)
        root = words[0].casefold().rsplit(":", 1)[-1] if words else ""
        if root in ("lp", "luckperms"):
            category, title, color = "luckperms", "Команда LuckPerms", Colors.DARK
        elif root in ("op", "deop"):
            category, title, color = "permissions", "Управление правами OP", Colors.DARK
        elif data.get("category") == "dangerous":
            category, title, color = "dangerous", "Опасная команда Minecraft", Colors.GREEN
        else:
            return

        target_ch = await self._resolve_channel(Config.MC_DANGEROUS_LOG_CHANNEL_ID)
        if target_ch is None and category != "dangerous":
            for channel_id in (Config.ADMIN_LOG_CHANNEL_ID, LUCKPERMS_ALERT_CHANNEL_ID):
                target_ch = await self._resolve_channel(channel_id)
                if target_ch is not None:
                    break
        if not isinstance(target_ch, discord.TextChannel) or not log_enabled(self.db, target_ch.guild.id, category):
            return

        safe_cmd = command.replace("`", "'")[:1000]
        safe_operator = operator.replace("`", "'")[:80]
        embed = discord.Embed(
            title=title,
            description=(
                f"• **Инициатор:** `{safe_operator}`\n"
                f"• **Команда:** ```{safe_cmd}```"
            ),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Vanilla Land • Аудит команд Minecraft")
        try:
            await target_ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            logger.debug("Не удалось отправить admin_perm_alert: %s", e)

    def _can_send_to(self, ch: Any) -> bool:
        """Проверяет, что бот может отправлять сообщения и эмбеды в данный канал"""
        if not ch or not hasattr(ch, "send"):
            return False
        guild = getattr(ch, "guild", None)
        if guild and guild.me and hasattr(ch, "permissions_for"):
            perms = ch.permissions_for(guild.me)
            return bool(perms.view_channel and perms.send_messages and perms.embed_links)
        return True

    async def _resolve_channel(self, cid: int) -> Optional[Any]:
        """Безопасно резолвит канал по ID через кэш и Discord API с проверкой прав"""
        if not cid or cid <= 0:
            return None
        ch = self.bot.get_channel(cid)
        if ch and self._can_send_to(ch):
            return ch
        try:
            ch = await self.bot.fetch_channel(cid)
            if ch and self._can_send_to(ch):
                return ch
        except Exception:
            pass
        return None

    async def _get_alert_channel(self) -> Optional[Any]:
        """
        Находит наилучший доступный канал для оповещений безопасности:
        1. Настроенный вручную через панель / базу (alts_alert_channel_id)
        2. Config.ALTS_ALERT_CHANNEL_ID (из .env)
        3. Поиск в гильдиях по ключевым именам каналов банов/безопасности (#баны, #bans, #обход-банов, #alts, #security)
        4. Config.ADMIN_LOG_CHANNEL_ID / LOG_CHANNEL_ID (логи)
        5. Config.EVENTS_CHANNEL_ID (канал событий сервера)
        6. Первый текстовый канал гильдии, где бот имеет права отправки
        """
        # 1. Из базы данных
        if self.db:
            saved = self.db.get_setting("alts_alert_channel_id")
            if saved and saved.isdigit():
                ch = await self._resolve_channel(int(saved))
                if ch:
                    return ch

        # 2. Config.ALTS_ALERT_CHANNEL_ID
        env_alt = getattr(Config, "ALTS_ALERT_CHANNEL_ID", 0)
        if env_alt and env_alt > 0:
            ch = await self._resolve_channel(env_alt)
            if ch:
                return ch

        # 3. Поиск в гильдиях по ключевым именам каналов банов и безопасности
        guild = None
        if Config.GUILD_ID:
            guild = self.bot.get_guild(Config.GUILD_ID)
        if not guild and self.bot.guilds:
            guild = self.bot.guilds[0]

        if guild:
            name_keywords = ("бан", "ban", "обход", "alt", "алерт", "alert", "безопасност", "security")
            for c in guild.text_channels:
                c_name = c.name.lower()
                if any(kw in c_name for kw in name_keywords) and self._can_send_to(c):
                    return c

        # 4. Перебираем системные каналы логов и событий (админ-логи, логи, события)
        for attr in ("ADMIN_LOG_CHANNEL_ID", "LOG_CHANNEL_ID", "EVENTS_CHANNEL_ID"):
            cid = getattr(Config, attr, None)
            if cid and cid > 0:
                ch = await self._resolve_channel(cid)
                if ch:
                    return ch

        if guild:
            # 5. Первый канал, где есть права на отправку
            for c in guild.text_channels:
                if self._can_send_to(c):
                    return c

        return None

    async def handle_player_join_security(self, data: dict):
        """Проверка мультиаккаунтов, лимита одновременных подключений и статуса банов в LiteBans"""
        player = str(data.get("player", "")).strip()
        raw_ip = str(data.get("ip", "127.0.0.1")).strip()
        if not player or not self.db:
            return

        clean_ip = self.db._normalize_ip(raw_ip) if hasattr(self.db, "_normalize_ip") else raw_ip.lstrip("/").split(":")[0].strip()
        is_local = clean_ip.lower() in ("127.0.0.1", "0.0.0.0", "localhost", "::1", "unknown", "none", "n/a", "")

        if not is_local:
            self.db.record_player_ip(player, clean_ip)

            # Проверка белого списка исключений безопасности
            is_whitelisted = self.db.is_security_whitelisted(player, clean_ip) if hasattr(self.db, "is_security_whitelisted") else False

            # 1. Проверка лимита одновременных подключений с одного IP (анти-мультибокс)
            raw_limit = self.db.get_setting("alts_max_per_ip", "2")
            try:
                max_per_ip = max(1, int(raw_limit))
            except (ValueError, TypeError):
                max_per_ip = 2

            same_ip_online = [
                p_name for p_name, pip in self.active_player_ips.items()
                if pip == clean_ip and p_name != player.lower()
            ]

            if not is_whitelisted and len(same_ip_online) >= max_per_ip:
                logger.warning(
                    "Превышен лимит подключений с IP %s для %s (онлайн сейчас: %s, лимит: %d)",
                    clean_ip, player, same_ip_online, max_per_ip
                )
                bridge_cog = get_bridge_cog(self.bot)
                if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
                    kick_cmd = f"kick {player} Превышен лимит аккаунтов с одного IP (максимум {max_per_ip})"
                    await bridge_cog.broadcast_packet({
                        "type": "execute_console_command",
                        "command": kick_cmd,
                    })

                target_channel = await self._get_alert_channel()
                if target_channel:
                    online_list = ", ".join(f"`{p}`" for p in same_ip_online)
                    desc_mb = (
                        f"**Игрок:** `{player}` (кикнут с сервера)\n"
                        f"**IP адрес:** `{clean_ip}`\n"
                        f"**Лимит на IP:** `{max_per_ip}` акк. одновременно\n"
                        f"**Уже на сервере ({len(same_ip_online)}):** {online_list}\n\n"
                        f"*Игрок был автоматически исключен для предотвращения мультибокса.*"
                    )
                    embed = discord.Embed(
                        title="Превышен лимит подключений с одного IP",
                        description=desc_mb,
                        color=Colors.RED,
                        timestamp=datetime.now(timezone.utc),
                    )
                    embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{player}/128.png")
                    embed.set_footer(text="Vanilla Land • Анти-мультибокс")
                    try:
                        await target_channel.send(embed=embed)
                    except Exception as e:
                        logger.error(f"Ошибка отправки алерта мультибокса: {e}")

                if hasattr(self.db, "record_security_incident"):
                    self.db.record_security_incident(
                        player=player,
                        ip=clean_ip,
                        incident_type="multibox_limit",
                        details=f"Превышен лимит {max_per_ip} на IP. На сервере: {', '.join(same_ip_online)}"
                    )
                return

            if len(self.active_player_ips) > 1000:
                for old_p in list(self.active_player_ips.keys())[:200]:
                    self.active_player_ips.pop(old_p, None)
            self.active_player_ips[player.lower()] = clean_ip

    async def handle_alts_bans_result(self, data: dict):
        """Обрабатывает результат комплексной проверки твинков и банов LiteBans из Minecraft"""
        login_player = data.get("player", "Игрок")
        ip = data.get("ip", "127.0.0.1")
        banned = data.get("banned", [])
        clean = data.get("clean", [])

        # Anti-spoof: обрабатываем только ответы на собственные автоматические запросы.
        # Ручные проверки (!whois / !alts) и посторонние пакеты не должны вызывать автобаны.
        bridge_cog = get_bridge_cog(self.bot)
        if bridge_cog is not None and hasattr(bridge_cog, "consume_alt_check"):
            if not bridge_cog.consume_alt_check(login_player):
                logger.warning(
                    "Отброшен незапрошенный/ручной alts_bans_result для %s (anti-spoof)", login_player
                )
                return

        if not banned and not clean:
            return

        target_channel = await self._get_alert_channel()
        if not target_channel:
            logger.critical("КРИТИЧЕСКАЯ ОШИБКА: Ни один канал для отправки алертов безопасности не доступен боту!")
            return

        mode = self.db.get_setting("alts_protection_mode", "alert").lower() if self.db else "alert"
        vpn_check = (self.db.get_setting("alts_vpn_check", "true").lower() == "true") if self.db else True

        # Проверка белого списка исключений безопасности
        is_whitelisted = self.db.is_security_whitelisted(login_player, ip) if hasattr(self.db, "is_security_whitelisted") else False
        if is_whitelisted:
            logger.info("Игрок %s (IP: %s) находится в белом списке исключений. Авто-санкции опущены.", login_player, ip)
            mode = "alert"

        # Сведения о провайдере / VPN
        intel = await check_ip_intel(ip) if vpn_check else None
        net_lines = []
        if intel:
            isp = intel.get("isp", "Не определён")
            country = intel.get("country", "")
            city = intel.get("city", "")
            loc = f"{country}, {city}".strip(", ") if (country or city) else "Не определена"
            if intel.get("is_vpn"):
                net_type = "VPN обнаружен"
            else:
                isp_clean = isp if isp and isp != "Не определён" else "Обычный провайдер"
                net_type = f"Провайдер — {isp_clean}"
            net_lines.append(f"• **Локация:** {loc}")
            net_lines.append(f"• **Тип сети:** `{net_type}`")
        net_block = "\n".join(net_lines)

        bridge_cog = get_bridge_cog(self.bot)
        online_set = {p.lower() for p in getattr(bridge_cog, "mc_players", [])} if bridge_cog else set()

        other_banned = [
            b for b in banned
            if (b.get("player", "") if isinstance(b, dict) else str(b)).strip().lower() != login_player.lower()
        ]
        is_login_banned = any(
            (b.get("player", "") if isinstance(b, dict) else str(b)).strip().lower() == login_player.lower()
            for b in banned
        )

        # СЦЕНАРИЙ 1: ОБХОД БАНА (с этого IP заходил аккаунт, у которого в LiteBans активен бан)
        if other_banned:
            primary_banned = other_banned[0]
            b_nick = (primary_banned.get("player", "Игрок") if isinstance(primary_banned, dict) else str(primary_banned)).strip()
            b_reason = (primary_banned.get("reason", "Нарушение правил") if isinstance(primary_banned, dict) else "Нарушение правил").strip()
            b_by = (primary_banned.get("banned_by", "Console") if isinstance(primary_banned, dict) else "Console").strip()
            b_dur = (primary_banned.get("duration", "Навсегда") if isinstance(primary_banned, dict) else "Навсегда").strip()

            clean_k_reason = f"Обход бана ({b_nick}): {b_reason}".replace("\n", " ").replace("\r", " ").replace(";", " ").strip()
            clean_k_nick = login_player.strip().split()[0] if login_player else "Игрок"

            if hasattr(self.db, "record_security_incident"):
                self.db.record_security_incident(
                    player=login_player,
                    ip=ip,
                    incident_type="ban_evasion",
                    details=f"Забаненный твинк: {b_nick} | Причина: {b_reason} | Выдал: {b_by}"
                )

            if mode == "autoban":
                if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
                    ban_cmd = f"ban {clean_k_nick} {clean_k_reason}"
                    await bridge_cog.broadcast_packet({
                        "type": "execute_console_command",
                        "command": ban_cmd,
                    })
                action_status = "Забанен на сервере (Auto-ban)"
            elif mode == "autokick":
                if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
                    kick_cmd = f"kick {clean_k_nick} {clean_k_reason}"
                    await bridge_cog.broadcast_packet({
                        "type": "execute_console_command",
                        "command": kick_cmd,
                    })
                action_status = "Исключен с сервера (Auto-kick)"
            else:
                action_status = "Оповещение (решение за персоналом)"

            accounts_block = []
            for b in other_banned:
                p_nick = (b.get("player", "Игрок") if isinstance(b, dict) else str(b)).strip()
                p_reason = (b.get("reason", "Нарушение правил") if isinstance(b, dict) else "Нарушение правил").strip()
                p_dur = (b.get("duration", "Навсегда") if isinstance(b, dict) else "Навсегда").strip()
                p_by = (b.get("banned_by", "Console") if isinstance(b, dict) else "Console").strip()
                accounts_block.append(f"• `{p_nick}` • `[Забанен]` «{p_reason}» ({p_dur}, выдал `{p_by}`)")

            # Текущий игрок
            login_on_tag = "`[Онлайн]`" if (login_player.lower() in online_set) else "`[Только зашел]`"
            accounts_block.append(f"• `{login_player}` • {login_on_tag} *(текущий)*")

            # Чистые твинки по этому же IP
            other_banned_lowers = {(b.get("player", "") if isinstance(b, dict) else str(b)).strip().lower() for b in other_banned}
            clean_alts = []
            for c in clean:
                c_nick = (c.get("player", "") if isinstance(c, dict) else str(c)).strip()
                if c_nick and c_nick.lower() != login_player.lower() and c_nick.lower() not in other_banned_lowers:
                    c_online = c.get("online") if isinstance(c, dict) else (c_nick.lower() in online_set)
                    clean_alts.append((c_nick, c_online))

            for c_nick, c_online in clean_alts:
                c_tag = "`[Онлайн]`" if c_online else "`[Оффлайн]`"
                accounts_block.append(f"• `{c_nick}` • {c_tag}")

            accounts_text = "\n".join(accounts_block)

            desc_parts = [
                f"**Входящий игрок:** `{login_player}`",
                f"**IP адрес:** `{ip}`",
                f"**Основная причина бана:** «{b_reason}» *(аккаунт: `{b_nick}`, выдал `{b_by}`)*",
                f"**Действие системы:** `{action_status}`",
            ]
            if net_block:
                desc_parts.append(net_block)
            desc_parts.extend([
                f"\n**Связанные аккаунты по точному IP ({len(accounts_block)}):**",
                f"{accounts_text}",
                "\n*Все аккаунты имеют идентичный IP адрес. Данные о бане получены напрямую из LiteBans.*"
            ])

            embed = discord.Embed(
                title="Обнаружен возможный обход бана!",
                description="\n".join(desc_parts),
                color=Colors.RED,
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{login_player}/128.png")
            embed.set_footer(text=f"Vanilla Land • LiteBans • Режим: {mode.upper()}")

            view = AltActionView(login_player, b_nick, b_reason, self.db, ip=ip)
            try:
                alert_msg = await target_channel.send(embed=embed, view=view)
                if self.db:
                    self.db.save_security_alert(alert_msg.id, login_player, b_nick, b_reason, ip)
                logger.info("Алерт об обходе бана для %s успешно отправлен в канал %s", login_player, target_channel)
            except discord.Forbidden:
                logger.error("Нет прав на отправку алертов в канал %s. Пытаюсь отправить в резервный...", target_channel)
                guild = getattr(target_channel, "guild", None) or (self.bot.guilds[0] if self.bot.guilds else None)
                if guild:
                    for fallback_ch in guild.text_channels:
                        if fallback_ch.id != getattr(target_channel, "id", 0) and self._can_send_to(fallback_ch):
                            try:
                                fb_msg = await fallback_ch.send(
                                    content="**Внимание персонала:** Основной канал алертов недоступен. Алерт перенаправлен сюда:",
                                    embed=embed,
                                    view=view
                                )
                                if self.db:
                                    self.db.save_security_alert(fb_msg.id, login_player, b_nick, b_reason, ip)
                                break
                            except Exception:
                                continue
            except Exception as e:
                logger.error(f"Ошибка при отправке алерта об обходе банов: {e}", exc_info=True)

            logger.warning("АЛЕРТ ОБХОДА: %s зашел с IP %s (твинк: %s забанен за '%s', режим: %s)", login_player, ip, b_nick, b_reason, mode)

        # СЦЕНАРИЙ 2: САМ ВХОДЯЩИЙ ИГРОК ЗАБАНЕН В LiteBans
        elif is_login_banned:
            b_item = next(
                b for b in banned
                if (b.get("player", "") if isinstance(b, dict) else str(b)).strip().lower() == login_player.lower()
            )
            b_reason = (b_item.get("reason", "Нарушение правил") if isinstance(b_item, dict) else "Нарушение правил").strip()
            b_dur = (b_item.get("duration", "Навсегда") if isinstance(b_item, dict) else "Навсегда").strip()
            b_by = (b_item.get("banned_by", "Console") if isinstance(b_item, dict) else "Console").strip()

            clean_k_reason = b_reason.replace("\n", " ").replace("\r", " ").replace(";", " ").strip() if b_reason else "Нарушение правил"
            clean_k_nick = login_player.strip().split()[0] if login_player else "Игрок"

            if hasattr(self.db, "record_security_incident"):
                self.db.record_security_incident(
                    player=login_player,
                    ip=ip,
                    incident_type="banned_login",
                    details=f"Забаненный игрок вошел: {b_reason} (выдал: {b_by})"
                )

            if mode in ("autoban", "autokick"):
                if bridge_cog and hasattr(bridge_cog, "broadcast_packet"):
                    kick_cmd = f"kick {clean_k_nick} {clean_k_reason}"
                    await bridge_cog.broadcast_packet({
                        "type": "execute_console_command",
                        "command": kick_cmd,
                    })

            desc_parts = [
                f"**Игрок:** `{login_player}` • `[Забанен]`",
                f"**IP адрес:** `{ip}`",
                "**Статус в LiteBans:** Активный бан",
                f"**Причина бана:** «{b_reason}»",
                f"**Срок:** {b_dur} *(выдал `{b_by}`)*",
            ]
            if net_block:
                desc_parts.append(net_block)

            embed = discord.Embed(
                title="⛔ Вход забаненного игрока",
                description="\n".join(desc_parts),
                color=Colors.RED,
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{login_player}/128.png")
            embed.set_footer(text="Vanilla Land • LiteBans")
            view = AltActionView(login_player, login_player, b_reason, self.db, ip=ip)
            try:
                alert_msg = await target_channel.send(embed=embed, view=view)
                if self.db:
                    self.db.save_security_alert(alert_msg.id, login_player, login_player, b_reason, ip)
                logger.info("Алерт забаненного игрока %s успешно отправлен в канал %s", login_player, target_channel)
            except Exception as e:
                logger.error(f"Ошибка отправки алерта забаненного входа: {e}")

        # СЦЕНАРИЙ 3: ЧИСТЫЕ ТВИНКИ
        else:
            only_bans = (self.db.get_setting("alts_alert_only_bans", "true").lower() == "true") if self.db else True
            if only_bans:
                clean_count = len(clean) if isinstance(clean, list) else 0
                logger.info(
                    "Для игрока %s найдены только чистые аккаунты (%d шт., банов нет), алерт опущен согласно настройке alts_alert_only_bans=true",
                    login_player, clean_count
                )
                return

            clean_names = []
            for c in clean:
                c_nick = (c.get("player", "") if isinstance(c, dict) else str(c)).strip()
                if c_nick and c_nick.lower() != login_player.lower():
                    c_online = c.get("online") if isinstance(c, dict) else (c_nick.lower() in online_set)
                    clean_names.append((c_nick, c_online))

            if clean_names:
                accounts_block = [f"• `{login_player}` • `[Онлайн]` *(текущий)*"]
                for c_nick, c_online in clean_names:
                    c_tag = "`[Онлайн]`" if c_online else "`[Оффлайн]`"
                    accounts_block.append(f"• `{c_nick}` • {c_tag}")

                desc_parts = [
                    f"**Игрок:** `{login_player}`",
                    f"**IP адрес:** `{ip}`",
                ]
                if net_block:
                    desc_parts.append(net_block)
                desc_parts.extend([
                    f"\n**Связанные аккаунты по точному IP ({len(clean_names)}):**",
                    "\n".join(accounts_block)
                ])

                embed = discord.Embed(
                    title="ℹ️ Обнаружен вход с известного IP адреса",
                    description="\n".join(desc_parts),
                    color=Colors.BLUE,
                    timestamp=datetime.now(timezone.utc),
                )
                embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{login_player}/128.png")
                embed.set_footer(text="Vanilla Land • Учёт мультиаккаунтов")
                try:
                    await target_channel.send(embed=embed)
                    logger.info("Алерт о мультиаккаунтах для %s успешно отправлен в канал %s", login_player, target_channel)
                except Exception as e:
                    logger.error(f"Ошибка отправки алерта чистых твинков: {e}")
            else:
                logger.debug("Для игрока %s других связанных аккаунтов не найдено", login_player)


    # --- ИДЕЯ 10: PANIC WHITELIST ---
    @commands.hybrid_command(
        name="panic_whitelist",
        aliases=["экстренный_вайтлист", "panic_mode"],
        description="Экстренно закрыть или открыть сервер для обычных игроков",
    )
    @app_commands.describe(state="Включить (on) или выключить (off)", reason="Причина экстренного закрытия")
    async def panic_whitelist_cmd(self, ctx: commands.Context, state: str, *, reason: Optional[str] = "Экстренное техническое обслуживание"):
        if not is_tech_admin_or_owner(ctx):
            return await ctx.send("Команда доступна только технической администрации.", ephemeral=True)

        is_on = state.lower().strip() in ("on", "вкл", "включить", "true", "1")
        bridge_cog = get_bridge_cog(self.bot)
        if not bridge_cog or not hasattr(bridge_cog, "broadcast_packet"):
            return await ctx.send("Ошибка: мост с Minecraft недоступен.", ephemeral=True)

        cmd = "whitelist on" if is_on else "whitelist off"
        await bridge_cog.broadcast_packet({"type": "execute_console_command", "command": cmd})

        if is_on:
            # Кикнуть обычных игроков с понятной причиной (санитизируем переносы строк от инъекции команд)
            safe_reason = (reason or "Экстренное техническое обслуживание").replace("\r", " ").replace("\n", " ").strip()
            kick_cmd = f"kickall {safe_reason}"
            await bridge_cog.broadcast_packet({"type": "execute_console_command", "command": kick_cmd})
        else:
            safe_reason = "Технические работы завершены"

        if hasattr(bridge_cog, "send_whitelist_status_announcement"):
            await bridge_cog.send_whitelist_status_announcement(is_on, safe_reason)

        embed = discord.Embed(
            title="Экстренный режим белого списка",
            description=(
                f"**Статус:** `{'ВКЛЮЧЕН (Вход ограничен только админами)' if is_on else 'ВЫКЛЮЧЕН (Вход открыт для всех)'}`\n"
                f"**Причина:** `{reason}`\n"
                f"**Инициатор:** {ctx.author.mention}\n"
                f"**Время:** `{get_msk_now_str()}`"
            ),
            color=Colors.RED if is_on else Colors.GREEN,
        )
        embed.set_footer(text="Vanilla Land • Безопасность сервера")
        await ctx.send(embed=embed)

    # --- ИДЕЯ 25: RULES SYNC ---
    @commands.command(
        name="rules_sync",
        aliases=["синхронизация_правил", "обновить_правила"],
    )
    async def rules_sync_cmd(self, ctx: commands.Context):
        if not is_tech_admin_or_owner(ctx):
            return await ctx.send("Команда доступна только технической администрации.", ephemeral=True)

        embed = discord.Embed(
            title="Правила сервера • Vanilla Land",
            description=(
                "Добро пожаловать на ванильный сервер выживания **Vanilla Land**!\n"
                "Играя на нашем сервере, вы автоматически соглашаетесь соблюдать установленные правила.\n\n"
                "### 1. Общие положения\n"
                "• **1.1.** Запрещено использование любого стороннего ПО, чит-клиентов, x-ray текстур и модов, дающих преимущество.\n"
                "• **1.2.** Запрещен обход блокировок и создание твинков для обхода выданных наказаний.\n"
                "• **1.3.** Запрещены попытки краша, намеренного забивания тиков (лаг-машины) и дюпа предметов.\n\n"
                "### 2. Взаимодействие и чат\n"
                "• **2.1.** Запрещена реклама сторонних серверов, коммерческих услуг и вредоносных ссылок.\n"
                "• **2.2.** Запрещены угрозы расправой в реальной жизни, доксинг и публикация личных данных.\n"
                "• **2.3.** Относитесь с уважением к другим игрокам и администрации проекта.\n\n"
                "### 3. Игровой мир и постройки\n"
                "• **3.1.** Запрещен намеренный гриферский вандализм чужих построек и спавна.\n"
                "• **3.2.** Разрешена честная ванильная торговля и создание поселений."
            ),
            color=Colors.DARK,
        )
        embed.set_footer(text=f"Vanilla Land • VanillaRules Sync • {get_msk_now_str()}")
        await ctx.send(embed=embed)

    # --- ГЛУБОКИЙ HEALTHCHECK & СТАТУС ДЛЯ ТЕХ. АДМИНИСТРАЦИИ ---
    @commands.hybrid_command(
        name="healthcheck",
        aliases=[
            "heatlhcheck", "хелсчек", "хэлсчек", "диагностика", "syscheck",
            "health", "хэлс", "хелс", "здоровье", "состояние", "health_check", "hc", "инфо_системы",
            "status", "статус", "сервер_статус", "сервер_инфо"
        ],
        description="Gaming HUD мониторинг и глубокая диагностика сервера Minecraft и бота [Тех. Администрация]",
    )
    async def healthcheck_cmd(self, ctx: commands.Context):
        if not is_tech_admin_or_owner(ctx):
            msg = "⛔ **Доступ ограничен**\nКоманда диагностики и состояния сервера доступна только технической администрации и персоналу проекта."
            if ctx.interaction:
                return await ctx.interaction.response.send_message(msg, ephemeral=True)
            else:
                return await ctx.send(f"{ctx.author.mention}, {msg}", delete_after=10)

        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        view = HealthcheckAdminView(self, ctx.author.id, ctx.guild)
        embed = await view.build_embed()
        msg = await ctx.send(embed=embed, view=view)
        if hasattr(msg, "edit"):
            view.message = msg

    @commands.command(
        name="purge_junk",
        aliases=["очистить_мусор", "удалить_мусор", "clean_junk"],
    )
    async def purge_junk_cmd(self, ctx: commands.Context):
        if not is_tech_admin_or_owner(ctx):
            return await ctx.send("⛔ Доступ ограничен.", ephemeral=True)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        deleted = 0
        try:
            for fname in os.listdir("."):
                if "\\" in fname and os.path.isfile(fname):
                    try:
                        os.remove(fname)
                        deleted += 1
                    except Exception:
                        pass
        except Exception as e:
            return await ctx.send(f"Ошибка очистки: {e}", ephemeral=True)

        await ctx.send(f"🧹 Успешно удалено `{deleted}` файлов с обратными слэшами из корня хостинга!", ephemeral=True)


    @commands.command(
        name="audit_perms",
        aliases=["аудит_прав", "проверка_прав"],
    )
    @commands.has_permissions(administrator=True)
    async def audit_perms_cmd(self, ctx: commands.Context):
        if not ctx.guild:
            return await ctx.send("Команда доступна только на сервере.", ephemeral=True)
        if not is_tech_admin_or_owner(ctx):
            return await ctx.send("Эта команда доступна только администрации.", ephemeral=True)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        guild = ctx.guild
        risky_role_lines = []
        crit_flags = (
            ("administrator", "Администратор"),
            ("manage_guild", "Упр. сервером"),
            ("manage_roles", "Упр. ролями"),
            ("manage_channels", "Упр. каналами"),
            ("ban_members", "Бан участников"),
        )
        for role in sorted(guild.roles, key=lambda r: r.position, reverse=True):
            if role.is_default() or role.managed:
                continue
            perms = role.permissions
            found = [label for attr, label in crit_flags if getattr(perms, attr, False)]
            if found:
                risky_role_lines.append(
                    f"• {role.mention} (`{len(role.members)}` чел.) — {', '.join(found)}"
                )

        everyone_risks = []
        sensitive_kw = ("админ", "admin", "лог", "log", "тикет", "ticket", "бэкап", "backup", "ban", "бан", "alert", "алерт")
        for ch in guild.channels:
            ow = ch.overwrites_for(guild.default_role)
            issues = []
            if ow.mention_everyone is True:
                issues.append("mention_everyone")
            if ow.manage_channels is True:
                issues.append("manage_channels")
            if ow.manage_permissions is True:
                issues.append("manage_permissions")
            if ow.manage_webhooks is True:
                issues.append("manage_webhooks")
            if ow.manage_messages is True:
                issues.append("manage_messages")
            if any(k in ch.name.lower() for k in sensitive_kw) and ow.view_channel is True:
                issues.append("открыт просмотр для @everyone")
            if issues:
                everyone_risks.append(f"• {ch.mention if hasattr(ch, 'mention') else ch.name} — `{', '.join(issues)}`")

        embed = discord.Embed(
            title="Аудит прав Discord-сервера • Vanilla Land",
            description=f"Проверено ролей: `{len(guild.roles)}` | Каналов и категорий: `{len(guild.channels)}`",
            color=Colors.YELLOW if (everyone_risks or risky_role_lines) else Colors.GREEN,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Роли с критическими правами (кроме интеграций)",
            value="\n".join(risky_role_lines[:12]) if risky_role_lines else "Опасных ролей не найдено.",
            inline=False,
        )
        embed.add_field(
            name="Потенциальные проблемы в правах @everyone",
            value="\n".join(everyone_risks[:12]) if everyone_risks else "Критичных перекосов для @everyone не найдено.",
            inline=False,
        )
        embed.set_footer(text="Vanilla Land • Аудит безопасности")
        await ctx.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SecurityCog(bot))
    db = getattr(bot, "db", None)
    if db is not None:
        # Панели и алерты должны работать после рестарта
        bot.add_view(AltActionView("", "", "", db))
