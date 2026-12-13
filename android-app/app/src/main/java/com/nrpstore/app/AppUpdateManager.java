
package com.nrpstore.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.app.ProgressDialog;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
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

    private static final String APK_PREFIX =
        "https://github.com/akibulhuxn35-hue/nrp-store/releases/download/";

    private static final String PREFS = "nrp_update";
    private static final String DOWNLOAD_ID = "download_id";
    private static final String APK_URI = "pending_apk_uri";

    private final Activity activity;
    private final ExecutorService executor =
        Executors.newSingleThreadExecutor();
    private final Handler handler =
        new Handler(Looper.getMainLooper());

    private ProgressDialog progressDialog;
    private boolean receiverRegistered = false;
    private boolean waitingForPermission = false;
    private boolean installerLaunched = false;

    private final Runnable progressRunnable =
        new Runnable() {
            @Override
            public void run() {
                checkDownloadStatus();
            }
        };

    private final BroadcastReceiver downloadReceiver =
        new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                long id = intent.getLongExtra(
                    DownloadManager.EXTRA_DOWNLOAD_ID, -1);

                if (id == getSavedDownloadId()) {
                    checkDownloadStatus();
                }
            }
        };

    public AppUpdateManager(Activity activity) {
        this.activity = activity;
        registerDownloadReceiver();
    }

    private SharedPreferences prefs() {
        return activity.getSharedPreferences(
            PREFS, Context.MODE_PRIVATE);
    }

    private long getSavedDownloadId() {
        return prefs().getLong(DOWNLOAD_ID, -1);
    }

    private void saveDownloadId(long id) {
        prefs().edit().putLong(DOWNLOAD_ID, id).apply();
    }

    private void clearDownloadId() {
        prefs().edit().remove(DOWNLOAD_ID).apply();
    }

    private void registerDownloadReceiver() {
        if (receiverRegistered) return;

        IntentFilter filter = new IntentFilter(
            DownloadManager.ACTION_DOWNLOAD_COMPLETE);

        try {
            if (Build.VERSION.SDK_INT >= 33) {
                activity.registerReceiver(
                    downloadReceiver,
                    filter,
                    Context.RECEIVER_NOT_EXPORTED
                );
            } else {
                activity.registerReceiver(downloadReceiver, filter);
            }
            receiverRegistered = true;
        } catch (Exception ignored) {
        }
    }

    public void checkForUpdates() {
        executor.execute(() -> {
            HttpURLConnection connection = null;

            try {
                connection = (HttpURLConnection)
                    new URL(UPDATE_JSON).openConnection();

                connection.setConnectTimeout(10000);
                connection.setReadTimeout(10000);

                if (connection.getResponseCode() != 200) return;

                BufferedReader reader = new BufferedReader(
                    new InputStreamReader(connection.getInputStream()));

                StringBuilder body = new StringBuilder();
                String line;

                while ((line = reader.readLine()) != null) {
                    body.append(line);
                }

                reader.close();

                JSONObject json = new JSONObject(body.toString());

                int latestCode = json.getInt("versionCode");
                String latestName = json.getString("versionName");
                String apkUrl = json.getString("apkUrl");
                String notes = json.optString(
                    "releaseNotes", "Performance improvements");

                PackageInfo info = activity.getPackageManager()
                    .getPackageInfo(activity.getPackageName(), 0);

                int currentCode = Build.VERSION.SDK_INT >= 28
                    ? (int) info.getLongVersionCode()
                    : info.versionCode;

                if (latestCode > currentCode &&
                    apkUrl.startsWith(APK_PREFIX)) {

                    activity.runOnUiThread(() ->
                        showUpdateDialog(latestName, notes, apkUrl));
                }

            } catch (Exception ignored) {
            } finally {
                if (connection != null) {
                    connection.disconnect();
                }
            }
        });
    }

    private void showUpdateDialog(
        String version, String notes, String apkUrl) {

        if (activity.isFinishing() || activity.isDestroyed()) return;

        new AlertDialog.Builder(activity)
            .setTitle("NRP STORE — New Version Available!")
            .setMessage(
                "Latest Version: " + version +
                "\n\nWhat's New?\n" + notes)
            .setNegativeButton("Later", (d, w) -> d.dismiss())
            .setPositiveButton("Download Update",
                (d, w) -> startDownload(apkUrl))
            .setCancelable(true)
            .show();
    }

    private void startDownload(String apkUrl) {
        try {
            if (!apkUrl.startsWith(APK_PREFIX)) {
                Toast.makeText(activity,
                    "Invalid update link.", Toast.LENGTH_LONG).show();
                return;
            }

            DownloadManager dm = (DownloadManager)
                activity.getSystemService(Context.DOWNLOAD_SERVICE);

            DownloadManager.Request request =
                new DownloadManager.Request(Uri.parse(apkUrl));

            request.setTitle("NRP STORE Update");
            request.setDescription("Downloading latest version...");
            request.setNotificationVisibility(
                DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);

            request.setDestinationInExternalFilesDir(
                activity,
                Environment.DIRECTORY_DOWNLOADS,
                "NRP-STORE-update.apk");

            long id = dm.enqueue(request);
            saveDownloadId(id);

            installerLaunched = false;
            showProgressDialog();
            handler.post(progressRunnable);

        } catch (Exception e) {
            Toast.makeText(activity,
                "Could not start download.", Toast.LENGTH_LONG).show();
        }
    }

    private void showProgressDialog() {
        if (activity.isFinishing() || activity.isDestroyed()) return;

        if (progressDialog == null) {
            progressDialog = new ProgressDialog(activity);
            progressDialog.setTitle("NRP STORE Update");
            progressDialog.setProgressStyle(
                ProgressDialog.STYLE_HORIZONTAL);
            progressDialog.setMax(100);
            progressDialog.setProgress(0);
            progressDialog.setCancelable(false);
            progressDialog.setMessage("Downloading update...");
            progressDialog.show();
        }
    }

    private void dismissProgressDialog() {
        handler.removeCallbacks(progressRunnable);

        if (progressDialog != null &&
            progressDialog.isShowing()) {
            progressDialog.dismiss();
        }

        progressDialog = null;
    }

    private void checkDownloadStatus() {
        long id = getSavedDownloadId();
        if (id == -1) return;

        try {
            DownloadManager dm = (DownloadManager)
                activity.getSystemService(Context.DOWNLOAD_SERVICE);

            DownloadManager.Query query =
                new DownloadManager.Query().setFilterById(id);

            android.database.Cursor cursor = dm.query(query);

            if (cursor == null) return;

            if (!cursor.moveToFirst()) {
                cursor.close();
                return;
            }

            int status = cursor.getInt(
                cursor.getColumnIndexOrThrow(
                    DownloadManager.COLUMN_STATUS));

            long downloaded = cursor.getLong(
                cursor.getColumnIndexOrThrow(
                    DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR));

            long total = cursor.getLong(
                cursor.getColumnIndexOrThrow(
                    DownloadManager.COLUMN_TOTAL_SIZE_BYTES));

            cursor.close();

            if (status == DownloadManager.STATUS_SUCCESSFUL) {
                dismissProgressDialog();

                Uri apkUri = dm.getUriForDownloadedFile(id);

                if (apkUri != null) {
                    prefs().edit().putString(APK_URI, apkUri.toString()).apply();
                    installDownloadedApk(apkUri);
                } else {
                    Toast.makeText(activity,
                        "Downloaded APK could not be opened.",
                        Toast.LENGTH_LONG).show();
                }

            } else if (status == DownloadManager.STATUS_FAILED) {
                dismissProgressDialog();
                clearDownloadId();

                Toast.makeText(activity,
                    "Download failed. Please try again.",
                    Toast.LENGTH_LONG).show();

            } else {
                showProgressDialog();

                if (total > 0 && progressDialog != null) {
                    int percent = (int) ((downloaded * 100) / total);
                    progressDialog.setProgress(percent);
                    progressDialog.setMessage(
                        "Downloading update... " + percent + "%");
                }

                handler.postDelayed(progressRunnable, 500);
            }

        } catch (Exception e) {
            handler.postDelayed(progressRunnable, 1500);
        }
    }

    private void installDownloadedApk(Uri apkUri) {
        if (activity.isFinishing() || activity.isDestroyed()) return;

        if (Build.VERSION.SDK_INT >= 26 &&
            !activity.getPackageManager().canRequestPackageInstalls()) {

            waitingForPermission = true;

            new AlertDialog.Builder(activity)
                .setTitle("Allow app installation")
                .setMessage(
                    "Allow NRP STORE to install updates. " +
                    "Android will ask you to confirm installation.")
                .setNegativeButton("Cancel", (d, w) -> {
                    waitingForPermission = false;
                })
                .setPositiveButton("Settings", (d, w) -> {
                    Intent settings = new Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + activity.getPackageName()));

                    activity.startActivity(settings);
                })
                .show();

            return;
        }

        if (installerLaunched) return;

        try {
            Intent install = new Intent(Intent.ACTION_VIEW);
            install.setDataAndType(
                apkUri,
                "application/vnd.android.package-archive");

            install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);

            installerLaunched = true;
            activity.startActivity(install);
            prefs().edit().remove(APK_URI).remove(DOWNLOAD_ID).apply();

        } catch (Exception e) {
            installerLaunched = false;

            Toast.makeText(activity,
                "Unable to open Android installer.",
                Toast.LENGTH_LONG).show();
        }
    }

    public void onResume() {
        if (waitingForPermission) {
            if (Build.VERSION.SDK_INT < 26 ||
                activity.getPackageManager().canRequestPackageInstalls()) {

                waitingForPermission = false;

                String savedUri = prefs().getString(APK_URI, null);
                if (savedUri != null) {
                    installDownloadedApk(Uri.parse(savedUri));
                } else if (getSavedDownloadId() != -1) {
                    checkDownloadStatus();
                }
            }
            return;
        }

        String savedUri = prefs().getString(APK_URI, null);
        if (savedUri != null) {
            installDownloadedApk(Uri.parse(savedUri));
        } else if (getSavedDownloadId() != -1) {
            checkDownloadStatus();
        }
    }

    public void close() {
        handler.removeCallbacksAndMessages(null);
        dismissProgressDialog();

        if (receiverRegistered) {
            try {
                activity.unregisterReceiver(downloadReceiver);
            } catch (Exception ignored) {
            }
            receiverRegistered = false;
        }

        executor.shutdownNow();
    }
}
