import os

os.environ.setdefault("VANILLA_ENV_SYNC", "0")

import asyncio
import unittest
from types import SimpleNamespace

from cogs.bridge import BridgeCog
from cogs.security import AltActionView, check_ip_intel


class BridgeLogicTests(unittest.TestCase):
    def test_websocket_keeps_connection_when_host_has_port(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from aiohttp.web_request import BaseRequest
        from unittest.mock import AsyncMock, Mock, patch
        from yarl import URL
        from config import Config

        async def scenario():
            bridge = BridgeCog.__new__(BridgeCog)
            bridge._sockets_lock = asyncio.Lock()
            bridge.active_sockets = set()
            bridge._socket_meta = {}
            bridge._socket_stats = {}
            bridge._disconnect_history = []
            bridge._background_tasks = set()
            bridge.pending_queries = {}
            bridge.maintenance_enabled = False
            bridge.bot = Mock()
            bridge.sync_staff_to_minecraft = AsyncMock()
            bridge.ensure_season3_synced = AsyncMock()
            bridge.update_bot_presence = AsyncMock()
            bridge._recompute_stats = Mock()
            app = web.Application()
            app.router.add_get('/ws', bridge.websocket_handler)

            # Older aiohttp versions fail to construct request.url for a normal Host with a port.
            def legacy_url(request):
                return URL.build(scheme=request.scheme, host=request.host)

            with patch.object(BaseRequest, 'url', property(legacy_url)), patch.object(Config, 'BRIDGE_SECRET', 'fixture-secret'):
                async with TestClient(TestServer(app)) as client:
                    headers = {'Authorization': 'Bearer fixture-secret'}
                    socket = await client.ws_connect('/ws', headers=headers)
                    await socket.send_json({'type': 'handshake', 'server_id': 'test', 'protocol_version': 1})
                    response = await socket.receive_json(timeout=2)
                    self.assertEqual(response['type'], 'bridge_capabilities')
                    meta = next(iter(bridge._socket_meta.values()))
                    self.assertEqual((meta['server_id'], meta['port']), ('test', client.server.port))

                    async with client.get('/ws', headers=headers) as http_response:
                        self.assertEqual(http_response.status, 400)
                    await socket.send_json({'type': 'ping', 'time': 123})
                    self.assertEqual(await socket.receive_json(timeout=2), {'type': 'pong', 'timestamp': 123})
                    self.assertEqual(len(bridge.active_sockets), 1)
                    pending = asyncio.create_task(bridge.query_minecraft({"type": "query_status"}, timeout=30))
                    self.assertEqual((await socket.receive_json(timeout=2))["type"], "query_status")
                    await socket.close()
                    self.assertIsNone(await asyncio.wait_for(pending, timeout=2))
                    self.assertFalse(bridge.pending_queries)
                self.assertFalse(bridge.active_sockets)
                self.assertFalse(bridge._socket_meta)

        asyncio.run(scenario())

    def test_missing_rules_file_leaves_the_official_link_available(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from cogs import server_rules
        from config import Config

        with TemporaryDirectory() as folder, patch.object(server_rules, 'RULES_FILE', Path(folder) / 'SERVER_RULES.md'):
            with self.assertLogs(server_rules.logger, level='WARNING'):
                rules = server_rules._load_rules()
        self.assertEqual(rules, [])
        with patch.object(server_rules, 'SERVER_RULES', rules):
            self.assertIn(Config.RULES_URL, server_rules.build_rules_overview().description)

    def test_mspt_is_recorded_without_performance_alerts(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import bridge

        async def scenario():
            channel = Mock(spec=discord.TextChannel, send=AsyncMock())
            fake = SimpleNamespace(
                bot=Mock(get_channel=Mock(return_value=channel)), _socket_stats={},
                mc_online=0, had_explicit_server_stop=False,
            )
            fake._recompute_stats = BridgeCog._recompute_stats.__get__(fake)
            with patch.object(bridge.time, "time") as clock:
                for index, mspt in enumerate((65, 20, 55, 55, 62)):
                    clock.return_value = 1_000 + 5 * index
                    await BridgeCog.handle_minecraft_packet(fake, {"type": "stats", "tps": 12, "mspt": mspt})
            channel.send.assert_not_awaited()
            self.assertEqual((fake.mc_tps, fake.mc_mspt, fake.last_stats_time), (12, 62, 1_020))

        asyncio.run(scenario())

    def test_cancelled_bridge_send_cleans_pending_query(self):
        async def scenario():
            entered = asyncio.Event()
            bridge = BridgeCog.__new__(BridgeCog)
            bridge.active_sockets = {object()}
            bridge.pending_queries = {}

            async def broadcast(_):
                entered.set()
                await asyncio.Future()

            bridge.broadcast_packet = broadcast
            task = asyncio.create_task(bridge.query_minecraft({"type": "query_status"}))
            await entered.wait()
            future = next(iter(bridge.pending_queries.values()))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(bridge.pending_queries)
            self.assertTrue(future.cancelled())

        asyncio.run(scenario())

    def test_multi_server_stats_aggregate(self):
        fake = SimpleNamespace(
            _socket_stats={},
            mc_online=0,
            mc_max=0,
            mc_tps=20.0,
            mc_mspt=20.0,
            mc_mem_used=0,
            mc_mem_max=0,
            mc_players=[],
        )
        recompute = BridgeCog._recompute_stats.__get__(fake)
        fake._socket_stats[1] = {
            "online": 3, "max": 20, "tps": 19.5, "mspt": 30.0,
            "mem_used": 100, "mem_max": 200, "players": ["A", "B", "C"],
        }
        fake._socket_stats[2] = {
            "online": 2, "max": 10, "tps": 20.0, "mspt": 20.0,
            "mem_used": 50, "mem_max": 100, "players": ["D", "E"],
        }
        recompute()
        self.assertEqual(fake.mc_online, 5)
        self.assertEqual(fake.mc_max, 30)
        self.assertEqual(fake.mc_tps, 19.5)
        self.assertEqual(fake.mc_mspt, 30.0)
        self.assertEqual(fake.mc_players, ["A", "B", "C", "D", "E"])

        fake._socket_stats.pop(1)
        recompute()
        self.assertEqual(fake.mc_online, 2)
        self.assertEqual(fake.mc_players, ["D", "E"])

        fake._socket_stats.clear()
        recompute()
        self.assertEqual(fake.mc_online, 0)
        self.assertEqual(fake.mc_players, [])

    def test_link_and_2fa_completely_removed(self):
        from cogs import bridge_views
        self.assertFalse(hasattr(bridge_views, "AccountLinkView"))
        self.assertFalse(hasattr(bridge_views, "LinkModal"))
        self.assertFalse(hasattr(bridge_views, "PermanentLinkPanelView"))
        self.assertFalse(hasattr(BridgeCog, "link_cmd"))
        self.assertFalse(hasattr(BridgeCog, "unlink_cmd"))
        self.assertFalse(hasattr(BridgeCog, "link_panel_cmd"))

    def test_say_command_mentions_safety_and_reset_top_deaths(self):
        import tempfile
        from database import DatabaseManager
        from cogs.utility import UtilityCog
        cog_cmd = UtilityCog.say_cmd
        self.assertEqual(cog_cmd.name, "say")

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(os.path.join(tmp, "top_reset.db"))
            db.record_player_death("Steve", "упал")
            db.record_death_coords("Steve", "world", 10, 64, -20, "упал")
            self.assertEqual(db.get_player_deaths("Steve")[0], 1)
            db.reset_top_deaths()
            self.assertEqual(db.get_player_deaths("Steve")[0], 0)
            self.assertIsNone(db.get_death_coords("Steve"))
            db.close()

    def test_alt_check_auto_vs_manual(self):
        fake = SimpleNamespace(_alt_check_requests={}, _alt_check_manual={})
        register = BridgeCog.register_alt_check.__get__(fake)
        consume = BridgeCog.consume_alt_check.__get__(fake)

        register("Auto", ttl=5)
        self.assertTrue(consume("Auto"))
        self.assertFalse(consume("Auto"))

        register("Manual", ttl=5, manual=True)
        self.assertFalse(consume("Manual"))

        register("Expired", ttl=1)
        fake._alt_check_requests["expired"] = 0
        self.assertFalse(consume("Expired"))

    def test_alt_action_state_from_db(self):
        db = SimpleNamespace(
            get_security_alert=lambda message_id: (
                {"player": "P", "banned_nick": "B", "banned_reason": "R", "ip": "1.2.3.4"}
                if message_id == 77 else None
            )
        )
        view = AltActionView("", "", "", db)
        state = view._state(SimpleNamespace(message=SimpleNamespace(id=77)))
        self.assertEqual(state, ("P", "B", "R", "1.2.3.4"))

    def test_local_ip_is_not_external(self):
        result = asyncio.run(check_ip_intel("127.0.0.1"))
        self.assertFalse(result["is_vpn"])
        self.assertEqual(result["country"], "Локальный")

    def test_alert_channel_prefers_bans_name_over_events(self):
        from cogs.security import SecurityCog
        cog = SecurityCog(SimpleNamespace(guilds=[]))
        cog.db = SimpleNamespace(get_setting=lambda k: None)
        cog._resolve_channel = lambda cid: asyncio.sleep(0, result=SimpleNamespace(id=cid, name=f"ch_{cid}"))
        cog._can_send_to = lambda c: True

        ban_ch = SimpleNamespace(id=101, name="баны", send=True)
        events_ch = SimpleNamespace(id=202, name="события", send=True)
        guild = SimpleNamespace(text_channels=[events_ch, ban_ch])
        cog.bot = SimpleNamespace(get_guild=lambda gid: guild, guilds=[guild])

        resolved = asyncio.run(cog._get_alert_channel())
        self.assertEqual(resolved.id, 101)

    def test_env_bool_parser_and_feature_flags(self):
        from config import Config, _env_bool

        self.assertTrue(_env_bool("NON_EXISTENT_VAR", True))
        self.assertFalse(_env_bool("NON_EXISTENT_VAR", False))

        os.environ["TEST_FLAG_ON"] = "true"
        os.environ["TEST_FLAG_OFF"] = "0"
        self.assertTrue(_env_bool("TEST_FLAG_ON", False))
        self.assertFalse(_env_bool("TEST_FLAG_OFF", True))

        self.assertIsInstance(Config.BRIDGE_ENABLE_ALTS_CHECK, bool)
        self.assertIsInstance(Config.BRIDGE_ENABLE_MAINTENANCE_SYNC, bool)
        self.assertIsInstance(Config.BRIDGE_ENABLE_STATS_CHANNELS, bool)

    def test_is_private_or_docker_ip(self):
        from config import _is_private_or_docker_ip

        # Системные и приватные адреса Docker / Pterodactyl / LAN
        self.assertTrue(_is_private_or_docker_ip("172.18.0.1"))
        self.assertTrue(_is_private_or_docker_ip("172.17.0.1"))
        self.assertTrue(_is_private_or_docker_ip("172.31.255.255"))
        self.assertTrue(_is_private_or_docker_ip("10.0.0.1"))
        self.assertTrue(_is_private_or_docker_ip("192.168.1.1"))
        self.assertTrue(_is_private_or_docker_ip("127.0.0.1"))
        self.assertTrue(_is_private_or_docker_ip("0.0.0.0"))
        self.assertTrue(_is_private_or_docker_ip("localhost"))
        self.assertTrue(_is_private_or_docker_ip(""))
        self.assertTrue(_is_private_or_docker_ip("172.18.0.1:25565"))

        # Публичные домены и внешние IP
        self.assertFalse(_is_private_or_docker_ip("play.vanillaland.fun"))
        self.assertFalse(_is_private_or_docker_ip("play.vanillaland.fun:25565"))
        self.assertFalse(_is_private_or_docker_ip("vanillaland.fun"))
        self.assertFalse(_is_private_or_docker_ip("95.216.123.45"))

    def test_resolve_server_ip_ignores_docker_private_ips(self):
        from config import _resolve_server_ip

        old_srv = os.environ.get("SERVER_IP")
        old_mc = os.environ.get("MC_SERVER_IP")
        try:
            # Если Pterodactyl передал Docker IP 172.18.0.1
            os.environ["SERVER_IP"] = "172.18.0.1"
            os.environ["MC_SERVER_IP"] = "0.0.0.0"
            resolved = _resolve_server_ip()
            self.assertEqual(resolved, "play.vanillaland.fun")

            # Если задан реальный публичный домен
            os.environ["MC_SERVER_IP"] = "play.vanillaland.fun"
            resolved2 = _resolve_server_ip()
            self.assertEqual(resolved2, "play.vanillaland.fun")
        finally:
            if old_srv is not None:
                os.environ["SERVER_IP"] = old_srv
            else:
                os.environ.pop("SERVER_IP", None)
            if old_mc is not None:
                os.environ["MC_SERVER_IP"] = old_mc
            else:
                os.environ.pop("MC_SERVER_IP", None)

    def test_get_next_ticket_number_transaction_safe(self):
        import tempfile
        from database import DatabaseManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_tickets.db")
            db = DatabaseManager(db_file, tmp_dir)
            n1 = db.get_next_ticket_number()
            n2 = db.get_next_ticket_number()
            n3 = db.get_next_ticket_number()
            self.assertEqual(n1, 1)
            self.assertEqual(n2, 2)
            self.assertEqual(n3, 3)
            db.close()

    def test_offline_mail_flow(self):
        import tempfile
        from database import DatabaseManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_mail.db")
            db = DatabaseManager(db_file, tmp_dir)
            
            # Начальное состояние: 0 писем
            self.assertEqual(db.count_unread_mail("Alex"), 0)
            
            # Отправка писем
            id1 = db.send_offline_mail("Steve", "Alex", "Привет! Нужна помощь на спавне.")
            id2 = db.send_offline_mail("Bob", "ALEX", "Забери алмазы из сундука.")
            self.assertGreater(id1, 0)
            self.assertGreater(id2, 0)

            # Проверка количества
            self.assertEqual(db.count_unread_mail("alex"), 2)

            # Чтение
            mails = db.get_unread_mail("alex")
            self.assertEqual(len(mails), 2)
            self.assertEqual(mails[0]["sender"], "Steve")
            self.assertEqual(mails[1]["sender"], "Bob")

            # Отметка о прочтении
            read_cnt = db.mark_mail_read("alex")
            self.assertEqual(read_cnt, 2)
            self.assertEqual(db.count_unread_mail("alex"), 0)
            db.close()

    def test_suspect_summary(self):
        import tempfile
        from database import DatabaseManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_suspect.db")
            db = DatabaseManager(db_file, tmp_dir)
            
            # Фиксируем IP для подозреваемого и его твинка
            db.record_player_ip("Griefer", "198.51.100.15")
            db.record_player_ip("AltGriefer", "198.51.100.15")
            db.save_security_alert(1001, "Griefer", "BannedUser", "Griefing", "198.51.100.15")

            summary = db.get_suspect_summary("griefer")
            self.assertEqual(summary["player_name"], "griefer")
            self.assertIn("198.51.100.15", summary["ips"])
            
            # Должен обнаружить твинк AltGriefer
            alt_names = [a["player_name"] for a in summary["alts"]]
            self.assertIn("AltGriefer", alt_names)
            
            # Должен подтянуть алерт
            self.assertEqual(len(summary["alerts"]), 1)
            self.assertEqual(summary["alerts"][0]["banned_nick"], "BannedUser")
            db.close()

    def test_profile_card_renderer(self):
        from cogs.inventory_renderer import render_profile_card
        buf = render_profile_card(
            player_name="Steve",
            is_online=True,
            playtime_str="120 ч",
            diamonds=540,
            debris=18,
            kills=42,
            deaths=12,
            kd_ratio=3.5,
            world_name="Верхний мир",
            level=30,
        )
        self.assertIsNotNone(buf)
        data = buf.getvalue()
        # Проверяем сигнатуру PNG (8 байт: 89 50 4E 47 0D 0A 1A 0A)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(data), 5000)

    def test_bridge_status_embed_and_top_season_view(self):
        from cogs.bridge import TopLeaderboardView

        fake = SimpleNamespace(
            active_sockets={1},
            bot=SimpleNamespace(start_time=0.0),
            bot_start_time=0.0,
            sites=[],
            db=SimpleNamespace(get_active_season=lambda: 4),
            _socket_meta={
                1: {
                    "server_id": "main",
                    "ws_url": "wss://bridge.vanillaland.fun/ws",
                    "remote_ip": "127.0.0.1",
                    "connected_at": 0.0,
                    "last_packet_at": 10.0,
                    "last_packet_type": "stats",
                    "packets_rx": 12,
                    "last_rtt_ms": 14.5,
                    "client_disconnect_reason": "Heartbeat timeout",
                }
            },
            _socket_stats={1: {"online": 5, "max": 100, "tps": 19.95, "mspt": 11.2, "mem_used": 2048, "mem_max": 8192}},
            _disconnect_history=[{"time_str": "2026-11-24 20:00:00", "server_id": "main", "duration_sec": 300, "reason": "WS close=1006"}],
            last_stats_time=10.0,
        )
        status_emb = BridgeCog._build_bridge_status_embed(fake, {1: 14.5})
        self.assertIn("Диагностика WebSocket-моста", status_emb.title)
        self.assertIn("4 сезон", status_emb.description)
        self.assertTrue(any("main" in f.name for f in status_emb.fields))

        async def _build_views():
            v3 = TopLeaderboardView({"playtime": [{"player": "Veteran", "value": 72000, "skin": ""}]}, season=3)
            v4 = TopLeaderboardView({"playtime": [{"player": "NewPlayer", "value": 36000, "skin": ""}]}, season=4)
            return v3.build_embed(), v4.build_embed()

        e3, e4 = asyncio.run(_build_views())
        self.assertIn("3 сезон", e3.title)
        self.assertIn("4 сезон", e4.title)
        combined = f"{e3.title} {e3.description} {e3.footer.text} {e4.title} {e4.description} {e4.footer.text}".lower()
        self.assertNotIn("старый", combined)
        self.assertNotIn("новый", combined)

        # Проверяем /setup_channels embed
        fake.db = SimpleNamespace(get_setting=lambda k: "123456" if k == "events_channel_id" else None)
        ch_emb = BridgeCog._build_setup_channels_embed(fake, SimpleNamespace(id=1, icon=None, me=None))
        self.assertIn("Настройка каналов бота", ch_emb.title)
        self.assertTrue(any("123456" in f.value for f in ch_emb.fields))

        # Проверяем перевод смертей и отсутствие двойного экранирования **
        from cogs.bridge import translate_death_message
        d1 = translate_death_message("natadey was skewered by a falling stalactite", "natadey")
        self.assertEqual(d1, "**natadey** проткнут падающим сталактитом")
        d2 = translate_death_message("EvgeniiZloy111 was slain by Zombie", "EvgeniiZloy111")
        self.assertEqual(d2, "**EvgeniiZloy111** погиб в бою с **Зомби**")

        # Проверяем /stats_graph рендер и парсер длительности розыгрышей
        from cogs.giveaways import parse_giveaway_duration, build_giveaway_embed
        self.assertEqual(parse_giveaway_duration("2h"), 7200)
        self.assertEqual(parse_giveaway_duration("1d"), 86400)
        gw_emb = build_giveaway_embed(
            {"id": 1, "prize": "500 алмазов", "description": "", "winners_count": 1, "end_timestamp": 1800000000, "require_link": False, "host_id": 10, "status": "active", "winners": []},
            5,
        )
        self.assertIn("Розыгрыш", gw_emb.title)

        png_buf = BridgeCog._render_stats_graph_png(
            [
                {"ts": 1700000000.0, "online": 12, "max_players": 100, "tps": 19.9, "mspt": 11.0},
                {"ts": 1700000600.0, "online": 24, "max_players": 100, "tps": 19.6, "mspt": 14.0},
            ],
            "24 часа",
        )
        self.assertTrue(png_buf.getvalue().startswith(b"\x89PNG\r\n\x1a\n"))

        # Проверяем лимит Discord 1024 символа в каждом поле всех справка-эмбедов
        from cogs.info import (
            build_overview_embed,
            build_bridge_embed,
            build_tickets_embed,
            build_utility_embed,
            build_mod_help_embed,
        )
        for builder in (build_overview_embed, build_bridge_embed, build_tickets_embed, build_utility_embed, build_mod_help_embed):
            emb = builder(None, True) if builder is build_overview_embed else builder(None)
            for idx, field in enumerate(emb.fields):
                self.assertLessEqual(len(field.value), 1024, f"{builder.__name__} field[{idx}] exceeded 1024 chars")

    def test_new_features_phishing_rules_and_topics(self):
        from cogs.logs import PHISHING_REGEX
        from cogs.info import SERVER_RULES
        from cogs.tickets import TICKET_TOPICS

        self.assertIsNotNone(PHISHING_REGEX.search("https://discrod-nitro.ru/gift"))
        self.assertIsNone(PHISHING_REGEX.search("https://vanillaland.fun"))
        self.assertGreaterEqual(len(SERVER_RULES), 8)
        for key in ("help", "report", "mod_report", "account", "shop_rent", "event", "tech"):
            self.assertIn(key, TICKET_TOPICS)
            self.assertLessEqual(len(TICKET_TOPICS[key]["desc"]), 100)

        import inspect
        from cogs.tickets import _safe_send_interaction
        self.assertIn("view", inspect.signature(_safe_send_interaction).parameters)

    def test_ticket_timeout_transfers_to_mute_role(self):
        import asyncio
        import tempfile
        import os
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, MagicMock, patch
        import discord
        from database import DatabaseManager
        from cogs.tickets import _ensure_member_can_write_in_ticket

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db = None
        try:
            db = DatabaseManager(db_path)
            mute_role = MagicMock(spec=discord.Role)
            mute_role.id = 999
            mute_role.__gt__ = lambda self_r, other: False
            bot_top = MagicMock()
            bot_top.__gt__ = lambda self_r, other: True
            bot_top.__le__ = lambda self_r, other: False

            guild = MagicMock(spec=discord.Guild)
            guild.id = 123
            guild.me = MagicMock()
            guild.me.top_role = bot_top

            member = MagicMock(spec=discord.Member)
            member.id = 456
            member.roles = []
            member.is_timed_out.return_value = True
            member.timed_out_until = datetime.now(timezone.utc) + timedelta(minutes=30)
            member.add_roles = AsyncMock()
            member.timeout = AsyncMock()

            with patch("cogs.verification.get_mute_role", return_value=mute_role):
                changed = asyncio.run(_ensure_member_can_write_in_ticket(member, guild, db))

            self.assertTrue(changed)
            member.add_roles.assert_awaited_once()
            member.timeout.assert_awaited_once_with(None, reason="Доступ к тикету (мут сохранён через роль)")
            self.assertTrue(db.is_user_muted(456, 123))
        finally:
            if db is not None:
                db.close()
            if os.path.exists(db_path):
                os.remove(db_path)

    def test_topic_ping_roles_and_inline_transcript(self):
        import tempfile
        import os
        from database import DatabaseManager
        from cogs.tickets import get_ticket_ping_role_ids, format_transcript_inline

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        fd_txt, txt_path = tempfile.mkstemp(suffix=".txt")
        os.close(fd_txt)
        try:
            db = DatabaseManager(db_path)
            db.set_setting("ticket_ping_role_ids", "111,222")
            db.set_setting("ticket_ping_role_ids:tech", "333")
            self.assertEqual(get_ticket_ping_role_ids(db, "tech"), [333])
            self.assertEqual(get_ticket_ping_role_ids(db, "help"), [111, 222])

            with open(txt_path, "w", encoding="utf-8") as f:
                f.write("===\nТРАНСКРИПТ\nСервер\nДата\n===\n[12:00] Player (123456789012345678): Привет\n")
            preview, truncated = format_transcript_inline(txt_path)
            self.assertFalse(truncated)
            self.assertIn("[12:00] Player: Привет", preview)
        finally:
            try:
                db.close()
            except Exception:
                pass
            for p in (db_path, txt_path):
                if os.path.exists(p):
                    os.remove(p)

    def test_scheduled_posts_and_time_parser(self):
        import tempfile
        import os
        import time
        from database import DatabaseManager
        from cogs.info import parse_schedule_time

        ts_rel = parse_schedule_time("30m")
        self.assertIsNotNone(ts_rel)
        self.assertGreater(ts_rel, time.time() + 1700)

        ts_hhmm = parse_schedule_time("23:59")
        self.assertIsNotNone(ts_hhmm)
        self.assertIsNone(parse_schedule_time("invalid_time"))

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db = None
        try:
            db = DatabaseManager(db_path)
            pid = db.add_scheduled_post(1472600303051210937, 1, "Admin", "Вайп", "Скоро открытие", time.time() - 5)
            due = db.get_due_scheduled_posts(time.time())
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["id"], pid)
            self.assertTrue(db.delete_scheduled_post(pid))
            self.assertEqual(db.list_scheduled_posts(), [])
        finally:
            if db is not None:
                db.close()
            if os.path.exists(db_path):
                os.remove(db_path)

    def test_get_all_mute_roles_includes_ogranichenniy(self):
        from unittest.mock import MagicMock
        import discord
        from cogs.verification import get_all_mute_roles

        r_lim = MagicMock(spec=discord.Role)
        r_lim.id = 101
        r_lim.name = "Ограниченный"
        r_other = MagicMock(spec=discord.Role)
        r_other.id = 102
        r_other.name = "Игрок"

        guild = MagicMock(spec=discord.Guild)
        guild.roles = [r_other, r_lim]
        guild.get_role.return_value = None

        roles = get_all_mute_roles(guild, None)
        self.assertIn(r_lim, roles)
        self.assertNotIn(r_other, roles)

    def test_db_cleanup_old_records_and_image_cache_limit(self):
        import tempfile
        import os
        import time
        from database import DatabaseManager
        from cogs.logs import LogsCog

        self.assertEqual(LogsCog.MAX_IMAGE_CACHE_BYTES, 32 * 1024 * 1024)

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db = DatabaseManager(db_path)
        try:
            old_ts = time.time() - 100 * 86400
            with db._get_connection() as conn:
                conn.execute(
                    "INSERT INTO server_stats_history (ts, online, max_players, tps, mspt) VALUES (?, 1, 10, 20.0, 10.0)",
                    (old_ts,),
                )
                conn.execute(
                    "INSERT INTO login_history (player_name, ip, login_time, status) VALUES ('Old', '1.1.1.1', ?, 'SUCCESS')",
                    (old_ts,),
                )
            res = db.cleanup_old_records(days=90)
            self.assertEqual(res["server_stats_history"], 1)
            self.assertEqual(res["login_history"], 1)
        finally:
            db.close()
            if os.path.exists(db_path):
                os.remove(db_path)

    def test_global_slash_command_limit_under_100(self):
        import discord
        from discord.ext import commands
        from unittest.mock import AsyncMock

        from cogs.giveaways import GiveawaysCog
        from cogs.info import InfoCog
        from cogs.logs import LogsCog
        from cogs.moderation import ModerationCog
        from cogs.security import SecurityCog
        from cogs.tickets import TicketsCog
        from cogs.utility import UtilityCog
        from cogs.verification import VerificationCog

        async def check_catalog():
            async with commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None) as bot:
                for cls in (TicketsCog, InfoCog, ModerationCog, UtilityCog, VerificationCog, LogsCog, BridgeCog, SecurityCog, GiveawaysCog):
                    cog = cls.__new__(cls)
                    cog.cog_load = AsyncMock()
                    cog.cog_unload = AsyncMock()
                    await bot.add_cog(cog)

                names = {command.name for command in bot.tree.get_commands(type=discord.AppCommandType.chat_input)}
                self.assertLessEqual(len(names), 98, f"Too many global slash commands ({len(names)} > 98)")
                for name in ("world", "tps", "time"):
                    self.assertNotIn(name, names)
                    self.assertIsNotNone(bot.get_command(name))
                for name in ("mbanip", "munbanip", "mmuteip", "munmuteip", "db_backup", "rules_sync", "remind", "ticket_duty"):
                    self.assertIn(name, names)
                    self.assertIsNotNone(bot.get_command(name))

        asyncio.run(check_catalog())

    def test_ticket_modals_random_staff_and_log_channel(self):
        async def _run():
            import discord
            from unittest.mock import MagicMock
            from config import Config
            from cogs.tickets import (
                TICKET_TOPICS,
                build_ticket_modal,
                pick_random_staff_for_ticket,
            )

            self.assertEqual(Config.TICKET_LOG_CHANNEL_ID, 1578702145996456026)

            for topic_key in TICKET_TOPICS:
                modal = build_ticket_modal(topic_key, None, None)
                payload = modal.to_components()
                self.assertGreaterEqual(len(payload), 1)
                self.assertLessEqual(len(payload), 5)

            mod_online = MagicMock(id=101, bot=False, status=discord.Status.online)
            mod_offline = MagicMock(id=102, bot=False, status=discord.Status.offline)
            smm_member = MagicMock(id=103, bot=False, status=discord.Status.online)
            spec_online = MagicMock(id=201, bot=False, status=discord.Status.online)

            mod_role = MagicMock(name="Модератор")
            mod_role.name = "Модератор"
            mod_role.members = [mod_online, mod_offline]
            smm_role = MagicMock(name="СММ")
            smm_role.name = "СММ"
            smm_role.members = [smm_member]
            spec_role = MagicMock(name="Спек")
            spec_role.name = "Спек"
            spec_role.members = [spec_online, mod_online]

            guild = MagicMock()
            role_map = {Config.MOD_ROLE_IDS[0]: mod_role}
            if len(Config.MOD_ROLE_IDS) > 1:
                role_map[Config.MOD_ROLE_IDS[1]] = smm_role
            guild.get_role.side_effect = lambda rid: role_map.get(rid)

            picked_mod, picked_spec = pick_random_staff_for_ticket(guild, spec_role, exclude_user_id=999)
            self.assertEqual(picked_mod, mod_online)
            self.assertEqual(picked_spec, spec_online)

        asyncio.run(_run())

    def test_security_fixes_db_backup_close_and_mc_punish(self):
        async def _run():
            import discord
            from unittest.mock import AsyncMock, MagicMock
            from cogs.bridge import BridgeCog
            from cogs.mc_punishments import PunishmentDispatch
            from cogs.tickets import TicketsCog

            # 1. db_backup_cmd rejects non-admin mod
            bridge = BridgeCog.__new__(BridgeCog)
            bridge.bot = MagicMock()
            bridge.db = MagicMock()
            ctx = MagicMock()
            ctx.author = MagicMock(spec=discord.Member)
            ctx.author.roles = []
            ctx.author.guild_permissions = MagicMock(administrator=False)
            ctx.author.id = 123
            ctx.guild = MagicMock(owner_id=999)
            ctx.send = AsyncMock()
            await bridge.db_backup_cmd.callback(bridge, ctx, "send", None)
            ctx.send.assert_called_once()
            self.assertIn("администраторам", ctx.send.call_args.args[0])

            # 2. _run_mc_punishment rejects leading '-' target
            ctx2 = MagicMock()
            ctx2.author = MagicMock(spec=discord.Member)
            ctx2.author.id = 1
            ctx2.author.roles = []
            ctx2.author.guild_permissions = MagicMock(administrator=True)
            ctx2.guild = MagicMock(owner_id=1)
            ctx2.interaction = None
            ctx2.send = AsyncMock()
            await bridge._run_mc_punishment(ctx2, "ban", "Ban", "-s", "test")
            ctx2.send.assert_called_once()
            self.assertIn("корректный", ctx2.send.call_args.args[0])

            # 2b. _run_mc_punishment builds embed cleanly when Pterodactyl succeeds
            ctx2_ok = MagicMock()
            ctx2_ok.author = ctx2.author
            ctx2_ok.guild = ctx2.guild
            ctx2_ok.interaction = None
            ctx2_ok.send = AsyncMock()
            bridge._send_pterodactyl_command = AsyncMock(return_value=(PunishmentDispatch.SENT, ""))
            bridge.db.get_linked_uuid = MagicMock(return_value=None)
            await bridge._run_mc_punishment(ctx2_ok, "ban", "Minecraft • Бан игрока", "Steve", "1d читы")
            bridge._send_pterodactyl_command.assert_awaited_once_with("tempban Steve 1d -- читы")
            ctx2_ok.send.assert_called_once()
            sent_emb = ctx2_ok.send.call_args.kwargs["embed"]
            self.assertEqual(sent_emb.title, "Minecraft • Бан игрока")
            self.assertGreaterEqual(len(sent_emb.fields), 2)

            # 3. close_cmd rejects third-party user in ticket
            t_cog = TicketsCog.__new__(TicketsCog)
            t_cog.bot = MagicMock()
            t_cog.db = MagicMock()
            t_cog.db.is_ticket_channel.return_value = True
            t_cog.db.get_ticket_user_id.return_value = 111
            ctx3 = MagicMock()
            ctx3.channel = MagicMock(id=555)
            ctx3.author = MagicMock(id=222, roles=[])
            ctx3.author.guild_permissions = MagicMock(administrator=False)
            ctx3.guild = MagicMock(owner_id=999)
            ctx3.send = AsyncMock()
            await t_cog.close_cmd.callback(t_cog, ctx3, reason="test")
            ctx3.send.assert_called_once()
            self.assertIn("создатель или персонал", ctx3.send.call_args.args[0])

        asyncio.run(_run())


class TicketRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_ticket_parent_gives_the_creator_role_private_thread_access(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        role = object()
        guild = SimpleNamespace(id=2, me=object(), default_role=object(), get_role=Mock(return_value=role))
        parent = Mock(spec=discord.TextChannel, id=5, set_permissions=AsyncMock())
        parent.permissions_for.return_value = discord.Permissions(manage_roles=True)
        parent.overwrites_for.side_effect = lambda _: discord.PermissionOverwrite()
        with (
            patch.object(tickets.Config, "PANEL_CHANNEL_ID", 5),
            patch.object(tickets.Config, "VERIFIED_ROLE_ID", 0),
            patch.object(tickets.Config, "TICKET_SUPERVISOR_ROLE_ID", 1472586015259496519),
        ):
            await tickets._ensure_parent_allows_thread_messages(parent, guild)
        guild.get_role.assert_called_once_with(1472586015259496519)
        applied = parent.set_permissions.await_args
        self.assertIs(applied.args[0], role)
        self.assertTrue(applied.kwargs["overwrite"].manage_threads)
        self.assertTrue(applied.kwargs["overwrite"].view_channel)
        self.assertTrue(applied.kwargs["overwrite"].read_message_history)

    async def test_custom_topics_keep_order_and_build_valid_form(self):
        import json
        from cogs import tickets

        raw = json.dumps({"order": ["store", "tech"], "topics": {
            "store": {"label": "Магазин", "desc": "Вопрос о магазине", "questions": ["Что случилось?"], "role_id": 50},
            "tech": {"label": "Техподдержка", "role_id": 51},
        }})
        topics = tickets._topic_menu(raw)
        self.assertEqual(list(topics)[:2], ["store", "tech"])
        self.assertIn("help", topics)
        self.assertEqual(topics["store"]["role_id"], 50)
        form = tickets.ConfiguredTicketModal(None, None, "store", topics["store"])
        self.assertEqual(len(form.to_components()), 2)
        editor = tickets.EditTicketTopicModal(None, "store", raw, topics)
        self.assertEqual(len(editor.to_components()), 4)

    async def test_builtin_topic_editor_shows_standard_questions_and_preserves_radio_options(self):
        import discord
        from unittest.mock import AsyncMock, patch
        from cogs import tickets

        topics = tickets._topic_menu(None)
        for key in tickets.TICKET_TOPICS:
            standard = [item.text for item in tickets.build_ticket_modal(key, None, None).children
                        if isinstance(item, discord.ui.Label)]
            editor = tickets.EditTicketTopicModal(None, key, None, topics)
            self.assertEqual(editor.questions.default.splitlines(), standard)
            self.assertLessEqual(len(standard), 5)

        editor = tickets.EditTicketTopicModal(None, "help", None, topics)
        editor.title_input._value = editor.title_input.default
        editor.position._value = editor.position.default
        editor.role._value = editor.role.default
        questions = editor.standard_questions[1:]
        editor.questions._value = "\n".join(questions)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=7), guild_id=7, user=SimpleNamespace(id=1),
                                      permissions=SimpleNamespace(administrator=True))
        with patch.object(tickets, "_safe_send_interaction", new_callable=AsyncMock) as send:
            await editor.on_submit(interaction)
        configured = tickets._topic_menu(send.await_args.kwargs["view"].saved)["help"]
        modal = tickets.ConfiguredTicketModal(None, None, "help", configured)
        self.assertEqual([question for question, _ in modal.fields], questions)
        self.assertIsInstance(modal.fields[0][1].component, discord.ui.RadioGroup)
        self.assertLessEqual(len(modal.to_components()), 5)

    async def test_opening_ping_uses_only_owner_and_configured_roles(self):
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        owner = SimpleNamespace(id=90, mention="<@&90>", is_default=lambda: False)
        topic = SimpleNamespace(id=91, mention="<@&91>", is_default=lambda: False)
        member = SimpleNamespace(id=20, mention="<@20>")
        guild = SimpleNamespace(get_role={90: owner, 91: topic}.get)
        thread = SimpleNamespace(send=AsyncMock())
        settings = {"ticket_ping_role_ids:help": "91,90,92", "ticket_topic:30": "help"}
        db = Mock(get_setting=Mock(side_effect=settings.get))
        with patch.object(tickets.Config, "TICKET_SUPERVISOR_ROLE_ID", 90):
            await tickets._send_ticket_ping(thread, guild, db, "help", [member], include_owner=True)
        args, kwargs = thread.send.await_args
        self.assertEqual(args[0], "<@20> <@&90> <@&91>")
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"users": [20], "roles": [90, 91], "parse": []})
        self.assertEqual(await tickets._ticket_topic_for_ping(db, 7, 30, "Переименованная тема"), "help")
        self.assertEqual(await tickets._ticket_topic_for_ping(db, 7, 31, "Помощь (Вопрос)"), "help")
        settings["ticket_ping_role_ids:help"] = "90"
        await tickets._send_ticket_ping(thread, guild, db, "help", [member], text="Напоминание")
        args, kwargs = thread.send.await_args
        self.assertEqual(args[0], "<@20> <@&90>\nНапоминание")
        self.assertEqual(kwargs["allowed_mentions"].to_dict()["roles"], [90])

    async def test_ping_menu_includes_custom_topics_at_discord_limit(self):
        import json
        from unittest.mock import Mock
        from cogs import tickets

        custom_topics = {f"custom_{index}": {"label": f"Тема {index}", "desc": "Описание"}
                         for index in range(25 - len(tickets.TICKET_TOPICS))}
        db = Mock(get_setting=Mock(side_effect={"ticket_topics:7": json.dumps({"topics": custom_topics})}.get))
        guild = SimpleNamespace(id=7, get_role=lambda role_id: None)
        view = tickets.TicketPingConfigView(db, guild, author_id=9)
        self.assertEqual(len(view.topic_select.options), 25)
        self.assertTrue(any(option.value == "custom_0" for option in view.topic_select.options))
        view.selected_topic = "custom_0"
        view.sync_options()
        self.assertIn("Выбрано: **Тема 0**", view.build_embed().description)

    async def test_alerts_are_deduplicated_in_the_configured_channel(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import ticket_diagnostics

        channel = Mock(spec=discord.TextChannel, send=AsyncMock())
        guild = Mock(id=7, get_channel=Mock(return_value=channel))
        db = Mock(get_setting=Mock(return_value="1550423651122155571"))
        with patch.dict(ticket_diagnostics._alert_until, clear=True):
            await ticket_diagnostics.alert_ticket_issue(guild, db, "thread-add", "нет прав")
            await ticket_diagnostics.alert_ticket_issue(guild, db, "thread-add", "нет прав")
            await ticket_diagnostics.alert_ticket_issue(guild, db, "role", "роль не найдена")
        guild.get_channel.assert_called_with(1550423651122155571)
        self.assertEqual(channel.send.await_count, 2)
        self.assertFalse(channel.send.call_args.kwargs["allowed_mentions"].everyone)

    async def test_bulk_confirmation_rejects_other_user(self):
        from unittest.mock import AsyncMock
        from cogs.action_confirmation import ActionConfirmation

        view = ActionConfirmation(99, lambda interaction: True)
        response = SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock())
        other = SimpleNamespace(user=SimpleNamespace(id=55), response=response)
        author = SimpleNamespace(user=SimpleNamespace(id=99), response=response)
        self.assertFalse(await view.interaction_check(other))
        response.send_message.assert_awaited_once()
        self.assertTrue(await view.interaction_check(author))
        await view.approve.callback(author)
        self.assertIs(view.decision, True)

    async def test_history_commands_keep_responses_private(self):
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        db = Mock()
        db.get_all_active_tickets.return_value = [(40, 20, "Игрок", "12:00", "11:00")]
        db.get_ticket_history.return_value = [{"ticket_num": 1}]
        db.get_user_tickets.return_value = [{"ticket_num": 1, "user_id": 20, "status": "closed"}]
        guild = Mock(get_member=Mock(return_value=SimpleNamespace(name="Игрок")))
        cog = SimpleNamespace(db=db, bot=SimpleNamespace(get_channel=lambda channel_id: None))
        cases = (
            (tickets.TicketsCog.history_cmd, {}),
            (tickets.TicketsCog.ticket_history_cmd, {}),
            (tickets.TicketsCog.user_tickets_cmd, {"user": "20"}),
        )
        for command, kwargs in cases:
            with self.subTest(command=command.name), patch.object(tickets, "is_mod_or_admin", return_value=True):
                ctx = SimpleNamespace(interaction=None, send=AsyncMock())
                await command.callback(cog, ctx, **kwargs)
                self.assertIn(f"/{command.name}", ctx.send.call_args.args[0])
                self.assertNotIn("embed", ctx.send.call_args.kwargs)

        db.get_ticket_history.assert_not_called()
        db.get_user_tickets.assert_not_called()
        db.get_all_active_tickets.assert_not_called()
        for command, kwargs in cases:
            with self.subTest(command=command.name), patch.object(tickets, "is_mod_or_admin", return_value=True):
                response = SimpleNamespace(is_done=Mock(side_effect=[False, True]), defer=AsyncMock())
                followup = SimpleNamespace(send=AsyncMock())
                interaction = SimpleNamespace(response=response, followup=followup)
                ctx = SimpleNamespace(guild=guild, interaction=interaction, send=AsyncMock())
                await command.callback(cog, ctx, **kwargs)
                response.defer.assert_awaited_once_with(ephemeral=True)
                self.assertIs(followup.send.call_args.kwargs["ephemeral"], True)
                self.assertIn("embed", followup.send.call_args.kwargs)
                ctx.send.assert_not_awaited()

    async def test_ticket_duty_updates_only_the_callers_state(self):
        import discord
        import json
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        saved = {"ticket_staff_rotation:5": json.dumps({"mod": {"7": 2}, "duty": {"8": "active"}})}
        db = Mock(get_setting=Mock(side_effect=saved.get), set_setting=Mock(side_effect=saved.__setitem__))
        cog = SimpleNamespace(db=db)
        context = SimpleNamespace(guild=SimpleNamespace(id=5), author=Mock(spec=discord.Member, id=7),
                                  interaction=None, send=AsyncMock())
        with patch.object(tickets, "is_mod_or_admin", return_value=True):
            await tickets.TicketsCog.ticket_duty_cmd.callback(cog, context, "pause")
            state = json.loads(saved["ticket_staff_rotation:5"])
            self.assertEqual(state, {"mod": {"7": 2}, "duty": {"7": "pause", "8": "active"}})
            await tickets.TicketsCog.ticket_duty_cmd.callback(cog, context, "auto")
            self.assertEqual(json.loads(saved["ticket_staff_rotation:5"])["duty"], {"8": "active"})

    async def test_close_failures_do_not_publish_success(self):
        import discord
        import sqlite3
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        for stage in ("file", "path", "discord", "commit"):
            with self.subTest(stage=stage):
                mode = "archive" if stage == "discord" else "delete"
                db = Mock(get_ticket_user_id=Mock(return_value=10), get_setting=Mock(return_value=mode))
                db.get_ticket_meta.return_value = None
                if stage == "path":
                    db.save_ticket_transcript.side_effect = sqlite3.OperationalError("disk I/O error")
                if stage == "commit":
                    db.close_ticket.side_effect = sqlite3.OperationalError("disk I/O error")
                bot = Mock()
                forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions")
                thread = Mock(spec=discord.Thread, id=11)
                discord_error = forbidden if stage == "discord" else None
                thread.edit = AsyncMock(side_effect=discord_error)
                thread.delete = AsyncMock(side_effect=discord_error)
                save_error = OSError("disk full") if stage == "file" else None
                with (
                    patch.object(tickets, "save_transcript_to_file", return_value="ticket-11.txt", side_effect=save_error),
                    patch.object(tickets, "send_ticket_log") as send_log,
                    self.assertLogs(tickets.logger, level="ERROR"),
                ):
                    error = await tickets.close_ticket_process(bot, db, thread, "staff")
                self.assertIsNotNone(error)
                bot.get_user.assert_not_called()
                send_log.assert_not_awaited()
                if stage != "commit":
                    db.close_ticket.assert_not_called()
                if stage in ("file", "path"):
                    thread.delete.assert_not_awaited()
                if stage in ("discord", "commit"):
                    db.save_ticket_transcript.assert_called_once_with(11, "ticket-11.txt")
                    thread.delete.assert_awaited_once()
                if stage == "discord":
                    thread.edit.assert_awaited_once()

    async def test_close_saves_before_deleting_and_notifies_after_commit(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        calls = Mock()
        db = Mock(get_ticket_user_id=Mock(return_value=10), get_setting=Mock(return_value="delete"))
        db.get_ticket_meta.return_value = None
        thread = Mock(spec=discord.Thread, id=11)
        thread.name = "тикет-011"
        thread.guild = Mock(icon=None, get_member=Mock(return_value=None))
        thread.delete = AsyncMock()
        user = SimpleNamespace(send=AsyncMock())
        bot = Mock(get_user=Mock(return_value=user))
        calls.attach_mock(db.save_ticket_transcript, "save_path")
        calls.attach_mock(thread.delete, "discord_delete")
        calls.attach_mock(db.close_ticket, "commit_close")
        calls.attach_mock(user.send, "dm_author")
        with (
            patch.object(tickets, "save_transcript_to_file", return_value="ticket-11.txt"),
            patch.object(tickets, "get_ticket_log_channel", return_value=None),
            patch.object(tickets, "send_ticket_log") as send_log,
        ):
            calls.attach_mock(send_log, "log_close")
            self.assertIsNone(await tickets.close_ticket_process(bot, db, thread, "staff"))
        self.assertEqual(
            [call[0] for call in calls.mock_calls],
            ["save_path", "discord_delete", "commit_close", "dm_author", "log_close"],
        )

    async def test_ticket_lookup_distinguishes_cache_miss_from_deleted_channel(self):
        import discord
        from unittest.mock import AsyncMock, Mock
        from cogs import tickets

        user = SimpleNamespace(id=20)
        guild = Mock(id=2, get_channel_or_thread=Mock(return_value=None))
        thread = Mock(spec=discord.Thread, guild=guild, archived=True, locked=False, mention="<#30>")
        unavailable = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "")
        deleted = discord.NotFound(SimpleNamespace(status=404, reason="Not found"), "")
        for error in (None, unavailable, deleted):
            with self.subTest(error=error):
                db = Mock(
                    is_ticket_blacklisted=Mock(return_value=None),
                    user_has_open_ticket=Mock(return_value=True),
                    get_all_active_tickets=Mock(return_value=[(30, user.id)]),
                )
                bot = Mock(get_channel=Mock(return_value=None))
                bot.fetch_channel = AsyncMock(return_value=thread, side_effect=error)
                if error is unavailable:
                    with self.assertLogs(tickets.logger, level="WARNING"):
                        result = await tickets._check_user_can_create_ticket(guild, user, db, bot)
                else:
                    result = await tickets._check_user_can_create_ticket(guild, user, db, bot)
                bot.fetch_channel.assert_awaited_once_with(30)
                if error is deleted:
                    self.assertIsNone(result)
                    db.delete_ticket.assert_called_once_with(30)
                else:
                    self.assertIsNotNone(result)
                    db.delete_ticket.assert_not_called()
                if error is None:
                    self.assertIn("<#30>", result)

    async def test_ticket_creation_compensates_db_or_author_membership_failure(self):
        import json
        import discord
        import sqlite3
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import tickets

        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions")
        guild = SimpleNamespace(id=2, icon=None, me=None, get_role=lambda role_id: None)
        user = SimpleNamespace(id=20, name="Player", display_name="Player", mention="<@20>", display_avatar=SimpleNamespace(url="https://example.com/avatar"))
        moderator = SimpleNamespace(id=21, mention="<@21>")
        for stage in ("db", "starter", "join", "success"):
            with self.subTest(stage=stage):
                thread = Mock(id=30, mention="<#30>")
                async def add_user(member):
                    if stage == "join" and member is user:
                        raise forbidden

                thread.add_user = AsyncMock(side_effect=add_user)
                thread.send = AsyncMock(return_value=SimpleNamespace(pin=AsyncMock()), side_effect=forbidden if stage == "starter" else None)
                thread.delete = AsyncMock()
                parent = Mock(spec=discord.TextChannel, create_thread=AsyncMock(return_value=thread))
                parent.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages_in_threads=True)
                parent.id = 5
                db = Mock(get_next_ticket_number=Mock(return_value=1), get_setting=Mock(return_value=None),
                          get_staff_open_ticket_counts=Mock(return_value={}))
                if stage == "db":
                    db.save_ticket.side_effect = sqlite3.OperationalError("disk I/O error")
                with (
                    patch.object(tickets, "_check_user_can_create_ticket", return_value=None),
                    patch.object(tickets, "get_or_create_spec_role", return_value=None),
                    patch.object(tickets, "_staff_pools", return_value=([moderator], [])),
                    patch.object(tickets, "alert_ticket_issue") as alert_issue,
                ):
                    if stage == "success":
                        created, _ = await tickets.create_ticket_channel(guild, user, db, parent)
                    else:
                        with self.assertLogs(tickets.logger, level="WARNING"):
                            created, _ = await tickets.create_ticket_channel(guild, user, db, parent)
                if stage == "success":
                    self.assertIs(created, thread)
                    self.assertEqual([call.args[0] for call in thread.add_user.await_args_list], [moderator, user])
                    self.assertEqual(json.loads(db.set_setting.call_args.args[1])["mod"], {"21": 1})
                    thread.delete.assert_not_awaited()
                    db.delete_ticket.assert_not_called()
                else:
                    self.assertIsNone(created)
                    thread.delete.assert_awaited_once()
                    db.delete_ticket.assert_called_once_with(30)
                    db.set_setting.assert_not_called()
                    if stage == "join":
                        alert_issue.assert_awaited_once()

    async def test_live_preview_reads_private_thread_and_legacy_text_channel(self):
        import discord
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock, Mock
        from cogs import tickets

        async def history(**kwargs):
            self.assertEqual(kwargs, {"limit": 30, "oldest_first": False})
            yield SimpleNamespace(
                created_at=datetime.now(timezone.utc), author=SimpleNamespace(bot=False, name="Игрок"),
                clean_content="Живая переписка", attachments=[],
            )

        for channel_type in (discord.Thread, discord.TextChannel):
            with self.subTest(channel_type=channel_type):
                channel = Mock(spec=channel_type, history=history)
                guild = Mock(get_channel_or_thread=Mock(return_value=None), fetch_channel=AsyncMock(return_value=channel))
                pages, path = await tickets._load_ticket_transcript_pages(guild, {"dc_channel_id": 30, "status": "open"})
                self.assertIn("Живая переписка", pages[0])
                self.assertIsNone(path)
                guild.fetch_channel.assert_awaited_once_with(30)

    async def test_streamed_transcript_preserves_complete_file_on_retry_failure(self):
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        from unittest.mock import patch
        from cogs import tickets

        now = datetime.now(timezone.utc)
        author = SimpleNamespace(bot=False, name="Игрок", id=123456789012345678)

        async def history(**kwargs):
            self.assertEqual(kwargs, {"limit": None, "oldest_first": True})
            for idx in range(130):
                yield SimpleNamespace(created_at=now, author=author, clean_content=f"Сообщение {idx}", attachments=[])

        async def interrupted_history(**kwargs):
            async for message in history(**kwargs):
                yield message
            raise OSError("history interrupted")

        channel = SimpleNamespace(id=30, name="тикет-030", guild=SimpleNamespace(name="Vanilla Land"), history=history)
        with tempfile.TemporaryDirectory() as tmp, patch.object(tickets.Config, "TRANSCRIPTS_DIR", tmp):
            path = Path(await tickets.save_transcript_to_file(channel))
            full_text = path.read_text(encoding="utf-8")
            self.assertEqual(full_text.count("Сообщение "), 130)
            self.assertIn("Сообщение 129", full_text)
            preview, truncated = tickets.format_transcript_inline(str(path), max_chars=100)
            self.assertTrue(truncated)
            self.assertNotIn("123456789012345678", preview)
            self.assertLessEqual(len(preview), 100)

            channel.history = interrupted_history
            with self.assertRaises(OSError):
                await tickets.save_transcript_to_file(channel)
            self.assertEqual(path.read_text(encoding="utf-8"), full_text)
            self.assertEqual(list(Path(tmp).iterdir()), [path])


class AuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_mc_punishment_commands_pass_the_duration_separately(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import bridge
        from cogs.mc_punishments import PunishmentDispatch

        cog = bridge.BridgeCog.__new__(bridge.BridgeCog)
        cog.bot = Mock()
        cog.db = Mock()
        cog._send_pterodactyl_command = AsyncMock(return_value=(PunishmentDispatch.SENT, ''))
        member = Mock(spec=discord.Member, id=12, mention='<@12>')
        member.guild_permissions.administrator = True
        ctx = SimpleNamespace(author=member, guild=None, interaction=None, send=AsyncMock())
        with patch('design.send_punishment_log', new_callable=AsyncMock):
            for command, expected in (
                (bridge.BridgeCog.mban_cmd, 'tempban'), (bridge.BridgeCog.mbanip_cmd, 'tempipban'),
                (bridge.BridgeCog.mmute_cmd, 'tempmute'), (bridge.BridgeCog.mmuteip_cmd, 'tempipmute'),
            ):
                await command.callback(cog, ctx, 'Steve', reason='7d п. 3.4')
                self.assertEqual(cog._send_pterodactyl_command.await_args.args, (f'{expected} Steve 7d -- п. 3.4',))
                fields = {field.name: field.value for field in ctx.send.await_args.kwargs['embed'].fields}
                self.assertEqual((fields['Срок'], fields['Причина']), ('7d', 'п. 3.4'))
                self.assertIn('выполнение в Minecraft не подтверждено', ctx.send.await_args.kwargs['embed'].description)
            count = cog._send_pterodactyl_command.await_count
            await bridge.BridgeCog.mbanip_cmd.callback(cog, ctx, 'Steve', reason='0d причина')
            self.assertEqual(cog._send_pterodactyl_command.await_count, count)
            self.assertIn('Некорректный срок', ctx.send.await_args.args[0])

            interaction = SimpleNamespace(user=member, guild=None, followup=SimpleNamespace(send=AsyncMock()))
            await cog._execute_mc_punishment_from_modal(interaction, 'muteip', 'Мут', 'Steve', '1,5ч', 'флуд')
            self.assertEqual(cog._send_pterodactyl_command.await_args.args, ('tempipmute Steve 1.5h -- флуд',))
            await bridge.BridgeCog.mbanip_cmd.callback(cog, ctx, 'Steve', reason='навсегда п. 3.4')
            self.assertEqual(cog._send_pterodactyl_command.await_args.args, ('ipban Steve duration:permanent -- п. 3.4',))
            await bridge.BridgeCog.munban_cmd.callback(cog, ctx, 'Steve', reason='7d прошло')
            self.assertEqual(cog._send_pterodactyl_command.await_args.args, ('unban Steve -- 7d прошло',))
            for status in (PunishmentDispatch.REJECTED, PunishmentDispatch.UNKNOWN):
                cog._send_pterodactyl_command.return_value = (status, 'Пример ответа')
                await bridge.BridgeCog.mbanip_cmd.callback(cog, ctx, 'Steve', reason='7d п. 3.4')
                self.assertIn(status.value, ctx.send.await_args.args[0])
                self.assertTrue(ctx.send.await_args.kwargs['ephemeral'])

    async def test_rule_search_uses_current_numbering_and_shared_penalties(self):
        from cogs.server_rules import SERVER_RULES, RulesSearchView, find_rules

        self.assertEqual(len({r['id'] for r in SERVER_RULES if r['id']}), sum(bool(r['id']) for r in SERVER_RULES))
        found = find_rules('п. 2.5.1.', SERVER_RULES)
        self.assertEqual([entry['id'] for entry in found], ['2.5.1'])
        embed = RulesSearchView(10, found).build_embed()
        self.assertIn('мут от 1 до 24 часов', embed.description)
        self.assertIn('дюпа TNT', find_rules('3.4', SERVER_RULES)[0]['text'])
        self.assertIn('Основателями', find_rules('7.6', SERVER_RULES)[0]['text'])
        self.assertEqual([r['id'] for r in find_rules('2.6', SERVER_RULES)], ['2.6', '2.6.1', '2.6.2', '2.6.3'])
        self.assertTrue(find_rules('апелляция', SERVER_RULES))

    async def test_initial_staff_rotation_is_balanced_and_respects_duty(self):
        from cogs.ticket_lifecycle import choose_staff_rotation, record_staff_rotation

        def staff(*ids):
            return [SimpleNamespace(id=member_id) for member_id in ids]

        mods, helpers = staff(11, 12, 13), staff(21, 22, 23)
        state = {}
        actual = []
        for _ in range(9):
            mod, helper = choose_staff_rotation(mods, helpers, {}, state)
            actual.append((mod.id, helper.id))
            record_staff_rotation(state, mod, helper)
        self.assertTrue(all(left != right for left, right in zip(actual, actual[1:])))
        self.assertGreaterEqual(len(set(actual)), 6)
        self.assertEqual(list(state['mod'].values()), [3, 3, 3])
        self.assertEqual(list(state['helper'].values()), [3, 3, 3])
        state['duty'] = {'12': 'active', '23': 'pause'}
        mod, helper = choose_staff_rotation(mods, helpers, {}, state)
        self.assertEqual(mod.id, 12)
        self.assertNotEqual(helper.id, 23)

    async def test_welcome_is_a_text_embed_after_screening_and_can_be_disabled(self):
        import discord
        from unittest.mock import AsyncMock, Mock
        from cogs.logs import LogsCog
        from design import Colors

        cog = LogsCog.__new__(LogsCog)
        cog.db = Mock(get_setting=Mock(return_value=None), claim_member_event=Mock(side_effect=[True, False]))
        channel = Mock(spec=discord.TextChannel, send=AsyncMock())
        guild = SimpleNamespace(id=7, get_channel=Mock(return_value=channel))
        member = SimpleNamespace(guild=guild, id=8, display_name="Новый игрок", mention="<@8>", bot=False, pending=True)
        await cog._send_welcome(member)
        channel.send.assert_not_awaited()
        verified = SimpleNamespace(**{**vars(member), "pending": False})
        await cog.on_member_update(member, verified)
        await cog._send_welcome(verified)
        channel.send.assert_awaited_once()
        embed = channel.send.call_args.kwargs["embed"]
        self.assertEqual(embed.colour.value, Colors.DARK)
        self.assertIn("Новый игрок", embed.description)
        self.assertNotIn("<@8>", embed.description)
        self.assertIsNone(embed.image.url)
        self.assertNotIn("view", channel.send.call_args.kwargs)
        cog.db.get_setting.return_value = "0"
        await cog._send_welcome(verified)
        self.assertEqual(cog.db.claim_member_event.call_count, 2)

    async def test_command_audit_routes_and_colors_categories_independently(self):
        import discord
        from unittest.mock import AsyncMock, Mock
        from cogs.security import SecurityCog
        from config import Config
        from design import Colors

        cog = SecurityCog.__new__(SecurityCog)
        state = {}
        cog.db = Mock(get_setting=Mock(side_effect=state.get))
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=7), send=AsyncMock())
        cog._resolve_channel = AsyncMock(return_value=channel)
        dangerous = {"operator": "Moderator", "command": "/irp restore", "category": "dangerous",
                     "position": {"world": "world_nether", "x": -15, "y": 64, "z": 123}}
        await cog.handle_admin_perm_alert(dangerous)
        cog._resolve_channel.assert_awaited_once_with(Config.MC_DANGEROUS_LOG_CHANNEL_ID)
        self.assertEqual(channel.send.call_args.kwargs["embed"].colour.value, Colors.GREEN)
        position = channel.send.call_args.kwargs["embed"].fields[0]
        self.assertEqual(position.name, "Позиция исполнителя")
        self.assertIn("world_nether", position.value)
        self.assertIn("X: `-15`", position.value)

        state["log_enabled:7:dangerous"] = "0"
        await cog.handle_admin_perm_alert(dangerous)
        channel.send.assert_awaited_once()
        await cog.handle_admin_perm_alert({"operator": "CONSOLE", "command": "/luckperms:lp info"})
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(channel.send.call_args.kwargs["embed"].colour.value, Colors.DARK)

    async def test_profile_command_ignores_spaces_and_case_after_prefix(self):
        from unittest.mock import Mock, patch
        with patch("logging.basicConfig"):
            import main

        with patch.object(main, "DatabaseManager", return_value=Mock()):
            bot = main.VanillaSupportBot()
        bot._connection.user = SimpleNamespace(id=10)
        bot.add_command(BridgeCog.profile_cmd.copy())
        try:
            for content in ("! Профиль Steve", "!профиль Steve", "!  ПРОФИЛЬ Steve"):
                with self.subTest(content=content):
                    message = SimpleNamespace(content=content, author=SimpleNamespace(id=11), _state=bot._connection)
                    ctx = await bot.get_context(message)
                    self.assertEqual(ctx.command.name, "profile")
                    self.assertEqual(ctx.view.read_rest().strip(), "Steve")
        finally:
            await bot.close()

    async def test_top_hides_nickname_in_summary_and_categories_without_changing_data(self):
        import tempfile
        from pathlib import Path
        from cogs.bridge import TopLeaderboardView
        from database import DatabaseManager

        ranks = [{"player": "StEvE", "value": 80}, {"player": "Alex", "value": 30}]
        data = {key: ranks for key in ("playtime", "diamonds", "debris", "kills", "deaths")}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = DatabaseManager(str(root / "top.db"), str(root / "transcripts"))
            try:
                view = TopLeaderboardView(data, season=4, db=db)
                self.assertTrue(db.set_top_player_hidden(4, "Steve", True))
                self.assertFalse(db.set_top_player_hidden(4, "steve", True))
                for category in ("all", *data):
                    view.current_cat = category
                    embed = view.build_embed()
                    self.assertNotIn("StEvE", str(embed.to_dict()))
                    self.assertIn("`#1` **Alex**", str(embed.to_dict()))
                self.assertEqual(ranks[0]["player"], "StEvE")
                self.assertFalse(db.get_top_hidden_players(3))
                self.assertTrue(db.set_top_player_hidden(4, "STEVE", False))
                self.assertIn("StEvE", view.build_embed().description)
                view.stop()
            finally:
                db.close()

    async def test_general_logs_exclude_ticket_messages(self):
        import discord
        from unittest.mock import AsyncMock, Mock
        from cogs.logs import LogsCog

        cog = LogsCog.__new__(LogsCog)
        cog.db = Mock(is_ticket_channel=Mock(side_effect=lambda channel_id: channel_id == 31))
        cog.db.is_automod_enabled.return_value = False
        cog._cache_message = AsyncMock()
        log_channel = SimpleNamespace(id=90, send=AsyncMock())
        cog.get_log_channel = Mock(return_value=log_channel)
        guild = Mock(owner_id=10, get_channel_or_thread=Mock(return_value=None))
        author = Mock(spec=discord.Member, id=20, bot=False, mention="<@20>", guild=guild, roles=[])
        author.guild_permissions = SimpleNamespace(administrator=False)
        private = Mock(spec=discord.Thread, id=30, is_private=Mock(return_value=True))
        legacy = Mock(spec=discord.TextChannel, id=31)
        legacy.name = "переименованный-тикет"
        unknown = Mock(spec=discord.PartialMessageable, id=33)
        for channel in (private, legacy, unknown):
            with self.subTest(channel_id=channel.id):
                before = SimpleNamespace(author=author, guild=guild, channel=channel, clean_content="Переписка")
                after = SimpleNamespace(clean_content="Новое сообщение")
                guild.get_channel_or_thread.return_value = channel
                await cog.on_message(before)
                await cog.on_message_delete(before)
                await cog.on_message_edit(before, after)
                await cog._send_cached_delete_log(guild, channel.id, 100, {"content": before.clean_content})
        cog._cache_message.assert_not_awaited()
        log_channel.send.assert_not_awaited()

        channel = SimpleNamespace(id=32, name="общий", mention="<#32>")
        before = SimpleNamespace(author=author, guild=guild, channel=channel, clean_content="Первый вариант")
        after = SimpleNamespace(clean_content="Второй вариант", jump_url="https://discord.com", id=101)
        await cog.on_message(before)
        await cog.on_message_edit(before, after)
        cog._cache_message.assert_awaited_once_with(before)
        log_channel.send.assert_awaited_once()
        self.assertIn(after.clean_content, log_channel.send.call_args.kwargs["embed"].description)

    async def test_auto_unmute_keeps_record_until_role_is_removed(self):
        import discord
        from unittest.mock import AsyncMock, Mock, patch
        from cogs import moderation

        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions")
        role = Mock()
        member = Mock(roles=[role], is_timed_out=Mock(return_value=False))
        member.remove_roles = AsyncMock(side_effect=[forbidden, None])
        guild = Mock(get_member=Mock(return_value=member))
        bot = Mock(get_guild=Mock(return_value=guild))
        db = Mock(get_expired_mutes=Mock(return_value=[(20, 30, "reason")]), get_expired_vc_bans=Mock(return_value=[]))
        cog = moderation.ModerationCog.__new__(moderation.ModerationCog)
        cog.bot = bot
        cog.db = db
        cog._mute_retry_after = {}
        tick = moderation.ModerationCog.auto_unpunish_loop.coro
        with patch.object(moderation, "get_all_mute_roles", return_value=[role]):
            with patch.object(moderation.time, "time", return_value=1000), self.assertLogs(moderation.logger, level="ERROR"):
                await tick(cog)
            db.delete_mute.assert_not_called()
            with patch.object(moderation.time, "time", return_value=1001):
                await tick(cog)
            member.remove_roles.assert_awaited_once()
            with patch.object(moderation.time, "time", return_value=1301):
                await tick(cog)
        self.assertEqual(member.remove_roles.await_count, 2)
        db.delete_mute.assert_called_once_with(20, 30)

    async def test_startup_salvages_before_archiving_and_does_not_log_proxy_url(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, MagicMock, Mock, patch

        with patch("logging.basicConfig"):
            import main

        bot = MagicMock()
        bot.start = AsyncMock()
        proxy_url = "http://sample:test-password@example.invalid:8080"
        config = SimpleNamespace(DISCORD_TOKEN="test-token", DISCORD_PROXY=proxy_url)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_db = root / "tickets.db.corrupted_test"
            old_db.touch()

            def salvage(filename):
                self.assertTrue(Path(filename).is_file())
                return 1

            bot.db.salvage_corrupted_file = Mock(side_effect=salvage)
            with (
                patch.object(main, "Config", config),
                patch.object(main, "__file__", str(root / "main.py")),
                patch.object(main, "install_dns_fallback"),
                patch.object(main, "acquire_process_lock", return_value=True),
                patch.object(main, "VanillaSupportBot", return_value=bot),
                self.assertLogs(main.logger, level="INFO") as log,
            ):
                await main.main()

            bot.db.salvage_corrupted_file.assert_called_once_with(str(old_db))
            self.assertFalse(old_db.exists())
            self.assertTrue((root / "backups" / "archive_corrupted" / old_db.name).is_file())
        bot.start.assert_awaited_once_with(config.DISCORD_TOKEN)
        self.assertNotIn("test-password", "\n".join(log.output))
        self.assertIn("прокси", "\n".join(log.output))


if __name__ == "__main__":
    unittest.main()
