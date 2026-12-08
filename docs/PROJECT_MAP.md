# Карта проекта VanillaTicketBot

[Краткая памятка: AGENTS.md](../AGENTS.md). Карта основана на исходниках от точки входа `main.py` до обработки и записи тикета. Для соседних функций указаны связи с этим потоком и места подключения.

## Назначение и стек

Бот обслуживает Discord-сервер Minecraft-проекта Vanilla Land. Игрок подаёт обращение через форму; бот открывает приватную ветку, назначает персонал, напоминает об обращениях без ответа и сохраняет переписку при закрытии. Персонал может управлять участниками, передавать тикеты, смотреть историю и настраивать автоответы. Тот же процесс ведёт модерацию, верификацию и журналы Discord, поддерживает розыгрыши и обменивается чатом, событиями и статистикой с Minecraft через VanillaBridge (`README.md:3–19`, `main.py:248–257`).

- Python 3.11+ (`README.md:54–61`), `discord.py>=2.4.0`, `python-dotenv>=1.0.1`, `Pillow>=10.0.0` (`requirements.txt:1–3`). `aiohttp` приходит с `discord.py` (`README.md:57`); его напрямую использует мост (`cogs/bridge.py:13–14`).
- Локальное хранилище — SQLite (`sqlite3`, WAL); переписка сохраняется в отдельных файлах. `DatabaseManager` переиспользует одно соединение, защищённое `threading.RLock` (`database.py:27–34`, `database.py:135–182`).
- Плагин VanillaBridge — отдельный модуль Maven, Java 21, Paper API 1.21 (`scratch/VanillaBridgeProject/pom.xml:6–31`).

## Дерево файлов

```text
.
├── .env.example
├── .gitignore
├── AGENTS.md
├── AI_HANDOVER.md
├── README.md
├── requirements.txt
├── main.py
├── bot.py
├── cleanup.py
├── config.py
├── config_sync.py
├── database.py
├── design.py
├── cogs/
│   ├── bridge.py
│   ├── bridge_views.py
│   ├── giveaways.py
│   ├── info.py
│   ├── inventory_renderer.py
│   ├── logs.py
│   ├── moderation.py
│   ├── security.py
│   ├── tickets.py
│   ├── utility.py
│   └── verification.py
├── assets/
│   ├── fonts/
│   │   └── font.ttf
│   └── textures/
│       ├── block/
│       ├── gui/
│       └── item/
├── docs/
│   └── PROJECT_MAP.md
├── tests/
│   ├── __init__.py
│   ├── test_bot_logic.py
│   ├── test_bridge_censor.py
│   ├── test_config_sync.py
│   ├── test_database.py
│   └── test_renderer.py
└── scratch/
    └── VanillaBridgeProject/
        ├── pom.xml
        └── src/
```

## Команды и запуск процесса

| Действие | Команда | Источник |
| --- | --- | --- |
| Запуск бота из корня | `python -X utf8 main.py` | `README.md:58–61`, `README.md:111` |
| Запуск через systemd | `ExecStart=/opt/vanilla-bot/.venv/bin/python -X utf8 main.py` | Пример unit-файла, `README.md:113–129` |
| Тесты бота | `python -X utf8 -m unittest discover -s tests -t . -v` | `README.md:184–190` |
| Проверка синтаксиса | `python -X utf8 -m py_compile main.py bot.py config.py database.py design.py cogs/*.py` | `README.md:229–232` |
| Статическая проверка | `python -X utf8 -m pyflakes main.py bot.py config.py database.py design.py cogs/*.py` | `README.md:233`; `pyflakes` в `requirements.txt` не указан |
| Сборка бота | не найдено | `README.md:256–265`; `package.json` в корне не найдено |
| Сборка плагина | `cd scratch/VanillaBridgeProject && mvn -q -DskipTests package` | `README.md:259–263`, `scratch/VanillaBridgeProject/pom.xml:6–9` |
| Отдельная команда тестов плагина | не найдено | В `README.md:259–263` указана только сборка с пропуском тестов |

