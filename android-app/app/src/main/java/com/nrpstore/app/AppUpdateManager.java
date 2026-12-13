package com.nrpstore.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.Settings;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class AppUpdateManager {
    private static final String UPDATE_JSON =
        "https://raw.githubusercontent.com/akibulhuxn35-hue/nrp-store/main/update.json";

    private final Activity activity;
    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private long downloadId = -1;
    private Uri pendingApkUri;
    private boolean receiverRegistered = false;

    private final BroadcastReceiver downloadReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (DownloadManager.ACTION_DOWNLOAD_COMPLETE.equals(intent.getAction())) {
                long id = intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1);
                if (id == downloadId) {
                    DownloadManager dm = (DownloadManager)
                        activity.getSystemService(Context.DOWNLOAD_SERVICE);
                    android.app.DownloadManager.Query query =
                        new android.app.DownloadManager.Query().setFilterById(downloadId);
                    android.database.Cursor cursor = dm.query(query);

                    boolean downloadSuccessful = false;
                    if (cursor != null) {
                        if (cursor.moveToFirst()) {
                            int status = cursor.getInt(
                                cursor.getColumnIndexOrThrow(
                                    DownloadManager.COLUMN_STATUS));
                            downloadSuccessful =
                                status == DownloadManager.STATUS_SUCCESSFUL;
                        }
                        cursor.close();
                    }

                    pendingApkUri = downloadSuccessful
                        ? dm.getUriForDownloadedFile(downloadId) : null;

                    if (pendingApkUri == null) {
                        Toast.makeText(activity, "Download failed. Please try again.",
                            Toast.LENGTH_LONG).show();
                    } else {
                        installDownloadedApk();
                    }
                }
            }
        }
    };

    public AppUpdateManager(Activity activity) {
        this.activity = activity;
    }

    public void checkForUpdates() {
        executor.execute(() -> {
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(UPDATE_JSON).openConnection();
                connection.setConnectTimeout(10000);
                connection.setReadTimeout(10000);
                connection.setRequestMethod("GET");

                if (connection.getResponseCode() != 200) return;

                BufferedReader reader = new BufferedReader(
                    new InputStreamReader(connection.getInputStream()));
                StringBuilder body = new StringBuilder();
                String line;
                while ((line = reader.readLine()) != null) body.append(line);
                reader.close();

                JSONObject json = new JSONObject(body.toString());
                int latestCode = json.getInt("versionCode");
                String latestName = json.getString("versionName");
                String apkUrl = json.getString("apkUrl");
                String notes = json.optString("releaseNotes", "Performance improvements");

                PackageInfo info = activity.getPackageManager()
                    .getPackageInfo(activity.getPackageName(), 0);
                int currentCode;
                if (Build.VERSION.SDK_INT >= 28) {
                    currentCode = (int) info.getLongVersionCode();
                } else {
                    currentCode = info.versionCode;
                }

                if (latestCode > currentCode &&
                    apkUrl.startsWith("https://github.com/akibulhuxn35-hue/nrp-store/releases/download/")) {
                    activity.runOnUiThread(() ->
                        showUpdateDialog(latestName, notes, apkUrl));
                }
            } catch (Exception ignored) {
                // Keep the app usable if update checking is unavailable.
            } finally {
                if (connection != null) connection.disconnect();
            }
        });
    }

    private void showUpdateDialog(String version, String notes, String apkUrl) {
        if (activity.isFinishing() || activity.isDestroyed()) return;

        new AlertDialog.Builder(activity)
            .setTitle("NRP STORE — New Version Available!")
            .setMessage("Update Available\n\nLatest Version: " + version +
                "\n\nWhat's New?\n" + notes)
            .setNegativeButton("Later", (dialog, which) -> dialog.dismiss())
            .setPositiveButton("Download Update", (dialog, which) ->
                startDownload(apkUrl))
            .setCancelable(true)
            .show();
    }

    private void startDownload(String apkUrl) {
        try {
            IntentFilter filter = new IntentFilter(
                DownloadManager.ACTION_DOWNLOAD_COMPLETE);

            if (Build.VERSION.SDK_INT >= 33) {
                activity.registerReceiver(downloadReceiver, filter,
                    Context.RECEIVER_NOT_EXPORTED);
            } else {
                activity.registerReceiver(downloadReceiver, filter);
            }
            receiverRegistered = true;

            DownloadManager.Request request =
                new DownloadManager.Request(Uri.parse(apkUrl));
            request.setTitle("NRP STORE Update");
            request.setDescription("Downloading the latest version...");
            request.setNotificationVisibility(
                DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            request.setDestinationInExternalFilesDir(activity,
                Environment.DIRECTORY_DOWNLOADS, "NRP-STORE-update.apk");

            DownloadManager dm = (DownloadManager)
                activity.getSystemService(Context.DOWNLOAD_SERVICE);
            downloadId = dm.enqueue(request);

            Toast.makeText(activity, "Update downloading...",
                Toast.LENGTH_LONG).show();
        } catch (Exception e) {
            Toast.makeText(activity, "Could not start download.",
                Toast.LENGTH_LONG).show();
        }
    }

    private void installDownloadedApk() {
        if (pendingApkUri == null) return;

        if (Build.VERSION.SDK_INT >= 26 &&
            !activity.getPackageManager().canRequestPackageInstalls()) {
            new AlertDialog.Builder(activity)
                .setTitle("Allow app installation")
                .setMessage("Allow NRP STORE to install the downloaded update. Android will ask you to confirm installation.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Settings", (d, w) -> {
                    Intent settings = new Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + activity.getPackageName()));
                    activity.startActivity(settings);
                })
                .show();
            return;
        }

        Intent install = new Intent(Intent.ACTION_VIEW);
        install.setDataAndType(pendingApkUri,
            "application/vnd.android.package-archive");
        install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        install.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);

        try {
            activity.startActivity(install);
        } catch (Exception e) {
            Toast.makeText(activity, "Unable to open Android installer.",
                Toast.LENGTH_LONG).show();
        }
    }

    public void onResume() {
        if (pendingApkUri != null &&
            (Build.VERSION.SDK_INT < 26 ||
             activity.getPackageManager().canRequestPackageInstalls())) {
            installDownloadedApk();
        }
    }

    public void close() {
        if (receiverRegistered) {
            try {
                activity.unregisterReceiver(downloadReceiver);
            } catch (Exception ignored) { }
        }
        executor.shutdownNow();
    }
}
