package ru.dinastiya.pulsefood;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.view.View;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebView;
import android.widget.ProgressBar;
import android.widget.Toast;

import java.util.Arrays;
import java.util.Locale;

final class FoodChrome extends WebChromeClient {
    private static final int CAMERA = 11;
    private static final int PICK_MEDIA = 12;
    private final Activity activity;
    private final ProgressBar progress;
    private PermissionRequest pendingCamera;
    private ValueCallback<Uri[]> pendingFile;
    private boolean allowVideo;

    FoodChrome(Activity activity, ProgressBar progress) {
        this.activity = activity;
        this.progress = progress;
    }

    @Override public void onProgressChanged(WebView view, int value) {
        progress.setProgress(value);
        if (value >= 100) progress.setVisibility(View.GONE);
    }

    @Override public void onPermissionRequest(PermissionRequest request) {
        if (!FoodActivity.trusted(request.getOrigin()) || pendingCamera != null
                || !Arrays.asList(request.getResources()).contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) {
            request.deny();
            return;
        }
        pendingCamera = request;
        if (hasCameraAccess()) permissionsResult(CAMERA);
        else activity.requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA);
    }

    private boolean hasCameraAccess() {
        return activity.checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    void permissionsResult(int code) {
        if (code != CAMERA || pendingCamera == null) return;
        PermissionRequest request = pendingCamera;
        pendingCamera = null;
        if (hasCameraAccess()) request.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE});
        else {
            request.deny();
            Toast.makeText(activity, R.string.camera_denied, Toast.LENGTH_LONG).show();
        }
    }

    @Override public void onPermissionRequestCanceled(PermissionRequest request) {
        if (request == pendingCamera) pendingCamera = null;
    }

    @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                               FileChooserParams params) {
        if (pendingFile != null || view.getUrl() == null || !FoodActivity.trusted(Uri.parse(view.getUrl()))) {
            callback.onReceiveValue(null);
            return true;
        }
        pendingFile = callback;
        String accept = String.join(",", params.getAcceptTypes()).toLowerCase(Locale.ROOT);
        allowVideo = accept.contains("video/") || accept.contains(".mp4");
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE);
        if (allowVideo) {
            pick.setType("*/*").putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"image/*", "video/*"});
        } else {
            pick.setType("image/*");
        }
        try {
            activity.startActivityForResult(pick, PICK_MEDIA);
        } catch (ActivityNotFoundException e) {
            pendingFile = null;
            callback.onReceiveValue(null);
            Toast.makeText(activity, R.string.picker_error, Toast.LENGTH_SHORT).show();
        }
        return true;
    }

    void fileResult(int code, int resultCode, Intent data) {
        if (code != PICK_MEDIA || pendingFile == null) return;
        ValueCallback<Uri[]> callback = pendingFile;
        pendingFile = null;
        Uri uri = resultCode == Activity.RESULT_OK && data != null ? data.getData() : null;
        if (uri != null && "content".equals(uri.getScheme())) {
            try {
                String type = activity.getContentResolver().getType(uri);
                if (type != null && (type.startsWith("image/") || allowVideo && type.startsWith("video/"))) {
                    callback.onReceiveValue(new Uri[]{uri});
                    return;
                }
            } catch (SecurityException ignored) {
                // Доступ мог быть отозван, пока работал системный выбор файла.
            }
        }
        if (uri != null) Toast.makeText(activity, R.string.picker_error, Toast.LENGTH_SHORT).show();
        callback.onReceiveValue(null);
    }

    void close() {
        if (pendingCamera != null) pendingCamera.deny();
        if (pendingFile != null) pendingFile.onReceiveValue(null);
        pendingCamera = null;
        pendingFile = null;
    }
}
