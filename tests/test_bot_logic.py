import os

os.environ.setdefault("VANILLA_ENV_SYNC", "0")

import asyncio
import unittest
from types import SimpleNamespace

from cogs.bridge import BridgeCog
from cogs.security import AltActionView, check_ip_intel


class BridgeLogicTests(unittest.TestCase):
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
        ch_emb = BridgeCog._build_setup_channels_embed(fake, SimpleNamespace(icon=None))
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
        import os
        import re
        count = 0
        pat = re.compile(r"@(?:commands\.hybrid_command|app_commands\.command)\b")
        cogs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cogs")
        for fn in os.listdir(cogs_dir):
            if fn.endswith(".py"):
                with open(os.path.join(cogs_dir, fn), "r", encoding="utf-8") as f:
                    count += len(pat.findall(f.read()))
        self.assertLessEqual(count, 98, f"Too many global slash commands ({count} > 98)")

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
            bridge._send_pterodactyl_command = AsyncMock(return_value=(True, ""))
            bridge.db.get_linked_uuid = MagicMock(return_value=None)
            await bridge._run_mc_punishment(ctx2_ok, "ban", "Minecraft • Бан игрока", "Steve", "1d читы")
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


if __name__ == "__main__":
    unittest.main()
