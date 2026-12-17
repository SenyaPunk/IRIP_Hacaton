package ru.dinastiya.pulsefood;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Build;
import android.provider.Settings;
import android.webkit.WebView;
import android.widget.Toast;

import androidx.webkit.JavaScriptReplyProxy;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import java.util.Collections;

final class OrderBridge {
    private static final int REQUEST = 704;
    private final Activity owner;
    private final SharedPreferences prefs;
    private String account = "";
    private JavaScriptReplyProxy client;
    private boolean resumed, pending, asking, manual, started;

    OrderBridge(Activity activity, WebView web) {
        owner = activity;
        prefs = activity.getSharedPreferences("order-alerts", Context.MODE_PRIVATE);
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return;
        WebViewCompat.addWebMessageListener(web, "PulseOrders", Collections.singleton(FoodActivity.ORIGIN),
                (view, message, origin, main, reply) -> {
                    if (!main || !FoodActivity.trusted(origin) || owner.isDestroyed()) return;
                    String data = message.getData();
                    if (data == null || data.length() > 85) return;
                    int split = data.indexOf(':');
                    if (split < 0) return;
                    String name = data.substring(0, split);
                    String user = data.substring(split + 1);
                    if (!user.isEmpty() && !user.matches("user-[0-9a-f]{64}")) return;
                    if ("session".equals(name)) {
                        account = user;
                        pending = manual = started = false;
                        if (!user.equals(prefs.getString("account", ""))) {
                            OrderService.switchUser(owner, user);
                        }
                    } else {
                        if (user.isEmpty() || !account.equals(user)) return;
                        switch (name) {
                            case "enable": manual = true; break;
                            case "watch": break;
                            case "catchup": if (!OrderService.allowed(owner)) return; break;
                            default: return;
                        }
                        pending = true;
                    }
                    client = reply;
                    update();
                });
    }

    void pause() { resumed = false; }

    void resume() {
        resumed = true;
        update();
    }

    boolean permissionResult(int request) {
        if (request != REQUEST) return false;
        asking = false;
        update();
        return true;
    }

    private void update() {
        if (!resumed || asking || client == null || account.isEmpty()) return;
        boolean allowed = OrderService.allowed(owner);
        if (pending && !allowed) {
            started = false;
            if (Build.VERSION.SDK_INT >= 33
                    && owner.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                    && (!prefs.getBoolean("asked", false) || (manual &&
                    owner.shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)))) {
                asking = true;
                manual = false;
                prefs.edit().putBoolean("asked", true).apply();
                owner.requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST);
                return;
            }
            if (manual) {
                manual = false;
                owner.startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                        .putExtra(Settings.EXTRA_APP_PACKAGE, owner.getPackageName()));
                return;
            }
        }
        if (pending && allowed) {
            manual = pending = false;
            try {
                owner.startForegroundService(new Intent(owner, OrderService.class).putExtra("account", account));
                started = true;
            } catch (IllegalStateException | SecurityException ex) {
                started = false;
                Toast.makeText(owner, R.string.push_retry, Toast.LENGTH_SHORT).show();
            }
        }
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            client.postMessage(allowed && started ? "on" : "off");
        }
    }
}
