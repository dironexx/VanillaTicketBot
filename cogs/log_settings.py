from database import DatabaseManager


LOG_CATEGORIES = {
    "welcome": "Приветствия в прихожей",
    "discord_join": "Входы участников Discord",
    "discord_leave": "Выходы участников Discord",
    "discord_edit": "Редактирование сообщений Discord",
    "discord_delete": "Удаление сообщений Discord",
    "automod": "Уведомления автомодерации",
    "antiraid": "Уведомления анти-рейда",
    "minecraft_join": "Входы в Minecraft (включая медиа-участников)",
    "minecraft_leave": "Выходы из Minecraft",
    "minecraft_death": "Смерти в Minecraft",
    "dangerous": "Опасные команды Minecraft",
    "luckperms": "Команды LuckPerms",
    "permissions": "Выдача и снятие OP в Minecraft",
}


def log_setting_key(guild_id: int, category: str) -> str:
    return f"log_enabled:{guild_id}:{category}"


def log_enabled(db: DatabaseManager | None, guild_id: int, category: str) -> bool:
    return db is None or db.get_setting(log_setting_key(guild_id, category)) != "0"
