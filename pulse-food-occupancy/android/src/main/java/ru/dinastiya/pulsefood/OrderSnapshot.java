package ru.dinastiya.pulsefood;

import java.util.HashMap;
import java.util.Map;

final class OrderSnapshot {
    final Map<String, Integer> ready = new HashMap<>();
    boolean waiting;

    void add(long id, int number, String status) {
        if (id <= 0 || number <= 0) return;
        switch (status) {
            case "awaiting_payment":
            case "paid":
            case "awaiting_decision":
            case "cooking":
                waiting = true;
                break;
            case "ready":
                ready.put(Long.toString(id), number);
                break;
        }
    }

    static boolean shouldRefresh(String line) {
        if (!line.startsWith("event:")) return false;
        String event = line.substring(6).trim();
        return event.equals("resync") || event.equals("order");
    }
}