`main.py:397` вызывает `asyncio.run(main())`; `bot.py:3–7` делегирует тому же `main`. Последовательность старта: резервный DNS → блокировка процесса → очистка → проверка токена → создание бота и `bot.db` → повторная очистка с доступом к БД → `bot.start` (`main.py:219–234`, `main.py:351–379`). `setup_hook` поднимает нижнюю границу счётчика до 100, регистрирует `TicketPanel`, `InsideTicketView` и `VerificationView`, загружает девять cog-расширений и синхронизирует глобальные слэш-команды. При первом `on_ready` очищаются старые команды уровня гильдии (`main.py:236–290`).

## Модули и ключевые файлы

| Путь | Ответственность и связи |
| --- | --- |
| `main.py`, `bot.py` | Жизненный цикл Discord-бота, общий `DatabaseManager`, регистрация UI и расширений, обработка ошибок команд. |
| `cogs/tickets.py` | Панель, формы, права, назначение, SLA (контроль времени ответа персонала), закрытие, история и транскрипты. `setup(bot)` передаёт `bot.db` в `TicketsCog` (`cogs/tickets.py:3445`). |
| `database.py` | Схема, миграции и запросы SQLite, резервирование номера, история, бэкап и восстановление; используется и другими когами (`database.py:27`, `database.py:475`, `database.py:1972`). |
| `config.py`, `config_sync.py`, `.env.example` | Загрузка `Config` из окружения, автодобавление отсутствующих несекретных ключей в конфигурацию, шаблон имён (`config.py:28–51`, `config_sync.py:12–28`, `config_sync.py:57–88`). |
| `cleanup.py` | Очистка проекта при старте; перемещение повреждённых копий SQLite в архив (`cleanup.py:34–104`, `main.py:356–376`). |
| `design.py` | Общие цвета, конструкторы эмбедов `AG`, кнопки ссылок (`design.py:16`, `design.py:35`, `design.py:173`). |
| `cogs/verification.py` | Верификация, поиск и синхронизация ролей; использует функции роли «Спек» из `tickets.py`. Модуль тикетов лениво импортирует отсюда `get_mute_role` (`cogs/verification.py:10`, `cogs/verification.py:192`, `cogs/tickets.py:3425`). |
| `cogs/moderation.py` | Команды персонала, таймауты и муты; фоновое снятие роли при истечении мута (`cogs/moderation.py:97–136`). |
| `cogs/logs.py` | Журналы Discord, автомодерация, антирейд. При установке антирейдного slowmode исключает известные тикеты (`cogs/logs.py:214–235`). |
| `cogs/bridge.py` | `aiohttp` и WebSocket, статус Minecraft, резервные копии SQLite. `!setup_channels` пишет в `bot_settings` в том числе `ticket_log_channel_id` и `tickets_category_id` (`cogs/bridge.py:178–198`, `cogs/bridge.py:1714`, `cogs/bridge.py:1908–1945`). |
| `cogs/bridge_views.py` | UI моста, в том числе ответы на ЛС из игры; `get_skin_avatar_url` используется функцией досье игрока (`cogs/bridge.py:171–176`, `cogs/tickets.py:410–415`). |
| `cogs/security.py` | Связанные аккаунты по IP, журнал и алерты безопасности; данные об IP и алертах входят в `get_suspect_summary` в БД (`README.md:16`, `database.py:1937–1968`). |
| `cogs/info.py` | Справка по пользовательским и служебным командам, секция тикетов (`cogs/info.py:165`, `cogs/info.py:404–405`). |
| `cogs/utility.py`, `cogs/giveaways.py` | Общие команды Discord и розыгрыши; отдельные расширения, загружаемые при старте (`main.py:252`, `main.py:257`). |
| `cogs/inventory_renderer.py`, `assets/` | Рендер игровых предметов на Pillow, шрифт и текстуры; рендер вызывается из моста (`cogs/inventory_renderer.py:6`, `cogs/bridge.py:3457`, `README.md:192–195`). |
| `tests/` | `unittest`. Проверки истории, счётчика, автоответов и поиска (`tests/test_database.py:45`, `tests/test_database.py:125`, `tests/test_database.py:172`); форм и подбора персонала (`tests/test_bot_logic.py:554`). |
| `README.md`, `AI_HANDOVER.md`, `requirements.txt` | Команды и справка по проекту, дополнительная справка по ссылке из `README.md:6`, список зависимостей бота. |
| `scratch/VanillaBridgeProject/pom.xml`, `scratch/VanillaBridgeProject/src/` | Конфигурация сборки и исходники Java-плагина; связь с Python-процессом проходит по WebSocket. |

