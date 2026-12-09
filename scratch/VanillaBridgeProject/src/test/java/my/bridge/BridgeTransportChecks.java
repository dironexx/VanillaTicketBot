package my.bridge;

import java.util.List;

public final class BridgeTransportChecks {
    public static void main(String[] args) {
        long now = 1_000L;
        var mail = new BridgePackets.OutgoingMail("Игрок", "Alex", "Привет 🌿\n\"кавычки\"");
        var decoded = BridgePackets.object(BridgePackets.encode(mail));
        require(decoded.get("text").getAsString().equals(mail.text()), "Unicode and quoting");
        require(decoded.get("delivery_id").getAsString().equals(mail.delivery_id()), "mail ID");
        var inbox = BridgePackets.Inbox.parse("{\"player\":\"Alex\",\"mails\":[{\"id\":42,\"sender\":\"Игрок\",\"message\":\"Привет 🌿\"}]}");
        require(inbox.mails().getFirst().message().equals("Привет 🌿"), "inbox text");
        var receipt = BridgePackets.object(BridgePackets.encode(new BridgePackets.ReadReceipt(inbox.player(), List.of(42L))));
        require(receipt.getAsJsonArray("mail_ids").get(0).getAsLong() == 42L, "read receipt");
        try {
            new BridgePackets.OutgoingMail("Игрок", "", "Письмо");
            throw new AssertionError("empty recipient was accepted");
        } catch (IllegalArgumentException expected) {}

        var queue = new BridgeOutbox();
        require(queue.addMail(mail, now), "queue accepts offline mail");
        require(queue.take(false, now) == null, "wait for protocol support");
        var packet = queue.take(true, now);
        require(packet != null && packet.mail(), "mail released after negotiation");
        require(queue.take(true, now) == null, "no immediate retry");
        queue.disconnect();
        require(queue.take(true, now).equals(packet), "mail is retried on reconnect");
        require(queue.acknowledge(mail.delivery_id()), "mail receipt acknowledged");
        require(queue.take(true, now) == null, "ack stops retries");

        var stale = new BridgePackets.Stats(1, 10, 20, 15, 100, 500, List.of("Alex"), 0);
        var fresh = new BridgePackets.Stats(2, 10, 20, 15, 100, 500, List.of("Alex", "Steve"), 0);
        queue.add(BridgePackets.encode(stale), "stats", false, now);
        queue.add(BridgePackets.encode(fresh), "stats", false, now);
        require(queue.size(now) == 1, "single stats snapshot");
        require(BridgePackets.object(queue.take(false, now).payload()).get("online").getAsInt() == 2, "fresh stats");

        require(queue.add("{}", "death", false, now), "retain important event offline");
        require(!queue.add("{}", "dm", false, now), "no stale live events queued offline");
        require(queue.take(false, now + 300_001L) == null, "important events expire");
        for (int count = 0; count < 128; count++) {
            require(queue.add("{}", "dm", true, now), "live queue capacity");
        }
        require(!queue.add("{}", "dm", true, now), "live queue bound");
        require(queue.size(now + 30_000L) == 0, "live queue expiry");
        var watched = List.of("irp restore", "co rollback");
        require("dangerous".equals(CommandAudit.category("/IRP   restore", watched)), "inventory audit pattern");
        require("dangerous".equals(CommandAudit.category("COREPROTECT:co\trollback", watched)), "namespaced audit pattern");
        require(CommandAudit.category("/co rollbackpreview", watched) == null, "only whole words match");
        require(CommandAudit.category("/co lookup", watched) == null, "ordinary command omitted");
        require("luckperms".equals(CommandAudit.category("/luckperms:lp info", watched)), "LuckPerms category");
        require("permissions".equals(CommandAudit.category("minecraft:op", watched)), "OP category");
        var position = new BridgePackets.CommandPosition("world_nether", -15, 64, 123);
        var audit = BridgePackets.object(BridgePackets.encode(new BridgePackets.AdminCommand("Moderator", "/co rollback", "dangerous", position)));
        var coordinates = audit.getAsJsonObject("position");
        require(coordinates.get("world").getAsString().equals("world_nether"), "audit world");
        require(coordinates.get("x").getAsInt() == -15 && coordinates.get("y").getAsInt() == 64 && coordinates.get("z").getAsInt() == 123, "audit coordinates");
        var console = BridgePackets.object(BridgePackets.encode(new BridgePackets.AdminCommand("CONSOLE", "/co rollback", "dangerous", null)));
        require(!console.has("position"), "console has no position");
        System.out.println("Bridge packet and queue checks passed");
    }

    private static void require(boolean condition, String scenario) {
        if (!condition) throw new AssertionError(scenario);
    }
}
