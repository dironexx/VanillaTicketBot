package my.bridge;

import java.util.ArrayDeque;
import java.util.Deque;
import java.util.LinkedHashMap;
import java.util.Map;

final class BridgeOutbox {
    private static final int LIMIT = 128;
    private static final long MAIL_TTL = 30 * 60_000L;
    private static final long CRITICAL_TTL = 5 * 60_000L;
    private static final long LIVE_TTL = 30_000L;
    private static final long ACK_RETRY = 15_000L;
    private final Deque<Frame> normal = new ArrayDeque<>();
    private final Deque<Frame> critical = new ArrayDeque<>();
    private final Map<String, Frame> mail = new LinkedHashMap<>();
    private Frame stats;

    record Frame(String payload, long expires, boolean important, boolean mail) {}

    synchronized boolean addMail(BridgePackets.OutgoingMail packet, long now) {
        expire(now);
        if (mail.size() >= LIMIT) return false;
        mail.put(packet.delivery_id(), new Frame(BridgePackets.encode(packet), now + MAIL_TTL, true, true));
        return true;
    }

    synchronized boolean add(String payload, String type, boolean connected, long now) {
        expire(now);
        if (type.equals("stats")) {
            stats = new Frame(payload, now + LIVE_TTL, false, false);
            return true;
        }
        boolean important = type.equals("death") || type.equals("admin_perm_alert") || type.equals("mail_read_ack");
        if (!important && !connected) return false;
        Deque<Frame> queue = important ? critical : normal;
        if (queue.size() >= LIMIT) return false;
        queue.addLast(new Frame(payload, now + (important ? CRITICAL_TTL : LIVE_TTL), important, false));
        return true;
    }

    private final Map<String, Long> sentMail = new LinkedHashMap<>();

    synchronized Frame take(boolean mailAckSupported, long now) {
        expire(now);
        if (!normal.isEmpty()) return normal.removeFirst();
        if (!critical.isEmpty()) return critical.removeFirst();
        if (mailAckSupported) {
            for (var item : mail.entrySet()) {
                if (now - sentMail.getOrDefault(item.getKey(), -ACK_RETRY) >= ACK_RETRY) {
                    sentMail.put(item.getKey(), now);
                    return item.getValue();
                }
            }
        }
        Frame snapshot = stats;
        stats = null;
        return snapshot;
    }

    synchronized boolean acknowledge(String id) {
        sentMail.remove(id);
        return mail.remove(id) != null;
    }

    synchronized void requeue(Frame frame, long now) {
        if (frame.important() && !frame.mail() && frame.expires() > now && critical.size() < LIMIT) {
            critical.addFirst(frame);
        }
    }

    synchronized void disconnect() {
        normal.clear();
        sentMail.clear();
    }

    synchronized int size(long now) {
        expire(now);
        return normal.size() + critical.size() + mail.size() + (stats == null ? 0 : 1);
    }

    private void expire(long now) {
        normal.removeIf(frame -> frame.expires() <= now);
        critical.removeIf(frame -> frame.expires() <= now);
        mail.values().removeIf(frame -> frame.expires() <= now);
        sentMail.keySet().retainAll(mail.keySet());
        if (stats != null && stats.expires() <= now) stats = null;
    }
}
