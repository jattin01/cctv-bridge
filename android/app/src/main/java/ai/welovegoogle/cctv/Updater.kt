package ai.welovegoogle.cctv

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/**
 * Updates without the Play Store. The release "latest" on GitHub has CCTV-Android.json:
 *   {"version_code": 14, "version_name": "1.0.14", "bridge_version": "2.3.0", "url": ".../CCTV-Android-1.0.14.apk",
 *    "sha256": "<apk>", "size": 64000000, "cert_sha256": "<signing certificate>"}
 * The APK is installed only when its SHA-256 matches, its package name is ours, its version is newer and it is signed
 * with the SAME certificate as the installed app (Android checks that too). Then Android's installer asks the person
 * (one tap), the app restarts and MY_PACKAGE_REPLACED starts the bridge again with its saved pairing.
 */
object Updater {
    private const val TAG = "CCTVUpdate"
    const val INFO_URL = "https://github.com/jattin01/cctv-bridge/releases/download/latest/CCTV-Android.json"
    private const val ALLOWED = "https://github.com/jattin01/cctv-bridge/releases/download/"
    private const val PREFS = "update"
    private const val CHECK_EVERY_MS = 6 * 3600_000L

    @Volatile var state = "idle"            // idle | checking | downloading | ready | installing | error
        private set
    @Volatile var progress = 0
        private set
    @Volatile var error: String? = null
        private set
    @Volatile private var latest: JSONObject? = null
    @Volatile private var lastCheck = 0L
    @Volatile var listener: (() -> Unit)? = null

    fun available(): Boolean = (latest?.optInt("version_code") ?: 0) > BuildConfig.VERSION_CODE

    fun info(): JSONObject = JSONObject()
        .put("available", available())
        .put("version", latest?.optString("version_name")?.takeIf { available() } ?: JSONObject.NULL)
        .put("code", if (available()) latest!!.optInt("version_code") else JSONObject.NULL)
        .put("state", state).put("progress", progress)
        .put("error", error ?: JSONObject.NULL)
        .put("current", BuildConfig.VERSION_NAME)

    private fun changed() { listener?.invoke() }

    /** Look for a newer app (at most every 6 hours unless forced). Runs on its own thread. */
    fun check(ctx: Context, force: Boolean = false) {
        if (state in setOf("checking", "downloading", "installing")) return
        if (!force && System.currentTimeMillis() - lastCheck < CHECK_EVERY_MS && lastCheck > 0) return
        lastCheck = System.currentTimeMillis()
        val app = ctx.applicationContext
        Thread({
            val before = state
            state = "checking"; changed()
            try {
                val doc = JSONObject(httpText(INFO_URL))
                latest = doc
                app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                    .putInt("seen_code", doc.optInt("version_code")).apply()
                state = if (before == "ready") "ready" else "idle"
                error = null
            } catch (e: Exception) {
                Log.w(TAG, "check: ${e.message}")
                state = "idle"                            // offline now: try again later, nothing to show
            }
            changed()
        }, "update-check").start()
    }

    /** Download + verify + hand to Android's installer. The caller made sure installs from this app are allowed. */
    fun downloadAndInstall(ctx: Context) {
        val doc = latest ?: return
        if (!available() || state == "downloading" || state == "installing") return
        val app = ctx.applicationContext
        Thread({
            try {
                state = "downloading"; progress = 0; error = null; changed()
                val url = doc.optString("url")
                if (!url.startsWith(ALLOWED)) throw IllegalStateException("unexpected download address")
                val dir = File(app.cacheDir, "updates").apply { mkdirs(); listFiles()?.forEach { it.delete() } }
                val apk = File(dir, "CCTV-${doc.optInt("version_code")}.apk")
                download(url, apk, doc.optLong("size", 0))
                verify(app, apk, doc)
                state = "installing"; changed()
                install(app, apk)
            } catch (e: Exception) {
                Log.w(TAG, "update failed", e)
                error = e.message ?: "update failed"
                state = "error"; changed()
            }
        }, "update-download").start()
    }

    private fun httpText(url: String): String {
        val c = (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 15_000; readTimeout = 20_000; instanceFollowRedirects = true
            setRequestProperty("User-Agent", "CCTVPortalApp/${BuildConfig.VERSION_NAME}")
        }
        try {
            if (c.responseCode != 200) throw IllegalStateException("HTTP ${c.responseCode}")
            return c.inputStream.bufferedReader().use { it.readText().take(20_000) }
        } finally { c.disconnect() }
    }

