package ai.welovegoogle.cctv

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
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
        const val EXTRA_CODE = "code"
        private const val PREFS = "bridge"
        private const val KEY_ON = "on"

        fun isOn(ctx: Context) = ctx.getSharedPreferences(PREFS, MODE_PRIVATE).getBoolean(KEY_ON, false)

        fun start(ctx: Context, code: String?) {
            ctx.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_ON, true).apply()
            val i = Intent(ctx, BridgeService::class.java)
            if (!code.isNullOrBlank()) i.putExtra(EXTRA_CODE, code)
            ctx.startForegroundService(i)
        }

        fun stop(ctx: Context) {
            ctx.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_ON, false).apply()
            ctx.stopService(Intent(ctx, BridgeService::class.java))
        }

        /** JSON from the bridge, or {"running":false}. */
        fun status(ctx: Context): String = try {
            if (!Python.isStarted()) JSONObject().put("running", false).put("on", isOn(ctx)).toString()
            else JSONObject(Python.getInstance().getModule("cctvbridge.android").callAttr("status").toString())
                .put("on", isOn(ctx)).toString()
        } catch (e: Exception) {
            JSONObject().put("running", false).put("error", e.message ?: "").toString()
        }
    }

    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null
    private var multicast: WifiManager.MulticastLock? = null
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var lastError = ""
    @Volatile private var watching = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startInForeground("Starting…")
        holdLocks()
        val code = intent?.getStringExtra(EXTRA_CODE)
        Thread({ runBridge(code) }, "bridge-start").start()
        return START_STICKY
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
            mod.callAttr("start", home, BuildConfig.PORTAL_URL, "Android ${Build.VERSION.RELEASE} ($model)".take(60),
                name, ffmpeg, wifiAddresses(), code ?: "")
            lastError = ""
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
                    val s = JSONObject(mod.callAttr("status").toString())
                    val text = when {
                        !s.optBoolean("paired") -> "Waiting to be added in the portal"
                        else -> "${s.optString("site")}: ${s.optInt("cameras")} camera(s) · ${s.optString("message").take(60)}"
                    }
                    main.post { startInForeground(text) }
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

    override fun onDestroy() {
        try { if (Python.isStarted()) Python.getInstance().getModule("cctvbridge.android").callAttr("stop") } catch (_: Exception) {}
        wake?.let { if (it.isHeld) it.release() }
        wifi?.let { if (it.isHeld) it.release() }
        multicast?.let { if (it.isHeld) it.release() }
        super.onDestroy()
    }
}
