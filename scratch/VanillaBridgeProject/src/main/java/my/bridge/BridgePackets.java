package my.bridge;

import com.google.gson.Gson;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.util.List;
import java.util.UUID;

final class BridgePackets {
    private static final Gson JSON = new Gson();
    static final int VERSION = 1;

    private BridgePackets() {}

    static String encode(Handshake packet) { return JSON.toJson(packet); }
    static String encode(Stats packet) { return JSON.toJson(packet); }
    static String encode(OutgoingMail packet) { return JSON.toJson(packet); }
    static String encode(ReadReceipt packet) { return JSON.toJson(packet); }
    static String encode(AdminCommand packet) { return JSON.toJson(packet); }

    static JsonObject object(String payload) {
        return JsonParser.parseString(payload).getAsJsonObject();
    }

    record Handshake(String server_id, String ws_url, String last_disconnect_reason, int protocol_version, String type) {
        Handshake(String serverId, String route, String reason) {
            this(serverId, route, reason, VERSION, "handshake");
        }
    }

    record Stats(int online, int max, double tps, double mspt, long mem_used, long mem_max,
                 List<String> players, int queued_packets, String type) {
        Stats(int online, int max, double tps, double mspt, long used, long total, List<String> players, int queued) {
            this(online, max, tps, mspt, used, total, List.copyOf(players), queued, "stats");
        }
    }

    record OutgoingMail(String sender, String recipient, String text, String delivery_id, String type) {
        OutgoingMail(String sender, String recipient, String text) {
            this(requireText(sender), requireText(recipient), requireText(text), UUID.randomUUID().toString(), "send_mail");
        }
    }

    record MailResult(String sender, String recipient, String delivery_id, boolean success) {
        static MailResult parse(String payload) {
            MailResult response = JSON.fromJson(payload, MailResult.class);
            requireText(response.sender);
            requireText(response.recipient);
            if (response.delivery_id != null) {
                UUID.fromString(response.delivery_id);
            }
            return response;
        }
    }

    record Letter(long id, String sender, String message) {}

    record Inbox(String player, List<Letter> mails) {
        static Inbox parse(String payload) {
            Inbox response = JSON.fromJson(payload, Inbox.class);
            requireText(response.player);
            return response;
        }
    }

    record ReadReceipt(String player, List<Long> mail_ids, String type) {
        ReadReceipt(String player, List<Long> ids) {
            this(player, List.copyOf(ids), "mail_read_ack");
        }
    }

    private static String requireText(String value) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException("Обязательное поле пакета пусто");
        }
        return value;
    }

    record CommandPosition(String world, int x, int y, int z) {}

    record AdminCommand(String operator, String command, String category, CommandPosition position, String type) {
        AdminCommand(String operator, String command, String category, CommandPosition position) {
            this(operator, command, category, position, "admin_perm_alert");
        }
    }
}
