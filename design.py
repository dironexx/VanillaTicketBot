"""
UI Kit & Embed Helper for Vanilla Land Discord Bot
===================================================
Чистый, лаконичный и человечный дизайн:
- Тёмная нейтральная основа Discord (#2B2D31)
- Понятный аккуратный текст без лишних значков и нагромождений
- Удобные интерактивные кнопки Discord
"""

from typing import Optional
import discord
from discord import ui
from config import Config


class Colors:
    DARK = 0xC86B33        # Приглушённый тёпло-оранжевый (основной цвет)
    GREEN = 0x4EA86A       # Приглушённый зелёный (успех, подтверждение)
    RED = 0xC94C4C         # Приглушённый красный (ошибка, бан)
    YELLOW = 0xD99B38      # Мягкий янтарный (предупреждение, мут)
    BLUE = 0xD98236        # Тёплый оранжево-янтарный (инфо, ссылки, тикеты)

    # Градиентные оттенки тёпло-оранжевой палитры
    INDIGO = 0xB85D2C      # Глубокий терракотово-оранжевый
    CYAN = 0xD98236
    EMERALD = GREEN
    CORAL = RED
    AMBER = YELLOW
    SLATE = DARK
    GOLD = 0xDF963F        # Тёплый золотисто-янтарный
    ORANGE = 0xCC6A2E
    PURPLE = 0xC9643B      # Закатно-оранжевый


class AG:
    """Хелпер создания сообщений и эмбедов Vanilla Land"""

    # Безопасные маркеры (без вычурных спецсимволов)
    SPARK = ""
    DIAMOND = "•"
    DOT = "•"

    @staticmethod
    def embed(
        title: Optional[str] = None,
        description: Optional[str] = None,
        color: int = Colors.DARK,
        footer: Optional[str] = "Vanilla Land",
        footer_icon: Optional[str] = None,
        thumbnail: Optional[str] = None,
        image: Optional[str] = None,
        author_name: Optional[str] = None,
        author_icon: Optional[str] = None,
    ) -> discord.Embed:
        embed = discord.Embed(
            title=title,
            description=description,
            color=color,
        )
        if author_name:
            embed.set_author(name=author_name, icon_url=author_icon)
        if thumbnail:
            embed.set_thumbnail(url=thumbnail)
        if image:
            embed.set_image(url=image)
        if footer:
            embed.set_footer(text=footer, icon_url=footer_icon)
        return embed

    @classmethod
    def info(
        cls,
        title: str,
        description: str,
        guild: Optional[discord.Guild] = None,
        footer: Optional[str] = "Vanilla Land",
    ) -> discord.Embed:
        icon = guild.icon.url if guild and guild.icon else None
        return cls.embed(
            title=title,
            description=description,
            color=Colors.DARK,
            footer=footer,
            footer_icon=icon,
            thumbnail=icon,
        )

    @classmethod
    def success(
        cls,
        title: str,
        description: str,
        footer: Optional[str] = "Vanilla Land",
    ) -> discord.Embed:
        return cls.embed(
            title=title,
            description=description,
            color=Colors.GREEN,
            footer=footer,
        )

    @classmethod
    def error(
        cls,
        title: str,
        description: str,
        footer: Optional[str] = "Vanilla Land",
    ) -> discord.Embed:
        return cls.embed(
            title=title,
            description=description,
            color=Colors.RED,
            footer=footer,
        )

    @classmethod
    def warning(
        cls,
        title: str,
        description: str,
        footer: Optional[str] = "Vanilla Land",
    ) -> discord.Embed:
        return cls.embed(
            title=title,
            description=description,
            color=Colors.YELLOW,
            footer=footer,
        )

    @classmethod
    def mod_action(
        cls,
        action: str,
        target_str: str,
        moderator_str: str,
        reason: str,
        duration: Optional[str] = None,
        color: int = Colors.DARK,
        icon: Optional[str] = None,
    ) -> discord.Embed:
        embed = cls.embed(
            title=action,
            color=color,
            footer="Vanilla Land • Модерация",
        )
        if icon:
            embed.set_thumbnail(url=icon)

        embed.add_field(name="Пользователь", value=target_str, inline=True)
        embed.add_field(name="Модератор", value=moderator_str, inline=True)
        if duration:
            embed.add_field(name="Длительность", value=f"`{duration}`", inline=True)

        safe_reason = (reason or "Не указана").strip()
        if len(safe_reason) > 1020:
            safe_reason = safe_reason[:1017] + "..."
        embed.add_field(
            name="Причина",
            value=safe_reason,
            inline=False,
        )
        return embed