## Поток тикета: от действия в Discord до истории

### 1. Форма, права и создание

1. Администратор публикует панель через `!ticket_panel`; при заданном `PANEL_CHANNEL_ID` панель публикуется только там. Постоянный `TicketPanel` показывает меню. Альтернативный вход — гибридная команда `!ticket` или `/ticket`, которая проверяет доступ и отдаёт временный `TicketTopicView` (`cogs/tickets.py:2930–2947`, `cogs/tickets.py:1903–1934`, `cogs/tickets.py:2704–2722`).
2. Выбор темы открывает соответствующее `ui.Modal`: помощь, жалоба на игрока, жалоба на модерацию, аккаунт, аренда магазина, ивент или техподдержка. `on_submit` собирает ответы и передаёт их в `create_ticket_channel`; пример — `HelpTicketModal` (`cogs/tickets.py:784–855`, `cogs/tickets.py:1391–1447`, `cogs/tickets.py:1847–1890`).
3. `create_ticket_channel` защищает повторный запрос от того же пользователя в текущем процессе. `_check_user_can_create_ticket` читает `ticket_blacklist` и `active_tickets`, отклоняет повторное обращение и убирает записи о ветках, которые считает недоступными или архивированными (`cogs/tickets.py:858–889`, `cogs/tickets.py:1229–1235`).
4. Из ролей выбираются модератор и «Спек» (наблюдатель): приоритет у кандидатов со статусом, отличным от `offline`, затем — у кандидатов с наименьшим числом активных назначений; при равенстве выбор случайный. Для модераторов исключены роли СММ. Родитель ветки — текстовый канал `PANEL_CHANNEL_ID`; запасной вариант — текстовый канал, из которого открыли форму. `TICKETS_CATEGORY_ID` относится к синхронизации разрешений для старых каналов (`cogs/tickets.py:185–247`, `cogs/tickets.py:1106–1152`, `cogs/tickets.py:1237–1259`).
5. Под `_TICKET_CREATE_LOCK` резервируется номер, через Discord API создаётся приватная ветка `тикет-NNN • тема` с `invitable=False`, затем `save_ticket` записывает активный тикет и `status='open'` в историю одной транзакцией. Тема, ответственные, краткая анкета и состояние SLA записываются следующим вызовом `update_ticket_meta` (`cogs/tickets.py:1266–1298`, `database.py:552–581`, `database.py:618–649`).
6. Бот пытается добавить автора и ответственных, выставляет права для записи, публикует и закрепляет анкету с кнопками. В канал журнала отправляется карточка открытия, ID сообщения сохраняется в `active_tickets.log_message_id`. Канал ищется в порядке: `bot_settings.ticket_log_channel_id` → `Config.TICKET_LOG_CHANNEL_ID` → `bot_settings.log_channel_id` → `Config.LOG_CHANNEL_ID` (`cogs/tickets.py:1155–1215`, `cogs/tickets.py:1300–1377`, `cogs/tickets.py:425–463`).

### 2. Работа с открытым тикетом

- `on_message` обновляет `last_activity` по сообщениям людей в активном тикете; ответ персонала ставит `staff_replied=1`. Для сообщений игроков, не начинающихся с префикса команды, ищется точное или нечёткое совпадение с правилами `ticket_auto_replies` через `difflib`. В памяти хранится двухминутная задержка повторного ответа на пару «тикет + правило». Правила управляются через `ticket_reply` (`cogs/tickets.py:2425–2484`, `cogs/tickets.py:3306–3402`, `database.py:1233–1292`).
- `ticket_sla_task` проверяет необработанные тикеты каждые пять минут: через два часа повторно упоминает назначенных, через четыре пытается заменить их и обновляет карточку журнала. Кнопка «Передать» и `!transfer` запускают `transfer_ticket_staff`, который обновляет ответственных и завершает SLA для этого тикета (`cogs/tickets.py:760–773`, `cogs/tickets.py:1001–1103`, `cogs/tickets.py:2546–2687`, `database.py:717–724`).
- `add`, `remove`, `rename` доступны автору или персоналу. Для ветки меняется членство, для старого текстового канала — разрешения. `ticketban` и `ticketunban` управляют чёрным списком. При создании, добавлении и новом Discord-таймауте у пользователя с активным тикетом бот может сохранить мут в БД и через роль, а затем снять нативный таймаут для доступа к обращению (`cogs/tickets.py:2750–2860`, `cogs/tickets.py:2888–2927`, `cogs/tickets.py:3404–3442`).

