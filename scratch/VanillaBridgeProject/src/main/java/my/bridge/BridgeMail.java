package my.bridge;

import java.util.ArrayList;
import net.kyori.adventure.text.Component;
import org.bukkit.Bukkit;
import org.bukkit.entity.Player;

final class BridgeMail {
    private BridgeMail() {}

    static void deliverInbox(VanillaBridge plugin, BridgePackets.Inbox inbox) {
        Player player = Bukkit.getPlayerExact(inbox.player());
        if (player == null) return;
        UniversalScheduler.runEntity(plugin, player, () -> {
            if (!player.isOnline()) return;
            if (inbox.mails() == null || inbox.mails().isEmpty()) {
                player.sendMessage("§7Новых писем нет.");
                return;
            }
            player.sendMessage("§6Новые письма:");
            var ids = new ArrayList<Long>();
            for (var letter : inbox.mails().stream().limit(20).toList()) {
                if (letter.id() > 0 && letter.sender() != null && letter.message() != null) {
                    player.sendMessage(Component.text(letter.sender() + ": " + letter.message()));
                    ids.add(letter.id());
                }
            }
            var client = plugin.getBridgeClient();
            if (client != null && !ids.isEmpty()) {
                client.send(BridgePackets.encode(new BridgePackets.ReadReceipt(inbox.player(), ids)));
            }
        });
    }

    static void notifyResult(VanillaBridge plugin, BridgePackets.MailResult result) {
        Player sender = Bukkit.getPlayerExact(result.sender());
        if (sender != null) {
            UniversalScheduler.runEntity(plugin, sender, () -> sender.sendMessage(result.success()
                    ? Component.text("Письмо игроку " + result.recipient() + " сохранено почтой.")
                    : Component.text("Бот отклонил письмо.")));
        }
    }
}