# Для обратной совместимости импортов
AGColors = Colors


# =====================================================================
# КНОПКИ ДЛЯ ССЫЛОК
# =====================================================================

class DonateLinkView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        if Config.DONATE_URL:
            self.add_item(
                ui.Button(
                    label="🛒 Магазин (vanillaland.store)",
                    style=discord.ButtonStyle.link,
                    url=Config.DONATE_URL,
                )
            )
        if getattr(Config, "SITE_URL", None):
            self.add_item(
                ui.Button(
                    label="🌐 Сайт проекта",
                    style=discord.ButtonStyle.link,
                    url=Config.SITE_URL,
                )
            )
        if Config.TELEGRAM_URL:
            self.add_item(
                ui.Button(
                    label="Telegram",
                    style=discord.ButtonStyle.link,
                    url=Config.TELEGRAM_URL,
                )
            )
        if Config.VK_URL:
            self.add_item(
                ui.Button(
                    label="ВКонтакте",
                    style=discord.ButtonStyle.link,
                    url=Config.VK_URL,
                )
            )


class LinksView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        if getattr(Config, "SITE_URL", None):
            self.add_item(
                ui.Button(
                    label="Наш сайт",
                    style=discord.ButtonStyle.link,
                    url=Config.SITE_URL,
                )
            )
        if getattr(Config, "DISCORD_URL", None):
            self.add_item(
                ui.Button(
                    label="Discord",
                    style=discord.ButtonStyle.link,
                    url=Config.DISCORD_URL,
                )
            )
        if Config.TELEGRAM_URL:
            self.add_item(
                ui.Button(
                    label="Telegram",
                    style=discord.ButtonStyle.link,
                    url=Config.TELEGRAM_URL,
                )
            )
        if Config.DONATE_URL:
            self.add_item(
                ui.Button(
                    label="Донат",
                    style=discord.ButtonStyle.link,
                    url=Config.DONATE_URL,
                )
            )
        if Config.RULES_URL:
            self.add_item(
                ui.Button(
                    label="Правила",
                    style=discord.ButtonStyle.link,
                    url=Config.RULES_URL,
                )
            )


class RulesLinkView(ui.View):
    def __init__(self, *, timeout: float | None = None):
        super().__init__(timeout=timeout)
        if Config.RULES_URL:
            self.add_item(
                ui.Button(
                    label="Правила на сайте",
                    style=discord.ButtonStyle.link,
                    url=Config.RULES_URL,
                )
            )
        if Config.TELEGRAM_URL:
            self.add_item(
                ui.Button(
                    label="Telegram",
                    style=discord.ButtonStyle.link,
                    url=Config.TELEGRAM_URL,
                )
            )


async def send_punishment_log(bot: discord.Client, embed: discord.Embed) -> None:
    """Отправляет карточку наказания (Discord или Minecraft прокси) в канал логов наказаний."""
    ch_id = getattr(Config, "PUNISHMENT_LOG_CHANNEL_ID", 0)
    if not ch_id:
        return
    ch = bot.get_channel(ch_id)
    if ch is None:
        try:
            ch = await bot.fetch_channel(ch_id)
        except Exception:
            ch = None
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(embed=embed)
        except Exception:
            pass
