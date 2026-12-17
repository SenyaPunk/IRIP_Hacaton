package ru.dinastiya.pulsefood;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedDispatcher;

public final class FoodActivity extends Activity {
    private static final String HOST = "162.35.229.100";
    static final String ORIGIN = "https://" + HOST;
    private static final String HOME = ORIGIN + "/services/food";
    static final String ORDERS = "ru.dinastiya.pulsefood.ORDERS";
    private static final String URL_STATE = "foodUrl";
    private WebView web;
    private ProgressBar progress;
    private View message;
    private FoodChrome chrome;
    private OrderBridge orders;
    private String currentUrl = HOME;
    private boolean failed;

    static boolean trusted(Uri uri) {
        return uri != null && "https".equals(uri.getScheme())
                && (HOST.equals(uri.getEncodedAuthority()) || (HOST + ":443").equals(uri.getEncodedAuthority()));
    }

    private static boolean page(String url) {
        if (url == null) return false;
        Uri uri = Uri.parse(url);
        if (!trusted(uri)) return false;
        String path = uri.getEncodedPath();
        return "/".equals(path) || "/services".equals(path) || "/services/food".equals(path)
                || (path != null && path.matches("/board/[a-z0-9-]+(/[a-z0-9-]+)?"));
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        setContentView(R.layout.activity_food);
        FrameLayout screen = findViewById(R.id.screen);
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            screen.setOnApplyWindowInsetsListener((view, insets) -> {
                android.graphics.Insets edges = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return WindowInsets.CONSUMED;
            });
            screen.requestApplyInsets();
        }
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::navigateBack);
        }
        message = findViewById(R.id.message);
        progress = findViewById(R.id.progress);
        web = findViewById(R.id.web);
        findViewById(R.id.retry).setOnClickListener(v -> {
            if (web == null) recreate();
            else load();
        });
        if (state != null && page(state.getString(URL_STATE))) currentUrl = state.getString(URL_STATE);
        else if (ORDERS.equals(getIntent().getAction())) currentUrl = HOME + "?orders=v78#order";
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setSupportMultipleWindows(false);
        settings.setGeolocationEnabled(false);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        chrome = new FoodChrome(this, progress);
        web.setWebChromeClient(chrome);
        web.setWebViewClient(new Navigation());
        orders = new OrderBridge(this, web);
        load();
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (ORDERS.equals(intent.getAction())) {
            currentUrl = HOME + "?orders=v78#order";
            if (web != null) load();
            else recreate();
        }
    }

    private void load() {
        failed = false;
        message.setVisibility(View.GONE);
        progress.setVisibility(View.VISIBLE);
        web.setVisibility(View.VISIBLE);
        web.loadUrl(currentUrl);
    }

    private void displayError(boolean offline) {
        failed = true;
        if (web != null) web.setVisibility(View.INVISIBLE);
        progress.setVisibility(View.GONE);
        ((TextView) findViewById(R.id.title)).setText(offline ? R.string.offline : R.string.unavailable);
        ((TextView) findViewById(R.id.hint)).setText(offline ? R.string.offline_hint : R.string.server_hint);
        message.setVisibility(View.VISIBLE);
    }

    private final class Navigation extends WebViewClient {
        @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri uri = request.getUrl();
            if (!request.isForMainFrame()) return !trusted(uri);
            if (page(uri.toString())) return false;
            if ("https".equals(uri.getScheme()) && "pulse.mirea.ru".equals(uri.getEncodedAuthority())) {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE));
                } catch (ActivityNotFoundException ignored) {
                    Toast.makeText(FoodActivity.this, R.string.external_error, Toast.LENGTH_SHORT).show();
                }
            }
            return true;
        }

        @Override public void onPageStarted(WebView view, String url, android.graphics.Bitmap icon) {
            if (page(url)) currentUrl = url;
            progress.setVisibility(View.VISIBLE);
        }

        @Override public void doUpdateVisitedHistory(WebView view, String url, boolean reload) {
            if (!failed && page(url)) currentUrl = url;
        }

        @Override public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (!request.isForMainFrame()) return;
            int code = error.getErrorCode();
            displayError(code == ERROR_HOST_LOOKUP || code == ERROR_CONNECT || code == ERROR_TIMEOUT);
        }

        @Override public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse error) {
            if (request.isForMainFrame()) displayError(false);
        }

        @Override public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
            releaseWebView();
            displayError(false);
            return true;
        }
    }

    // Корзина, карточка заказа и диалоги открываются без перехода по ссылке.
    private static final String BACK = """
        (() => {
          if (CSS.supports('selector(:popover-open)')) {
            const pop = document.querySelector(':popover-open');
            if (pop) { pop.hidePopover(); return true; }
          }
          const dialog = document.querySelector('dialog[open]');
          if (dialog) { dialog.close(); return true; }
          const campus = document.querySelector('#changeCampus[aria-expanded=true]');
          if (campus) { campus.click(); return true; }
          if (location.hash === '#order') {
            for (const link of document.querySelectorAll('[data-ticket=back], .fm-return[data-act=menu]')) {
              if (link.getClientRects().length) { link.click(); return true; }
            }
          }
          return false;
        })()
        """;

    private void navigateBack() {
        if (web == null || failed) { finish(); return; }
        if (!page(web.getUrl())) { finish(); return; }
        web.evaluateJavascript(BACK, handled -> {
            if (web == null || "true".equals(handled)) return;
            if (web.canGoBack()) web.goBack();
            else finish();
        });
    }

    // API 26-32 fallback. API 33+ registers OnBackInvokedDispatcher in onCreate.
    @SuppressLint("GestureBackNavigation")
    @Override public void onBackPressed() {
        navigateBack();
    }

    @Override protected void onSaveInstanceState(Bundle out) {
        out.putString(URL_STATE, currentUrl);
        super.onSaveInstanceState(out);
    }

    @Override protected void onPause() {
        orders.pause();
        if (web != null) web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override protected void onResume() {
        super.onResume();
        if (web != null) web.onResume();
        orders.resume();
    }

    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (orders.permissionResult(code)) return;
        if (chrome != null) chrome.permissionsResult(code);
    }

    @Override protected void onActivityResult(int code, int resultCode, Intent data) {
        super.onActivityResult(code, resultCode, data);
        if (chrome != null) chrome.fileResult(code, resultCode, data);
    }

    private void releaseWebView() {
        if (web == null) return;
        chrome.close();
        chrome = null;
        ((FrameLayout) findViewById(R.id.screen)).removeView(web);
        web.destroy();
        web = null;
    }

    @Override protected void onDestroy() {
        releaseWebView();
        super.onDestroy();
    }
}