    private fun download(url: String, to: File, size: Long) {
        val c = (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 20_000; readTimeout = 60_000; instanceFollowRedirects = true
            setRequestProperty("User-Agent", "CCTVPortalApp/${BuildConfig.VERSION_NAME}")
        }
        try {
            if (c.responseCode != 200) throw IllegalStateException("download failed (HTTP ${c.responseCode})")
            val total = if (size > 0) size else c.contentLengthLong
            var n = 0L
            c.inputStream.use { inp ->
                to.outputStream().use { out ->
                    val buf = ByteArray(1 shl 16)
                    while (true) {
                        val r = inp.read(buf)
                        if (r < 0) break
                        out.write(buf, 0, r)
                        n += r
                        if (n > 300_000_000L) throw IllegalStateException("download too large")
                        if (total > 0) {
                            val p = (n * 100 / total).toInt().coerceIn(0, 100)
                            if (p != progress) { progress = p; changed() }
                        }
                    }
                }
            }
        } finally { c.disconnect() }
    }

    private fun sha256(f: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        f.inputStream().use { inp ->
            val buf = ByteArray(1 shl 16)
            while (true) { val r = inp.read(buf); if (r < 0) break; md.update(buf, 0, r) }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    private fun certs(info: PackageInfo?): Set<String> {
        if (info == null) return emptySet()
        @Suppress("DEPRECATION")
        val sigs = if (Build.VERSION.SDK_INT >= 28 && info.signingInfo != null) {
            val si = info.signingInfo!!
            if (si.hasMultipleSigners()) si.apkContentsSigners else si.signingCertificateHistory
        } else info.signatures
        return (sigs ?: emptyArray()).map { s ->
            MessageDigest.getInstance("SHA-256").digest(s.toByteArray()).joinToString("") { "%02x".format(it) }
        }.toSet()
    }

    @Suppress("DEPRECATION")
    private fun flags() = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES

    /** This app's signing certificate(s), SHA-256 hex. */
    fun installedCerts(ctx: Context): Set<String> = certs(ctx.packageManager.getPackageInfo(ctx.packageName, flags()))

    private fun verify(ctx: Context, apk: File, doc: JSONObject) {
        val want = doc.optString("sha256").lowercase()
        if (want.length != 64 || sha256(apk) != want) throw IllegalStateException("the download is damaged - try again")
        val pm = ctx.packageManager
        @Suppress("DEPRECATION")
        var arc = pm.getPackageArchiveInfo(apk.path, flags())
        if (arc != null && Build.VERSION.SDK_INT >= 28 && arc.signingInfo == null) {
            @Suppress("DEPRECATION")
            arc = pm.getPackageArchiveInfo(apk.path, PackageManager.GET_SIGNATURES) ?: arc
        }
        if (arc == null || arc.packageName != ctx.packageName) throw IllegalStateException("not a CCTV app file")
        @Suppress("DEPRECATION")
        val code = if (Build.VERSION.SDK_INT >= 28) arc.longVersionCode else arc.versionCode.toLong()
        if (code <= BuildConfig.VERSION_CODE) throw IllegalStateException("not newer than this app")
        val mine = installedCerts(ctx)
        val theirs = certs(arc)
        if (mine.isEmpty() || theirs.isEmpty() || mine.intersect(theirs).isEmpty()) {
            throw IllegalStateException("the new app is not signed like this one - not installed")
        }
    }

    private fun install(ctx: Context, apk: File) {
        val pi = ctx.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(ctx.packageName)
            setSize(apk.length())
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = pi.createSession(params)
        pi.openSession(id).use { s ->
            apk.inputStream().use { inp ->
                s.openWrite("base.apk", 0, apk.length()).use { out -> inp.copyTo(out, 1 shl 16); s.fsync(out) }
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val pending = PendingIntent.getBroadcast(ctx, id, Intent(ctx, UpdateReceiver::class.java), flags)
            s.commit(pending.intentSender)
        }
    }

    internal fun installResult(ctx: Context, intent: Intent) {
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm: Intent? = if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                                       else intent.getParcelableExtra(Intent.EXTRA_INTENT)
                confirm?.let { ctx.startActivity(it.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            }
            PackageInstaller.STATUS_SUCCESS -> { state = "idle"; changed() }
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "status $status"
                error = if (status == PackageInstaller.STATUS_FAILURE_ABORTED) "Update cancelled" else "Not installed: $msg"
                state = "error"; changed()
            }
        }
    }
}

/** Android's installer reports here (needs the person's OK first, then success / failure). */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = Updater.installResult(context, intent)
}