### 3. Закрытие и чтение истории

1. Кнопка закрытия открывает `CloseReasonModal`; команда `close` принимает причину параметром. Раз в час `auto_close_task` проверяет `last_activity` по `AUTO_CLOSE_HOURS`. Ручной и автоматический пути сходятся в `close_ticket_process`, защищённом от повторного закрытия того же канала в текущем процессе. Если фоновая проверка находит уже архивированную или удалённую ветку, `delete_ticket` помечает запись в истории закрытой без создания нового транскрипта (`cogs/tickets.py:519–523`, `cogs/tickets.py:676–758`, `cogs/tickets.py:2486–2544`, `cogs/tickets.py:2725–2747`, `database.py:786–794`).
2. `save_transcript_to_file` читает историю Discord и сохраняет локальный UTF-8 `.txt` в `TRANSCRIPTS_DIR`: текст, время по Москве, имена и ID авторов, ссылки вложений. Автору бот пытается отправить ЛС с краткой перепиской в эмбеде; `.txt` прикладывается, если текст пришлось сократить (`cogs/tickets.py:305–371`, `cogs/tickets.py:525–589`).
3. Ветку бот архивирует и блокирует по умолчанию либо удаляет в режиме `delete`; при ошибке архивации пытается удалить. Старый отдельный канал удаляется. Бот обновляет карточку закрытия или отправляет отдельный эмбед в журнал, без приложения переписки в этом сценарии. При успешном завершении операции с Discord или если ветка уже удалена `DatabaseManager.close_ticket` сохраняет статус, причину, закрывшего и путь к файлу для записи с номером, затем убирает активную запись (`cogs/tickets.py:903–913`, `cogs/tickets.py:591–673`, `database.py:745–784`).
4. `history` показывает активные обращения, `ticket_history` — последние записи истории, `user_tickets` — обращения по ID, упоминанию или имени с просмотром текста и скачиванием файла. Старый HTML можно скачать, если файл сохранился. При отсутствии файла есть попытка показать последние сообщения из старого текстового канала (`cogs/tickets.py:2011–2062`, `cogs/tickets.py:2112–2205`, `cogs/tickets.py:2863–2886`, `cogs/tickets.py:3105–3210`).

## Данные и хранение

| Таблица / файл | Ключ и назначение | Реализация |
| --- | --- | --- |
| `active_tickets` | `dc_channel_id` — ID ветки или старого канала; автор, даты создания и активности, номер, тема, назначенные, `form_summary`, `log_message_id`, состояние SLA. | `database.py:184–202`, `database.py:475–496`, `database.py:680–692` |
| `ticket_history` | `ticket_num`; соответствующий Discord ID, автор, статус, даты, закрывший, причина, путь к транскрипту. Тема и анкета хранятся в активной записи и карточках Discord. | `database.py:203–219`, `database.py:618–649`, `database.py:745–794` |
| `ticket_counter`, `ticket_counter.txt` | Счётчик с резервной копией в текстовом файле рядом с БД. Перед инкрементом код сверяет максимум из активных и исторических номеров, счётчика БД и файла; резервирование через `BEGIN IMMEDIATE`. | `database.py:28–67`, `database.py:432–455`, `database.py:552–581` |
| `ticket_blacklist` | По Discord ID пользователя: причина, кем и когда внесён. | `database.py:242–247`, `database.py:887–903` |
| `ticket_auto_replies` | По ID правила: фразы, ответ, порог сходства, автор правила и дата. | `database.py:307–314`, `database.py:1187–1292` |
| `bot_settings` | Пары ключ–значение, например `ticket_close_mode`, `ticket_log_channel_id`, `spec_role_id`, `ticket_ping_role_ids` и `ticket_ping_role_ids:<тема>`. | `database.py:274–278`, `database.py:1011–1020`, `cogs/tickets.py:250–272`, `cogs/tickets.py:903–913` |
| `active_mutes` | По Discord ID пользователя и гильдии: время снятия и причина, в том числе при переносе таймаута в мут-роль. | `database.py:232–240`, `cogs/tickets.py:3432–3438` |
| Транскрипты (`TRANSCRIPTS_DIR`) | Отдельные файлы, в SQLite хранится путь. Бэкап `backup_db` копирует саму БД через SQLite API; транскрипты в эту копию не входят. | `cogs/tickets.py:305–348`, `database.py:1972–1999` |

