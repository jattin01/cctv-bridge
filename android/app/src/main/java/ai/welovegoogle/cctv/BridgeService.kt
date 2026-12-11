package ai.welovegoogle.cctv

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.AlarmManager
import android.app.Service
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import java.io.File
import java.net.Inet4Address

/**
 * The bridge on this phone: the same open-source bridge as on a PC (Python, run by Chaquopy) in a foreground service,
 * so it keeps finding and sending the cameras on this Wi-Fi with the screen off. It only makes outgoing connections
 * (HTTPS to the portal; the cameras on the local network). Started from the portal page in the app, and again after
 * a reboot while it is switched on.
 */
class BridgeService : Service() {
    companion object {
        private const val TAG = "CCTVBridge"
        private const val CHANNEL = "bridge"
        private const val NOTE_ID = 47652
        private const val ALERT_CHANNEL = "attention"
        private const val ALERT_ID = 47653
        const val UPDATE_ID = 47654
        const val EXTRA_CODE = "code"
        /** Tests only (emulator job): a local mock portal; only http://127.0.0.1:<port> is accepted. */
        const val EXTRA_PORTAL = "portal"
        private const val PREFS = "bridge"
        private const val KEY_ON = "on"
        private const val KEY_PORTAL = "portal_override"
        private const val WATCHDOG_JOB = 4765

        @Volatile var running = false
            private set

        fun isOn(ctx: Context) = ctx.getSharedPreferences(PREFS, MODE_PRIVATE).getBoolean(KEY_ON, false)

        fun start(ctx: Context, code: String?) {
            ctx.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_ON, true).apply()
            val i = Intent(ctx, BridgeService::class.java)
            if (!code.isNullOrBlank()) i.putExtra(EXTRA_CODE, code)
            try {
                ctx.startForegroundService(i)
            } catch (e: Exception) {          // Android 12+: not allowed from the background right now
                Log.w(TAG, "start later: ${e.message}")
            }
            scheduleWatchdog(ctx)
        }

        /** Every 15 minutes: start the bridge again if Android (or a phone maker's battery saver) stopped it. */
        fun scheduleWatchdog(ctx: Context) {
            val js = ctx.getSystemService(JobScheduler::class.java) ?: return
            if (js.getPendingJob(WATCHDOG_JOB) != null) return
            try {
                js.schedule(JobInfo.Builder(WATCHDOG_JOB, ComponentName(ctx, BridgeWatchdog::class.java))
                    .setPeriodic(15 * 60_000L).setPersisted(true).build())
            } catch (e: Exception) { Log.w(TAG, "watchdog", e) }
        }

        fun openWifiIntent(): Intent =
            if (Build.VERSION.SDK_INT >= 29) Intent(Settings.Panel.ACTION_WIFI) else Intent(Settings.ACTION_WIFI_SETTINGS)

