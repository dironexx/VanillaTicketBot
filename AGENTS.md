# VanillaTicketBot — памятка для работы с проектом

Discord-бот Vanilla Land: поддержка через тикеты, модерация, верификация, журналы и мост с Minecraft. Подробная карта с деревом, потоком данных и рисками — [docs/PROJECT_MAP.md](docs/PROJECT_MAP.md).

## Стек и точка входа

- Python 3.11+ (`README.md:56`), `discord.py`, `python-dotenv`, `Pillow` (`requirements.txt:1–3`), `aiohttp` для моста, SQLite через `sqlite3` в режиме WAL (`database.py:135–143`).
- `main.py:351` — запуск; `main.py:397` вызывает `asyncio.run(main())`. `bot.py:3–7` — обёртка над той же функцией.
- `VanillaSupportBot.setup_hook` регистрирует постоянные кнопки и меню, загружает расширения из `cogs/` и синхронизирует слэш-команды (`main.py:236–278`).
- `scratch/VanillaBridgeProject/` — отдельный плагин VanillaBridge на Java 21 / Maven / Paper API (`scratch/VanillaBridgeProject/pom.xml:13–31`).

## Команды из README

| Задача | Команда | Источник |
| --- | --- | --- |
| Запуск бота из корня | `python -X utf8 main.py` | `README.md:58–61`, `README.md:111` |
| Тесты бота | `python -X utf8 -m unittest discover -s tests -t . -v` | `README.md:184–190` |
| Сборка бота | не найдено | `README.md:256–265`; `package.json` в корне не найдено |
| Сборка Java-плагина | `cd scratch/VanillaBridgeProject && mvn -q -DskipTests package` | `README.md:259–263` |

## Где искать

| Путь | Назначение |
| --- | --- |
| `cogs/tickets.py` | Темы (`cogs/tickets.py:784`), панель (`cogs/tickets.py:1903`), создание (`cogs/tickets.py:1218`), закрытие (`cogs/tickets.py:512`), события и фоновые задачи (`cogs/tickets.py:2382`). |
| `database.py` | Схема и миграции (`database.py:184`, `database.py:475`), счётчик (`database.py:552`), запись и закрытие тикета (`database.py:618`, `database.py:745`). |
| `config.py`, `config_sync.py`, `.env.example` | Параметры, загрузка окружения, автодобавление недостающих ключей и шаблон. У тикетов важны `PANEL_CHANNEL_ID`, `TICKET_LOG_CHANNEL_ID`, `MOD_ROLE_IDS`, `DB_PATH`, `TRANSCRIPTS_DIR`, `AUTO_CLOSE_HOURS`. |
| `cogs/verification.py`, `cogs/moderation.py` | Роли, права на каналы и обработка мута; тикеты могут переводить Discord-таймаут в мут через роль (`cogs/tickets.py:3420`). |
| `cogs/bridge.py` | WebSocket-мост; `!setup_channels` сохраняет ID канала лога тикетов в `bot_settings` (`cogs/bridge.py:1908–1945`). |
| `design.py`, `cogs/info.py` | Общие `AG` и `Colors`, оформление сообщений; `cogs/info.py:165` — справка о тикетах. |
| `tests/test_database.py`, `tests/test_bot_logic.py` | Тесты счётчика и истории, автоответов, форм и выбора персонала. |

Путь тикета: `!ticket_panel` публикует меню; `!ticket` или `/ticket` открывает меню по запросу → форма → `create_ticket_channel` → приватная ветка → `active_tickets` и `ticket_history`. Закрытие сохраняет `.txt` и обновляет историю. При работе с доступом учитывайте и `discord.Thread`, и старые тикеты в `discord.TextChannel` (`cogs/tickets.py:22`).

## Соглашения

- Команды группируются в `commands.Cog`: `@commands.command` для префиксных, `@commands.hybrid_command` для префиксной и слэш-версий. Подписи, подсказки и алиасы ориентированы на русскоязычных пользователей. Списки команд в справке собираются в `cogs/info.py`.
- События — `@commands.Cog.listener()`, таймеры — `@tasks.loop` с ожиданием готовности и отменой при выгрузке. Новый cog подключается через `async def setup(bot)` и `load_extension` в `main.py`; тикеты используют общий `bot.db` (`cogs/tickets.py:3445`).
- Для UI тикетов используйте существующие `_safe_defer`, `_safe_send_interaction`, `_safe_send_modal` (`cogs/tickets.py:60–118`). Для кнопок и меню, рассчитанных на рестарт, нужны стабильный `custom_id`, `timeout=None` и регистрация через `add_view`.
- Доступ проверяется отдельно для автора, персонала и передачи тикета (`cogs/tickets.py:275–302`, `cogs/tickets.py:984–998`). В асинхронных обработчиках используйте `_async_db_call` для синхронного SQLite; схему и миграции ведите в `DatabaseManager`.

## Чего не делать

- Для навигации не открывайте `.git`, `node_modules`, `dist`, `build`, `coverage`, кэши, логи, рабочую БД, счётчик, транскрипты и артефакты Maven. Имена переменных берите из `config.py` и `.env.example`; не читайте и не публикуйте значения из рабочего `.env`.
- В задачах на карту и документацию не меняйте исходники, не клонируйте проект, не устанавливайте зависимости и не запускайте бота или сборку. Импорт `config.py` может дополнить `.env`, а запуск бота вызывает очистку проекта и открывает рабочую БД (`config.py:28–36`, `main.py:351–379`).
- Команды и отличия от README сверяйте с исходниками и конфигами. Если команды или настройки нет в изученных источниках, пишите «не найдено».