## Интеграции

- **Discord Gateway и REST:** стандартный транспорт команд и событий; создание и изменение веток, управление ролями, чтение истории, ЛС и сообщения в канале журнала. В коде включены `message_content` и `members`; возможность выполнять операции зависит от прав бота и ролей в Discord (`main.py:219–230`, `cogs/tickets.py:1155–1215`, `cogs/tickets.py:1266–1375`). Собственный входящий HTTP-вебхук для тикетов или настройка внешнего вебхука в изученном потоке — не найдено. `interaction.followup` используется для штатных ответов на интеракцию (`cogs/tickets.py:74–106`).
- **Minecraft VanillaBridge:** `aiohttp` обслуживает WebSocket `/ws` с общим секретом `BRIDGE_SECRET` в заголовке `Authorization` или параметре запроса и HTTP-проверку `/health` (также `/`). Создание тикета не требует сетевого ответа от Minecraft. В коде досье игрока использует локальную БД, список игроков из `BridgeCog` и URL аватара (`cogs/bridge.py:178–198`, `cogs/bridge.py:579–608`, `cogs/tickets.py:375–419`). `SuspectCheckModal` существует, регистрация команды `/suspect`, описанной в README, в просмотренных когах не найдена (`README.md:12`, `cogs/tickets.py:706–733`).
- **Сопутствующие API:** Pterodactyl Client API для операций с прокси Velocity и получения ресурсов (`cogs/bridge.py:2997–3020`, `cogs/bridge.py:3266–3333`); `mc-heads.net` и `visage.surgeplay.com` для игровых скинов и изображений (`cogs/bridge_views.py:20–43`); `ipwho.is` и `ip-api.com` для IP-метаданных в модуле безопасности (`cogs/security.py:149–185`). При сбое системного DNS `main.py` может обратиться к публичным DNS-резолверам (`main.py:117`, `main.py:202–216`).

## Переменные окружения

`config.py` ищет `.env`, `.env.txt`, `config.env`, `bot.env` рядом с кодом и в рабочем каталоге; найденный файл загружается через `python-dotenv` без перезаписи заданного окружения. Для `SERVER_IP` есть отдельный поиск, который проверяет файлы раньше окружения. `.env.example` служит шаблоном. `config_sync.py` добавляет отсутствующие несекретные ключи при импорте `config.py`; эта операция управляется `VANILLA_ENV_SYNC` (`config.py:28–72`, `config.py:88–124`, `config_sync.py:57–88`).