        fun stop(ctx: Context) {
            ctx.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_ON, false).apply()
            ctx.getSystemService(JobScheduler::class.java)?.cancel(WATCHDOG_JOB)
            ctx.stopService(Intent(ctx, BridgeService::class.java))
        }

        /** JSON from the bridge, or {"running":false}. */
        fun status(ctx: Context): String = try {
            if (!Python.isStarted()) JSONObject().put("running", false).put("on", isOn(ctx)).toString()
            else JSONObject(Python.getInstance().getModule("cctvbridge.android").callAttr("status").toString())
                .put("on", isOn(ctx)).put("wifi_state", LanNet.state(ctx)).put("wifi_ssid", wifiName(ctx)).toString()
        } catch (e: Exception) {
            JSONObject().put("running", false).put("error", e.message ?: "").toString()
        }

        /** The Wi-Fi to show: the camera Wi-Fi when the phone left it, else the current one. */
        fun wifiName(ctx: Context): String {
            val j = LanNet.json(ctx)
            return if (j.optString("state") == "ok") j.optString("ssid").ifBlank { j.optString("camera_ssid") }
                   else j.optString("camera_ssid")
        }
    }

    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null
    private var multicast: WifiManager.MulticastLock? = null
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var lastError = ""
    @Volatile private var watching = false
    @Volatile private var mod: com.chaquo.python.PyObject? = null
    @Volatile private var lastWifi = ""
    @Volatile private var alerted = false
    @Volatile private var cameras = 0

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        running = true
        LanNet.start(this) { pushWifi() }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startInForeground("Starting…")
        holdLocks()
        // running = switched on, however it was started: comes back after updates / reboots, watched every 15 min
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_ON, true).apply()
        scheduleWatchdog(this)
        val code = intent?.getStringExtra(EXTRA_CODE)
        intent?.getStringExtra(EXTRA_PORTAL)?.let { p ->
            if (Regex("^http://127\\.0\\.0\\.1:\\d{2,5}$").matches(p))
                getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_PORTAL, p).apply()
        }
        Thread({ runBridge(code) }, "bridge-start").start()
        return START_STICKY
    }

    /** Swiped away from recent apps: some phones (Xiaomi / Redmi) end the whole app - come back in a few seconds. */
    override fun onTaskRemoved(rootIntent: Intent?) {
        if (isOn(this)) {
            try {
                val pi = PendingIntent.getForegroundService(this, 1, Intent(this, BridgeService::class.java),
                    PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
                getSystemService(AlarmManager::class.java)?.set(AlarmManager.ELAPSED_REALTIME_WAKEUP,
                    SystemClock.elapsedRealtime() + 5_000, pi)
            } catch (e: Exception) { Log.w(TAG, "restart alarm", e) }
        }
        super.onTaskRemoved(rootIntent)
    }

    /** Tell the bridge (Python) about the Wi-Fi: it binds camera traffic to it and reports the state. */
    private fun pushWifi() {
        val m = mod ?: return
        try {
            val j = LanNet.json(this)
            m.callAttr("set_wifi", j.toString())
            val key = j.optString("state") + "|" + j.optString("camera_ssid")
            if (key != lastWifi) {
                lastWifi = key
                main.post { wifiAlert(j.optString("state"), j.optString("camera_ssid")) }
            }
        } catch (e: Exception) { Log.w(TAG, "wifi state", e) }
    }

    /** A notification that asks for action when the phone left the camera Wi-Fi (gone again when it is back). */
    private fun wifiAlert(state: String, cameraSsid: String) {
        val nm = getSystemService(NotificationManager::class.java)
        if (state == "ok") { if (alerted) nm.cancel(ALERT_ID); alerted = false; return }
        if (!isOn(this) || (cameras == 0 && cameraSsid.isBlank())) return       // no cameras yet: nothing to warn about
        if (nm.getNotificationChannel(ALERT_CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(ALERT_CHANNEL, "Needs attention", NotificationManager.IMPORTANCE_DEFAULT))
        }
        val where = if (cameraSsid.isNotBlank()) "“$cameraSsid”" else "the camera Wi-Fi"
        val title = if (state == "off") "Wi-Fi is off - cameras paused" else "Phone left the camera Wi-Fi"
        val text = if (state == "off") "Turn on Wi-Fi and connect to $where." else "Reconnect to $where to keep the cameras on."
        val wifiPi = PendingIntent.getActivity(this, 2, openWifiIntent().addFlags(Intent.FLAG_ACTIVITY_NEW_TASK), PendingIntent.FLAG_IMMUTABLE)
        nm.notify(ALERT_ID, Notification.Builder(this, ALERT_CHANNEL)
            .setSmallIcon(android.R.drawable.stat_sys_warning)
            .setContentTitle(title).setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(wifiPi).setAutoCancel(true)
            .addAction(Notification.Action.Builder(null, "Open Wi-Fi settings", wifiPi).build())
            .build())
        alerted = true
    }

    private fun runBridge(code: String?) {
        try {
            if (!Python.isStarted()) Python.start(AndroidPlatform(this))
            val mod = Python.getInstance().getModule("cctvbridge.android")
            val home = File(filesDir, "bridge").apply { mkdirs() }.absolutePath
            val ffmpeg = File(applicationInfo.nativeLibraryDir, "libffmpeg.so").let { if (it.canExecute()) it.absolutePath else "" }
            val name = Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME)?.takeIf { it.isNotBlank() }
                ?: "${Build.MANUFACTURER} ${Build.MODEL}"
            // "Android 17 (samsung SM-S948B)": the portal shows it as "Android 17 · Samsung Galaxy S26 Ultra"
            val model = if (Build.MODEL.startsWith(Build.MANUFACTURER, ignoreCase = true)) Build.MODEL
                        else "${Build.MANUFACTURER} ${Build.MODEL}"
            val portal = getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_PORTAL, null) ?: BuildConfig.PORTAL_URL
            mod.callAttr("start", home, portal, "Android ${Build.VERSION.RELEASE} ($model)".take(60),
                name, ffmpeg, wifiAddresses(), code ?: "", "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})")
            lastError = ""
            this.mod = mod
            pushWifi()
            watch(mod)
        } catch (e: Exception) {
            lastError = e.message ?: e.toString()
            Log.e(TAG, "bridge did not start", e)
            main.post { startInForeground("Problem: ${lastError.take(80)}") }
        }
    }

    /** Keep the notification text current and the Wi-Fi address known to the scan. */
    private fun watch(mod: com.chaquo.python.PyObject) {
        if (watching) return
        watching = true
        Thread({
            while (isOn(this)) {
                try {
                    mod.callAttr("set_lan_ips", wifiAddresses())
                    pushWifi()
                    val s = JSONObject(mod.callAttr("status").toString())
                    cameras = s.optInt("cameras")
                    val wifiState = LanNet.state(this)
                    if (wifiState == "ok" && s.optInt("cameras_ok") > 0) LanNet.rememberCameraWifi(this)
                    val text = when {
                        wifiState != "ok" -> s.optString("message").take(90)
                        !s.optBoolean("paired") -> "Waiting to be added in the portal"
                        else -> "${s.optString("site")}: ${s.optInt("cameras")} camera(s) · ${s.optString("message").take(60)}"
                    }
                    main.post { startInForeground(text) }
                    Updater.check(this)                       // at start, then every 3 hours
                    main.post { updateNote() }
                } catch (e: Exception) { Log.w(TAG, "status", e) }
                Thread.sleep(15_000)
            }
            watching = false
        }, "bridge-watch").apply { isDaemon = true }.start()
    }

    /** "192.168.1.23/24/wifi,10.71.4.9/30/mobile": the phone's addresses with their network size and kind, so the
     *  scan knows what to look at (Wi-Fi / Ethernet) and can say why nothing was found (only mobile data). */
    private fun wifiAddresses(): String {
        val cm = getSystemService(ConnectivityManager::class.java) ?: return ""
        val out = mutableListOf<String>()
        for (n in cm.allNetworks) {
            val caps = cm.getNetworkCapabilities(n) ?: continue
            val kind = when {
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "mobile"
                else -> continue
            }
            val lp: LinkProperties = cm.getLinkProperties(n) ?: continue
            lp.linkAddresses.filter { it.address is Inet4Address }.forEach {
                val ip = it.address.hostAddress ?: ""
                if (ip.isNotBlank()) out += "$ip/${it.prefixLength}/$kind"
            }
        }
        return out.joinToString(",")
    }

    @Suppress("DEPRECATION")
    private fun holdLocks() {
        if (wake == null) wake = (getSystemService(POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "cctv:bridge").apply { setReferenceCounted(false); acquire() }
        val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
        if (wifi == null) wifi = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "cctv:bridge").apply { setReferenceCounted(false); acquire() }
        if (multicast == null) multicast = wm.createMulticastLock("cctv:onvif").apply { setReferenceCounted(false); acquire() }   // ONVIF discovery
    }

    private fun startInForeground(text: String) {
        val nm = getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, "Camera bridge", NotificationManager.IMPORTANCE_LOW))
        }
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java)
            .setData(android.net.Uri.parse(BuildConfig.PORTAL_URL.trimEnd('/') + "/#/cameras")), PendingIntent.FLAG_IMMUTABLE)
        val n: Notification = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.presence_video_online)
            .setContentTitle("CCTV bridge is on")
            .setContentText(text)
            .setContentIntent(open)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= 34) startForeground(NOTE_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        else startForeground(NOTE_ID, n)
    }

    @Volatile private var noteKey = ""

    /** "Update available / ready - tap to install": stays (ongoing) until the new version is installed; tapping it
     *  opens the app, which installs the downloaded + checked file (Android asks for one tap). */
    private fun updateNote() {
        val nm = getSystemService(NotificationManager::class.java)
        if (!Updater.available()) {
            if (noteKey.isNotEmpty()) { nm.cancel(UPDATE_ID); noteKey = "" }
            return
        }
        val i = Updater.info()
        val st = i.optString("state")
        if (st == "checking" || st == "downloading" || st == "installing") return
        val key = "${i.optInt("code")}|$st|${Updater.required()}"
        if (key == noteKey) return
        noteKey = key
        if (nm.getNotificationChannel(ALERT_CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(ALERT_CHANNEL, "Needs attention", NotificationManager.IMPORTANCE_DEFAULT))
        }
        val open = PendingIntent.getActivity(this, 3, Intent(this, MainActivity::class.java).setAction(Updater.ACTION_INSTALL),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val v = i.optString("version")
        val title = when {
            Updater.required() -> "CCTV app update required"
            st == "ready" -> "CCTV update ready - tap to install"
            else -> "CCTV app update available"
        }
        val text = if (st == "ready") "Version $v is downloaded and checked. Tap, then Install - your cameras stay connected."
                   else "Tap to update to $v - your cameras stay connected."
        nm.notify(UPDATE_ID, Notification.Builder(this, ALERT_CHANNEL)
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setContentTitle(title).setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(open).setOngoing(true).setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, "Install", open).build())
            .build())
    }

    override fun onDestroy() {
        running = false
        LanNet.stop()
        try { if (Python.isStarted()) Python.getInstance().getModule("cctvbridge.android").callAttr("stop") } catch (_: Exception) {}
        wake?.let { if (it.isHeld) it.release() }
        wifi?.let { if (it.isHeld) it.release() }
        multicast?.let { if (it.isHeld) it.release() }
        super.onDestroy()
    }
}


/** JobScheduler watchdog: the bridge is switched on but not running (killed by a battery saver) -> start it. */
class BridgeWatchdog : JobService() {
    override fun onStartJob(params: JobParameters?): Boolean {
        if (BridgeService.isOn(this) && !BridgeService.running) {
            Log.i("CCTVBridge", "watchdog: starting the bridge again")
            BridgeService.start(this, null)
        }
        return false
    }

    override fun onStopJob(params: JobParameters?): Boolean = true
}
