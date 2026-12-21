package ru.avtoves.driver;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.ActivityNotFoundException;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.IntentFilter;
import android.os.Environment;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.graphics.Color;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;
import android.content.ContentValues;
import android.provider.MediaStore;
import android.webkit.GeolocationPermissions;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.widget.FrameLayout;
import android.webkit.WebView;

import com.google.firebase.messaging.FirebaseMessaging;

import org.json.JSONObject;

public class MainActivity extends Activity {
    private WebView webView;
    private FrameLayout frame;
    private static final int PICK_PHOTO = 7;
    private static final int ASK_LOCATION = 8;
    private ValueCallback<Uri[]> photoCallback;
    private Uri cameraUri;
    private static final String POINT = "-?\\d+(\\.\\d+)?,-?\\d+(\\.\\d+)?";
    private static final String POINTS = POINT + "(~" + POINT + "){0,49}";

    /** Мост для страницы приложения: она лежит внутри APK, чужие сайты сюда не загружаются. */
    private final class Bridge {
        @JavascriptInterface
        public void notify(String title, String text) {
            Notifier.show(MainActivity.this, title, text);
        }

        /** Одна точка: маршрут от текущего места до клиента в Яндекс Картах. */
        @JavascriptInterface
        public void openMap(double lat, double lon, String label) {
            if (!valid(lat, lon)) {
                return;
            }
            openRoute(lat + "," + lon);
        }