| Назначение | Имена | Источник |
| --- | --- | --- |
| Авторизация Discord, прокси и сервер | `DISCORD_TOKEN`, `BOT_TOKEN`, `TOKEN`, `discord_token`, `bot_token`, `token`, `DISCORD_PROXY`, `HTTPS_PROXY`, `HTTP_PROXY`, `GUILD_ID` | `config.py:75–85`, `config.py:173–181` |
| Панель тикетов, категория старых каналов, авто-закрытие | `PANEL_CHANNEL_ID`, `TICKETS_CATEGORY_ID`, `AUTO_CLOSE_HOURS` | `config.py:182–183`, `config.py:238` |
| Роли тикетов и персонала | `MOD_ROLE_IDS`, `ADMIN_ROLE_IDS`, `SPEC_ROLE_ID`, `BUILDER_ROLE_ID`, `TICKET_SUPERVISOR_ROLE_ID`, `TICKET_PING_ROLE_ID` | `config.py:192–212` |
| Верификация и мут | `UNVERIFIED_ROLE_ID`, `VERIFIED_ROLE_ID`, `VERIFICATION_CHANNEL_ID`, `MUTE_ROLE_ID` | `config.py:214–220` |
| Каналы журнала и алертов | `TICKET_LOG_CHANNEL_ID`, `LOG_CHANNEL_ID`, `PUNISHMENT_LOG_CHANNEL_ID`, `ADMIN_LOG_CHANNEL_ID`, `ALTS_ALERT_CHANNEL_ID` | `config.py:185–190` |
| SQLite, транскрипты и синхронизация | `DB_PATH`, `TRANSCRIPTS_DIR`, `VANILLA_ENV_SYNC` | `config.py:28–36`, `config.py:236–237` |
| Мост и голосовые каналы статистики | `BRIDGE_CHANNEL_ID`, `EVENTS_CHANNEL_ID`, `COMMANDS_CHANNEL_ID`, `BRIDGE_PORT`, `SERVER_PORT`, `BRIDGE_SECRET`, `ONLINE_VOICE_CHANNEL_ID`, `TPS_VOICE_CHANNEL_ID`, `IP_VOICE_CHANNEL_ID`, `STATS_CATEGORY_ID`, `STATS_VOICE_CATEGORY_ID` | `config.py:241–251` |
| Функции моста | `BRIDGE_ENABLE_ALTS_CHECK`, `BRIDGE_ENABLE_MAINTENANCE_SYNC`, `BRIDGE_ENABLE_STATS_CHANNELS` | `config.py:253–257` |
| Публичный адрес Minecraft и ссылки | `SERVER_IP`, `PUBLIC_SERVER_IP`, `MINECRAFT_PUBLIC_IP`, `MC_SERVER_IP`, `SITE_URL`, `DISCORD_URL`, `TELEGRAM_URL`, `VK_URL`, `DONATE_URL`, `RULES_URL` | `config.py:88–124`, `config.py:222–234` |
| Pterodactyl | `PTERODACTYL_URL`, `PTERODACTYL_API_KEY`, `PTERODACTYL_PROXY_SERVER_ID` | `config.py:259–262` |

В `.env.example` также есть `IP_SESSION_HOURS`, `ENABLE_LOGIN_2FA`, `LOGIN_2FA_TIMEOUT_SEC`; чтение этих ключей в конфигурации и загружаемых Python-когах не найдено. Настройки служебных каналов, ролей и способа закрытия могут храниться в `bot_settings`. Приоритет БД и `Config` задаётся в каждом обработчике: например, для роли «Спек» сначала проверяется `Config`, для роли мута — БД (`cogs/tickets.py:121–149`, `cogs/verification.py:192–212`).

## Соглашения и точки расширения

- Команды группируются в `commands.Cog`. Пользовательские команды часто гибридные, с английским именем, русскими алиасами и описаниями (`cogs/tickets.py:2704–2727`). Префиксы задаются в `Config.COMMAND_PREFIXES`; нативные слэш-команды регистрируются через `tree.sync` (`config.py:239`, `main.py:273–278`). Справку редактируют в `cogs/info.py`. В `tests/test_bot_logic.py:542–552` есть проверка количества декораторов слэш-команд с запасом до ограничения Discord.
- Новый cog следует образцу `setup(bot)` → `bot.add_cog(...)` → прописанный `load_extension` в `main.py`. События обрабатываются через `@commands.Cog.listener()`, периодические операции — `@tasks.loop` с `before_loop` и отменой в `cog_unload` (`cogs/tickets.py:2382–2396`, `cogs/tickets.py:2425`, `cogs/tickets.py:2542–2547`).
- Новая тема проходит через `TICKET_TOPICS`, `TOPIC_SHORT_NAMES`, `build_ticket_modal` и `on_submit` формы. Постоянные компоненты используют `timeout=None`, стабильные `custom_id` и регистрацию `add_view`. Существующие `_safe_*` выбирают между первым ответом и `followup`; оформление — `AG` и `Colors`, сообщения об ошибках — в журнал `VanillaBot.*` (`cogs/tickets.py:19`, `cogs/tickets.py:60–118`, `cogs/tickets.py:784–900`, `cogs/tickets.py:1847–1934`, `main.py:243–246`).
- Проверки доступа разные: `is_mod_or_admin` учитывает владельца сервера, администраторов, `MOD_ROLE_IDS` и роль «Спек» по ID или имени; `can_manage_ticket` разрешает управление и автору. Для передачи `_can_transfer_ticket` проверяет администратора, владельца сервера, `ADMIN_ROLE_IDS` или роль из `MOD_ROLE_IDS` без СММ (`cogs/tickets.py:275–302`, `cogs/tickets.py:984–998`).
- Схема и миграции сосредоточены в `DatabaseManager`. В обработчиках тикетов `_async_db_call` выполняет синхронные методы SQLite в потоке и повторяет вызов при `locked`/`busy`. Пакет тестов выставляет `VANILLA_ENV_SYNC` через `setdefault`; тесты БД создают временные каталоги (`cogs/tickets.py:27–57`, `tests/__init__.py:1–4`, `tests/test_database.py:12–20`).

