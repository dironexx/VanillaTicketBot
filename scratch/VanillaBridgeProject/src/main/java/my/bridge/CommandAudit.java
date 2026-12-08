package my.bridge;

import java.util.List;
import java.util.Locale;

final class CommandAudit {
    private CommandAudit() {}

    static String category(String command, List<String> dangerous) {
        String normalized = normalize(command);
        String root = normalized.split(" ", 2)[0];
        if (root.equals("lp") || root.equals("luckperms")) return "luckperms";
        if (root.equals("op") || root.equals("deop")) return "permissions";
        for (String rule : dangerous) {
            String prefix = normalize(rule);
            if (!prefix.isEmpty() && (normalized.equals(prefix) || normalized.startsWith(prefix + " "))) {
                return "dangerous";
            }
        }
        return null;
    }

    private static String normalize(String command) {
        String[] parts = command.strip().replaceFirst("^/+", "").strip().toLowerCase(Locale.ROOT).split("\\s+", 2);
        String root = parts[0];
        root = root.substring(root.lastIndexOf(':') + 1);
        return parts.length > 1 ? root + " " + parts[1].replaceAll("\\s+", " ") : root;
    }
}