        /** Несколько точек «шир,долг~шир,долг~…» в порядке объезда: маршрут от текущего места через все. */
        @JavascriptInterface
        public void openRoute(String points) {
            if (points == null || !points.matches("-?\\d+(\\.\\d+)?,-?\\d+(\\.\\d+)?(~-?\\d+(\\.\\d+)?,-?\\d+(\\.\\d+)?){0,49}")) {
                return;
            }
            String query = "?rtext=~" + points + "&rtt=auto";
            // Сначала приложение Яндекс Карты, если его нет — Яндекс Карты в браузере
            Intent app = new Intent(Intent.ACTION_VIEW, Uri.parse("yandexmaps://maps.yandex.ru/" + query))
                    .setPackage("ru.yandex.yandexmaps").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                startActivity(app);
            } catch (ActivityNotFoundException noApp) {
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("https://yandex.ru/maps/" + query))
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            }
        }

        /** Звонок клиенту: открывается набор номера (разрешение на звонки не нужно — водитель жмёт «Вызов»). */
        @JavascriptInterface
        public void dial(String phone) {
            if (phone == null || !phone.matches("\\+?\\d{5,15}")) {
                return;
            }
            start(new Intent(Intent.ACTION_DIAL, Uri.parse("tel:" + phone)));
        }

        /**
         * Маршрут от текущего места водителя: app = "navi" (Яндекс Навигатор) или "maps" (Яндекс Карты).
         * points — «шир,долг~…» в порядке объезда; если координат нет — text, адрес для поиска.
         * Нет Навигатора — открываются Карты, нет Карт — Яндекс Карты в браузере.
         */
        @JavascriptInterface
        public void route(String app, String points, String text) {
            routeFrom(app, "", points, text);
        }

        /**
         * То же, но с точкой старта — где водитель сейчас по GPS (без неё Яндекс Карты иногда не строят маршрут).
         * Адрес без координат Карты маршрутом не строят: открываем поиск по адресу, водитель жмёт «Маршрут».
         */
        @JavascriptInterface
        public void routeFrom(String app, String from, String points, String text) {
            String start = from != null && from.matches(POINT) ? from : "";
            boolean hasPoints = points != null && points.matches(POINTS);
            String address = text == null ? "" : text.trim();
            if (!hasPoints && (address.isEmpty() || address.length() > 300)) {
                return;
            }
            String[] list = hasPoints ? points.split("~") : new String[0];
            if ("navi".equals(app)) {
                String navi;
                if (hasPoints) {
                    String[] to = list[list.length - 1].split(",");
                    StringBuilder q = new StringBuilder("yandexnavi://build_route_on_map?lat_to=" + to[0] + "&lon_to=" + to[1]);
                    for (int i = 0; i < list.length - 1; i++) {        // промежуточные точки по порядку объезда
                        String[] via = list[i].split(",");
                        q.append("&lat_via_").append(i).append('=').append(via[0])
                                .append("&lon_via_").append(i).append('=').append(via[1]);
                    }
                    navi = q.toString();
                } else {
                    navi = "yandexnavi://map_search?text=" + Uri.encode(address);
                }
                if (start(new Intent(Intent.ACTION_VIEW, Uri.parse(navi)).setPackage("ru.yandex.yandexnavi"))) {
                    return;
                }
            }
            String query = hasPoints ? "?rtext=" + start + "~" + points + "&rtt=auto" : "?text=" + Uri.encode(address);
            if (start(new Intent(Intent.ACTION_VIEW, Uri.parse("yandexmaps://maps.yandex.ru/" + query))
                    .setPackage("ru.yandex.yandexmaps"))) {
                return;
            }
            start(new Intent(Intent.ACTION_VIEW, Uri.parse("https://yandex.ru/maps/" + query)));
        }

        private boolean start(Intent intent) {
            try {
                startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                return true;
            } catch (ActivityNotFoundException noApp) {
                return false;
            }
        }

        private boolean valid(double lat, double lon) {
            return !Double.isNaN(lat) && !Double.isNaN(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180;
        }

        /** Подсказка «Вы на базе — взвеситься»: местоположение нужно только на телефоне, на сервер оно не уходит. */
        @JavascriptInterface
        public void requestLocation() {
            runOnUiThread(() -> {
                if (checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[]{Manifest.permission.ACCESS_COARSE_LOCATION,
                            Manifest.permission.ACCESS_FINE_LOCATION}, ASK_LOCATION);
                }
            });
        }

        @JavascriptInterface
        public void requestPush() {
            runOnUiThread(MainActivity.this::setUpPush);
        }

        /** Номер сборки этого APK: страница сравнивает его с последней версией на сервере. */
        @JavascriptInterface
        public long appBuild() {
            try {
                android.content.pm.PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
            } catch (Exception e) {
                return 0;
            }
        }

        /** Установлено из Google Play — там обновляет сам Play, своё «Обновить» не показываем. */
        @JavascriptInterface
        public boolean fromPlay() {
            try {
                String who = Build.VERSION.SDK_INT >= 30
                        ? getPackageManager().getInstallSourceInfo(getPackageName()).getInstallingPackageName()
                        : getPackageManager().getInstallerPackageName(getPackageName());
                return "com.android.vending".equals(who);
            } catch (Exception e) {
                return false;
            }
        }

        /** «Обновить»: скачать новый APK с сервера АвтоВес и открыть установку поверх старой версии (данные сохраняются). */
        @JavascriptInterface
        public void installUpdate(String url) {
            if (url == null || !(url.startsWith("https://") || url.startsWith("http://")) || !url.endsWith("/api/app/update.apk")) {
                return;
            }
            runOnUiThread(() -> downloadUpdate(url));
        }
    }

    private long updateId = -1;
    private BroadcastReceiver updateReceiver;

    private void updateState(String state) {
        if (webView != null) {
            webView.evaluateJavascript("window.avtovesUpdateState && window.avtovesUpdateState(" + JSONObject.quote(state) + ")", null);
        }
    }

    private void downloadUpdate(String url) {
        try {
            DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
            java.io.File old = new java.io.File(getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), "AvtoVes-update.apk");
            if (old.exists()) {
                old.delete();
            }
            DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url))
                    .setTitle("АвтоВес — обновление")
                    .setMimeType("application/vnd.android.package-archive")
                    .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE)
                    .setDestinationInExternalFilesDir(this, Environment.DIRECTORY_DOWNLOADS, "AvtoVes-update.apk");
            if (updateReceiver == null) {
                updateReceiver = new BroadcastReceiver() {
                    @Override
                    public void onReceive(Context context, Intent intent) {
                        long id = intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1);
                        if (id == updateId) {
                            installDownloaded(id);
                        }
                    }
                };
                IntentFilter filter = new IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE);
                if (Build.VERSION.SDK_INT >= 33) {
                    registerReceiver(updateReceiver, filter, Context.RECEIVER_EXPORTED);
                } else {
                    registerReceiver(updateReceiver, filter);
                }
            }
            updateId = dm.enqueue(req);
            updateState("downloading");
        } catch (Exception e) {
            openInBrowser(url);
        }
    }

    private void installDownloaded(long id) {
        DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
        Uri uri = dm.getUriForDownloadedFile(id);
        if (uri == null) {
            updateState("error");
            return;
        }
        Intent install = new Intent(Intent.ACTION_VIEW)
                .setDataAndType(uri, "application/vnd.android.package-archive")
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
        try {
            updateState("install");
            startActivity(install);           // первый раз Android спросит «Разрешить установку из этого источника»
        } catch (ActivityNotFoundException e) {
            updateState("error");
        }
    }

    private void openInBrowser(String url) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        } catch (ActivityNotFoundException e) {
            updateState("error");
        }
    }

    @Override
    protected void onDestroy() {
        if (updateReceiver != null) {
            try {
                unregisterReceiver(updateReceiver);
            } catch (IllegalArgumentException ignored) {
                // уже снят
            }
            updateReceiver = null;
        }
        super.onDestroy();
    }

    @SuppressLint({"SetJavaScriptEnabled", "JavascriptInterface"})
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        Notifier.ensureChannel(this);
        webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setGeolocationEnabled(true);
        // Крупный шрифт в настройках планшета/телефона: увеличиваем, но не больше чем на 30 % — иначе кнопки не помещаются
        settings.setTextZoom(Math.min(130, Math.round(getResources().getConfiguration().fontScale * 100)));
        webView.addJavascriptInterface(new Bridge(), "Android");
        webView.setWebChromeClient(new WebChromeClient() {
            /** Фото пломбы: камера (Android 10+) или галерея. */
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (photoCallback != null) {
                    photoCallback.onReceiveValue(null);
                }
                photoCallback = callback;
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
                Intent chooser = Intent.createChooser(pick, "Фото пломбы");
                cameraUri = null;
                if (Build.VERSION.SDK_INT >= 29) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Images.Media.DISPLAY_NAME, "plomba_" + System.currentTimeMillis() + ".jpg");
                    values.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
                    values.put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/AvtoVes");
                    cameraUri = getContentResolver().insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
                    if (cameraUri != null) {
                        Intent camera = new Intent(MediaStore.ACTION_IMAGE_CAPTURE).putExtra(MediaStore.EXTRA_OUTPUT, cameraUri)
                                .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
                        chooser.putExtra(Intent.EXTRA_INITIAL_INTENTS, new Intent[]{camera});
                    }
                }
                try {
                    startActivityForResult(chooser, PICK_PHOTO);
                } catch (ActivityNotFoundException e) {
                    photoCallback = null;
                    return false;
                }
                return true;
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
                boolean ok = checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
                callback.invoke(origin, ok, false);
            }
        });
        // Страница — внутри рамки: отступы от строки состояния и нижней панели ставим рамке.
        // У самого WebView отступы не работают — страница всё равно уходит под часы и панель задач планшета.
        frame = new FrameLayout(this);
        frame.addView(webView, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        setContentView(frame);
        fitSystemBars();
        if (Build.VERSION.SDK_INT >= 33) {
            // Android 16 больше не вызывает onBackPressed: «Назад» приходит сюда
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, (OnBackInvokedCallback) this::goBack);
        }
        webView.loadUrl("file:///android_asset/app.html");
    }

    /** С Android 15 окно занимает весь экран: отодвигаем страницу от строки состояния, жестов и клавиатуры. */
    private void fitSystemBars() {
        int steel = Color.rgb(0xDF, 0xE5, 0xEA);              // фон страницы приложения
        getWindow().getDecorView().setBackgroundColor(steel);
        frame.setBackgroundColor(steel);
        webView.setBackgroundColor(steel);
        if (Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController bars = getWindow().getInsetsController();
            if (bars != null) {                                // тёмные значки на светлом фоне
                int light = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                        | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
                bars.setSystemBarsAppearance(light, light);
            }
            frame.setOnApplyWindowInsetsListener((View v, WindowInsets insets) -> {
                // строка состояния, вырез камеры, нижняя панель / панель задач планшета, клавиатура
                android.graphics.Insets i = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime()
                        | WindowInsets.Type.tappableElement());
                v.setPadding(i.left, i.top, i.right, i.bottom);
                return WindowInsets.CONSUMED;
            });
            frame.requestApplyInsets();
        }
    }

    /** «Назад»: сначала закрывается открытый экран приложения, на главном — выход. */
    private void goBack() {
        webView.evaluateJavascript("window.avtovesBack && window.avtovesBack()", value -> {
            if (!"true".equals(value)) {
                finish();
            }
        });
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent result) {
        super.onActivityResult(requestCode, resultCode, result);
        if (requestCode != PICK_PHOTO || photoCallback == null) {
            return;
        }
        Uri[] picked = null;
        if (resultCode == RESULT_OK) {
            if (result != null && result.getData() != null) {
                picked = new Uri[]{result.getData()};        // выбрали из галереи
                if (cameraUri != null) {
                    getContentResolver().delete(cameraUri, null, null);   // заготовка для камеры не понадобилась
                }
            } else if (cameraUri != null) {
                picked = new Uri[]{cameraUri};               // сняли камерой
            }
        } else if (cameraUri != null) {
            getContentResolver().delete(cameraUri, null, null);   // съёмку отменили — пустой файл не оставляем
        }
        photoCallback.onReceiveValue(picked);
        photoCallback = null;
    }

    private void setUpPush() {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        try {
            FirebaseMessaging.getInstance().getToken().addOnCompleteListener(task -> {
                if (task.isSuccessful() && task.getResult() != null) {
                    webView.evaluateJavascript("window.avtovesPushToken && window.avtovesPushToken("
                            + JSONObject.quote(task.getResult()) + ")", null);
                }
            });
        } catch (RuntimeException ignored) {
            // приложение собрано без google-services.json: уведомления через Google выключены
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {           // Android 12 и старше
        goBack();
    }
}