## Что проверить позже

| Место | Наблюдение и риск |
| --- | --- |
| `cogs/tickets.py:1266–1305`, `cogs/tickets.py:1347–1375` | Номер резервируется до запроса в Discord, поэтому при сбое возможны пропуски. Создание ветки, запись в БД, добавление участников и отправка карточки — разные операции. При частичном сбое ветка может остаться без записи, автор — без доступа, а карточка — без привязки к тикету. |
| `cogs/tickets.py:869–884`, `cogs/tickets.py:2497–2518`, `database.py:739–743` | Проверка дубликата считает отсутствие ветки в кэше текущей гильдии поводом закрыть запись, без запроса `fetch_channel`. Фоновая проверка делает такой запрос. Поиск активного тикета идёт по ID пользователя; стоит проверить холодный кэш и работу с несколькими гильдиями. |
| `cogs/tickets.py:2011–2062`, `cogs/tickets.py:3150–3210` | Просмотр живой переписки использует `guild.get_channel` и `discord.TextChannel`; новые приватные ветки этот путь не покрывает. У `!user_tickets` ответ с чувствительными данными идёт через префиксный `Context`; `ephemeral` применим к интеракции Discord, поэтому видимость префиксного ответа требует проверки. |
| `cogs/tickets.py:591–671` | Даже если архивация и удаление не удались, карточка журнала может показать закрытие, а запись в БД остаться активной. Отдельно стоит проверить закрытие при недоступной истории Discord или закрытых ЛС. |
| `cogs/tickets.py:1119–1126`, `main.py:220–223`, `cogs/tickets.py:1243–1247` | Выбор персонала опирается на статус, но `presences` явно не включён. Настройки `ticket_ping_role_ids` читаются командой и интерфейсом (`cogs/tickets.py:2350`, `cogs/tickets.py:3034`), создание упоминает автора и выбранных сотрудников. Стоит проверить, соответствует ли это ожиданиям персонала. |
| `cogs/verification.py:239–259`, `cogs/tickets.py:1155–1215`, `cogs/tickets.py:3420–3442` | Мут-роль может запрещать запись в ветках на уровне родителя. Код меняет права родительского канала и для доступа к тикету снимает нативный таймаут после назначения роли. Результат зависит от иерархии и сочетания переопределений Discord. |
| `cogs/tickets.py:1391–1418`, `requirements.txt:1` | Формы импортируются при старте и используют `ui.TextDisplay`, `ui.Label` и `ui.RadioGroup`. Нужно сверить их наличие с заявленной нижней границей `discord.py` и версией на хостинге. |
| `main.py:356–376`, `cleanup.py:87–99` | Первая очистка может переместить старую повреждённую БД из корня до второго вызова очистки с `DatabaseManager`, который мог бы извлечь записи. Нужна проверка сценария восстановления на копиях. |
| `README.md:12`, `README.md:104`, `README.md:259–263` | README описывает каналы и генерацию HTML, а новые тикеты — приватные ветки с `.txt` (`cogs/tickets.py:1270–1275`, `cogs/tickets.py:305–307`). В списке файлов для выкладки отсутствует `cleanup.py`, который импортирует `main.py:19`. Пример имени JAR в README содержит версию `1.0`, в `scratch/VanillaBridgeProject/pom.xml:8` указана `1.5`. |

## Что определить не удалось

- Команда сборки Python-бота, отдельная команда тестов Java-плагина и внешняя настройка вебхуков для тикетов — не найдено в изученных источниках.
- Фактические версии Python и пакетов на хостинге, минимальная рабочая версия `discord.py` для всех форм, используемый способ деплоя и реальные права ролей Discord не подтверждены по исходникам.
- Рабочие данные (состояние БД, доступность сохранённых транскриптов, состав и значения `.env`) не исследовались. Команды запуска, сборки и тестов приведены по источникам; их результаты не проверялись.
