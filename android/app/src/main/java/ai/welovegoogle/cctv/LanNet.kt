package ai.welovegoogle.cctv

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.wifi.WifiInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.ParcelFileDescriptor
import android.util.Log
import org.json.JSONObject

/**
 * The camera Wi-Fi, kept and used even when Android prefers mobile data.
 *
 * Android sends new connections out of the *default* network. When it decides the Wi-Fi is poor (or has no
 * internet) mobile data becomes the default, every connection to the DVR (192.168.x.x) goes to the mobile network
 * and all cameras stop (8 Dec 13:34). So the bridge
 *  - asks for a Wi-Fi network (requestNetwork): Android keeps the Wi-Fi connected while we hold the request, even
 *    when it is not the default;
 *  - binds its LAN sockets to that Wi-Fi network ([bindFd], called from Python - see cctvbridge/netbind.py);
 *  - tells the person when the phone really left the camera Wi-Fi (notification, app, portal).
 * Android does not let an app switch Wi-Fi on or join a saved network without its password; the phone rejoins its
 * saved networks by itself, and we offer the Wi-Fi panel with one tap.
 */
object LanNet {
    private const val TAG = "CCTVLan"
    private const val PREFS = "lan"
    private const val KEY_CAMERA_SSID = "camera_ssid"

    @Volatile private var wifi: Network? = null
    @Volatile private var ssid: String = ""
    @Volatile private var started = false
    private var cm: ConnectivityManager? = null
    private var app: Context? = null
    private var onChange: (() -> Unit)? = null
    private var wifiCb: ConnectivityManager.NetworkCallback? = null
    private var defaultCb: ConnectivityManager.NetworkCallback? = null

    /** Python: bind this socket (fd) to the Wi-Fi network. False = no Wi-Fi now (the socket stays as it is). */
    @JvmStatic
    fun bindFd(fd: Int): Boolean {
        val n = wifi ?: return false
        return try {
            ParcelFileDescriptor.fromFd(fd).use { n.bindSocket(it.fileDescriptor) }   // the mark is on the socket
            true
        } catch (e: Exception) {
            Log.d(TAG, "bindSocket: ${e.message}")
            false
        }
    }

    /** Without the bridge running (the app only): read the networks directly. */
    fun ensure(ctx: Context) {
        if (app == null) app = ctx.applicationContext
        if (cm == null) cm = ctx.applicationContext.getSystemService(ConnectivityManager::class.java)
    }

    private fun wifiNow(): Network? = wifi ?: if (started) null else cm?.let { c ->
        c.allNetworks.firstOrNull { c.getNetworkCapabilities(it)?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true }
    }

    fun start(ctx: Context, changed: () -> Unit) {
        onChange = changed
        if (started) return
        started = true
        ensure(ctx)
        val c = cm ?: return
        val req = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)       // a camera-only Wi-Fi counts too
            .build()
        val cb = if (Build.VERSION.SDK_INT >= 31) object : ConnectivityManager.NetworkCallback(ConnectivityManager.NetworkCallback.FLAG_INCLUDE_LOCATION_INFO) {
            override fun onAvailable(network: Network) { wifi = network; changed() }
            override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                wifi = network
                (caps.transportInfo as? WifiInfo)?.let { ssid = clean(it.ssid) }
                changed()
            }
            override fun onLost(network: Network) { if (wifi == network) { wifi = null; ssid = "" }; changed() }
        } else object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) { wifi = network; ssid = legacySsid(); changed() }
            override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) { ssid = legacySsid(); changed() }
            override fun onLost(network: Network) { if (wifi == network) { wifi = null; ssid = "" }; changed() }
        }
        wifiCb = cb
        try {
            c.requestNetwork(req, cb)
        } catch (e: Exception) {
            Log.w(TAG, "requestNetwork", e)
        }
        try {
            val d = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) = changed()
                override fun onLost(network: Network) = changed()
                override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) = changed()
            }
            c.registerDefaultNetworkCallback(d)
            defaultCb = d
        } catch (e: Exception) {
            Log.w(TAG, "default callback", e)
        }
    }

    fun stop() {
        val c = cm ?: return
        for (cb in listOfNotNull(wifiCb, defaultCb)) { try { c.unregisterNetworkCallback(cb) } catch (_: Exception) {} }
        wifiCb = null
        defaultCb = null
        wifi = null
        started = false
    }

    @Suppress("DEPRECATION")
    private fun legacySsid(): String = try {
        val ctx = app ?: return ""
        clean((ctx.getSystemService(Context.WIFI_SERVICE) as WifiManager).connectionInfo?.ssid)
    } catch (_: Exception) { "" }

    private fun clean(s: String?): String {
        val t = (s ?: "").trim().removePrefix("\"").removeSuffix("\"")
        return if (t == "<unknown ssid>" || t == "0x") "" else t.take(64)
    }

    /** Which network Android uses by default: wifi | cellular | ethernet | other | none. */
    fun defaultKind(): String {
        val c = cm ?: return "none"
        val caps = c.activeNetwork?.let { c.getNetworkCapabilities(it) } ?: return "none"
        return when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
            else -> "other"
        }
    }

    fun cameraSsid(ctx: Context): String =
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(KEY_CAMERA_SSID, "") ?: ""

    /** The cameras work on this Wi-Fi: remember its name, to say which one to come back to. */
    fun rememberCameraWifi(ctx: Context) {
        val s = ssid
        if (s.isNotBlank() && wifi != null && s != cameraSsid(ctx)) {
            ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString(KEY_CAMERA_SSID, s).apply()
        }
    }

    fun hasWifiNamePermission(ctx: Context) =
        ctx.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED

    /** ok | left (mobile data / no Wi-Fi / another Wi-Fi) | off (Wi-Fi switched off). */
    fun state(ctx: Context): String {
        ensure(ctx)
        val def = defaultKind()
        if (def == "ethernet") return "ok"                         // TV box on a cable: the LAN is the cable
        val wm = ctx.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        if (!wm.isWifiEnabled) return "off"
        if (wifiNow() == null) return "left"
        val cam = cameraSsid(ctx)
        if (cam.isNotBlank() && ssid.isNotBlank() && cam != ssid) return "left"
        return "ok"
    }

    fun json(ctx: Context): JSONObject = JSONObject().also { ensure(ctx) }
        .put("wifi", wifiNow() != null)
        .put("default", defaultKind())
        .put("state", state(ctx))
        .put("ssid", ssid)
        .put("camera_ssid", cameraSsid(ctx))
}
