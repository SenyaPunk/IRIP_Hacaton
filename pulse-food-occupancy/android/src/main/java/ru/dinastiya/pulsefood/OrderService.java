package ru.dinastiya.pulsefood;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.JsonReader;
import android.webkit.CookieManager;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import javax.net.ssl.HttpsURLConnection;

/** One authenticated stream per device, only while the kitchen has outstanding orders. */
public final class OrderService extends Service {
    private static final String API = FoodActivity.ORIGIN + "/api/preorder/v78/api/v1";
    private static final String READY = "order_ready", TRACK = "order_tracking";
    private static final int SERVICE_ID = 101;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private SharedPreferences prefs;
    private NotificationManager notifications;
    private PendingIntent openOrders;
    private volatile HttpsURLConnection stream;
    private volatile boolean closed;
    private String account;
    private volatile int latest;
    private int hint;

    static boolean allowed(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        NotificationChannel ready = manager.getNotificationChannel(READY);
        return manager.areNotificationsEnabled() && (ready == null || ready.getImportance() != NotificationManager.IMPORTANCE_NONE);
    }

    static void switchUser(Context context, String user) {
        context.getSharedPreferences("order-alerts", MODE_PRIVATE).edit()
                .putString("account", user).remove("ready").remove("tracking").apply();
        context.stopService(new Intent(context, OrderService.class));
        context.getSystemService(NotificationManager.class).cancelAll();
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onCreate() {
        super.onCreate();
        prefs = getSharedPreferences("order-alerts", MODE_PRIVATE);
        notifications = getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel(READY, getString(R.string.orders_channel),
                NotificationManager.IMPORTANCE_HIGH));
        notifications.createNotificationChannel(new NotificationChannel(TRACK, getString(R.string.tracking_channel),
                NotificationManager.IMPORTANCE_LOW));
        openOrders = PendingIntent.getActivity(this, 0, new Intent(this, FoodActivity.class)
                        .setAction(FoodActivity.ORDERS).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    private Notification.Builder notification(String channel) {
        return new Notification.Builder(this, channel).setSmallIcon(R.drawable.ic_order)
                .setColor(0xff1668dc).setVisibility(Notification.VISIBILITY_PRIVATE).setContentIntent(openOrders);
    }

    private void tracking(int text) {
        if (hint == text) return;
        hint = text;
        startForeground(SERVICE_ID, notification(TRACK).setOngoing(true).setOnlyAlertOnce(true)
                .setContentTitle(getString(R.string.tracking)).setContentText(getString(text))
                .setCategory(Notification.CATEGORY_STATUS).build());
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        String user = intent == null ? prefs.getString("tracking", "") : intent.getStringExtra("account");
        if (user == null || user.isEmpty() || !user.equals(prefs.getString("account", "")) || !allowed(this)) {
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        latest = startId;
        if (account == null) {
            account = user;
            prefs.edit().putString("tracking", account).apply();
            tracking(R.string.tracking_hint);
            worker.execute(this::listen);
        }
        return START_STICKY;
    }

    private boolean current() {
        return !closed && account.equals(prefs.getString("account", ""));
    }

    private void finishTracking(int startId) {
        if (!current() || latest != startId) return;
        prefs.edit().remove("tracking").apply();
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf(startId);
    }

    @Override public void onTimeout(int startId, int type) {
        stopSelf();
    }

    @Override public void onDestroy() {
        closed = true;
        worker.shutdownNow();
        HttpsURLConnection connection = stream;
        if (connection != null) new Thread(connection::disconnect, "close-order-events").start();
        super.onDestroy();
    }

    private static final class SessionExpired extends IOException {}

    private HttpsURLConnection open(String path, boolean events) throws IOException {
        String cookies = CookieManager.getInstance().getCookie(FoodActivity.ORIGIN + "/");
        if (cookies == null || !cookies.contains("__Host-food_session=")) throw new SessionExpired();
        HttpsURLConnection connection = (HttpsURLConnection) new URL(API + path).openConnection();
        connection.setInstanceFollowRedirects(false);
        connection.setUseCaches(false);
        connection.setConnectTimeout(8000);
        connection.setReadTimeout(events ? 38000 : 10000);
        connection.setRequestProperty("Accept", events ? "text/event-stream" : "application/json");
        connection.setRequestProperty("Cookie", cookies);
        connection.setRequestProperty("X-Expected-Account", account);
        connection.setRequestProperty("X-Food-Account", "student-1");
        try {
            int code = connection.getResponseCode();
            if (code == 401 || code == 403) throw new SessionExpired();
            if (code != 200) throw new IOException("Unexpected order response");
            return connection;
        } catch (IOException e) {
            connection.disconnect();
            throw e;
        }
    }

    // Only read the fields needed for notifications. Never persist receipts, QR codes or cookies.
    private OrderSnapshot snapshot() throws IOException {
        HttpsURLConnection connection = open("/orders", false);
        try (JsonReader json = new JsonReader(new InputStreamReader(connection.getInputStream(), StandardCharsets.UTF_8))) {
            OrderSnapshot result = new OrderSnapshot();
            json.beginObject();
            boolean found = false;
            while (json.hasNext()) {
                if (!json.nextName().equals("orders")) {
                    json.skipValue();
                    continue;
                }
                found = true;
                json.beginArray();
                while (json.hasNext()) {
                    long id = 0;
                    int number = 0;
                    String status = "";
                    json.beginObject();
                    while (json.hasNext()) {
                        switch (json.nextName()) {
                            case "order_id": id = json.nextLong(); break;
                            case "number": number = json.nextInt(); break;
                            case "status": status = json.nextString(); break;
                            default: json.skipValue();
                        }
                    }
                    json.endObject();
                    result.add(id, number, status);
                }
                json.endArray();
            }
            json.endObject();
            if (!found) throw new IOException("Missing orders");
            return result;
        } finally {
            connection.disconnect();
        }
    }

    private void publish(int startId, OrderSnapshot result) {
        if (!current()) return;
        if (!allowed(this)) {
            finishTracking(startId);
            return;
        }
        Set<String> seen = prefs.getStringSet("ready", Collections.emptySet());
        for (String id : seen) {
            if (!result.ready.containsKey(id)) notifications.cancel(id, 1);
        }
        result.ready.forEach((id, number) -> {
            if (seen.contains(id)) return;
            notifications.notify(id, 1, notification(READY)
                    .setContentTitle(getString(R.string.ready_title, number))
                    .setContentText(getString(R.string.pickup_hint))
                    .setCategory(Notification.CATEGORY_EVENT).setAutoCancel(true)
                    .setTimeoutAfter(30 * 60_000L).build());
        });
        prefs.edit().putStringSet("ready", new HashSet<>(result.ready.keySet())).apply();
        if (result.waiting) tracking(R.string.tracking_hint);
        else finishTracking(startId);
    }

    private boolean refresh() throws IOException {
        int startId = latest;
        OrderSnapshot result = snapshot();
        main.post(() -> publish(startId, result));
        return result.waiting || latest != startId;
    }

    private void listen() {
        int delay = 1;
        while (current()) {
            try {
                if (!refresh()) {
                    // Wait for the main thread to stop this service, or pick up a new start.
                    Thread.sleep(500);
                    continue;
                }
                stream = open("/me/stream", true);
                try (BufferedReader input = new BufferedReader(new InputStreamReader(stream.getInputStream(), StandardCharsets.UTF_8))) {
                    int pings = 0;
                    String line;
                    while (current() && (line = input.readLine()) != null) {
                        delay = 1;
                        // resync closes the gap between the initial GET and subscribing.
                        if (OrderSnapshot.shouldRefresh(line) || (line.startsWith(":") && ++pings >= 4)) {
                            pings = 0;
                            if (!refresh()) break;
                        }
                    }
                }
            } catch (SessionExpired invalid) {
                main.post(() -> { if (current()) switchUser(this, ""); });
                return;
            } catch (IOException | IllegalStateException failure) {
                main.post(() -> { if (current()) tracking(R.string.reconnecting); });
            } catch (InterruptedException stopped) {
                return;
            } finally {
                if (stream != null) stream.disconnect();
                stream = null;
            }
            try { Thread.sleep(delay * 1000L); }
            catch (InterruptedException stopped) { return; }
            delay = Math.min(20, delay * 2);
        }
    }
}
