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
 * Updates without the Play Store, from the portal's permanent links (app 1.0.18+):
 *   <portal>/bridge/latest.json  {"version_code": 18, "version_name": "1.0.18", "bridge_version": "2.5.0",
 *     "url": "<portal>/bridge/android/CCTV-Android-1.0.18.apk", "sha256": "<apk>", "size": 64000000,
 *     "min_supported_code": 0, "changelog": "..."}
 * Checked when the app / bridge starts and then every 3 hours. A newer version is downloaded in the background,
 * its SHA-256 checked, and kept ready; a notification "Update ready - tap to install" stays until it is installed.
 * The APK is installed only when its SHA-256 matches, its package is ours, its version is newer and it is signed with
 * the SAME certificate as this app (Android checks that too). Android then asks the person (one tap) - a silent
 * install needs the Play Store or device-owner mode. The app restarts and MY_PACKAGE_REPLACED starts the bridge again
 * with its saved pairing.
 */
object Updater {
    private const val TAG = "CCTVUpdate"
    private const val PREFS = "update"
    const val CHECK_EVERY_MS = 3 * 3600_000L
    const val ACTION_INSTALL = "ai.welovegoogle.cctv.INSTALL_UPDATE"

    @Volatile var state = "idle"            // idle | checking | downloading | ready | installing | error
        private set
    @Volatile var progress = 0
        private set
    @Volatile var error: String? = null
        private set
    @Volatile private var latest: JSONObject? = null
    @Volatile private var ready: File? = null
    @Volatile private var lastCheck = 0L
    @Volatile var listener: (() -> Unit)? = null

    /** The portal (the test mock portal on 127.0.0.1 when the emulator test set one, like the bridge service). */
    fun portal(ctx: Context): String =
        ctx.getSharedPreferences("bridge", Context.MODE_PRIVATE).getString("portal_override", null)
            ?.takeIf { UpdateRules.TEST_PORTAL.matches(it) } ?: BuildConfig.PORTAL_URL.trimEnd('/')

    fun available(): Boolean = UpdateRules.newer(latest, BuildConfig.VERSION_CODE)
    fun required(): Boolean = UpdateRules.required(latest, BuildConfig.VERSION_CODE)
    fun latestCode(): Int = latest?.optInt("version_code") ?: 0

    fun info(): JSONObject = JSONObject()
        .put("available", available())
        .put("version", latest?.optString("version_name")?.takeIf { available() } ?: JSONObject.NULL)
        .put("code", if (available()) latest!!.optInt("version_code") else JSONObject.NULL)
        .put("required", required())
        .put("changelog", latest?.optString("changelog")?.takeIf { available() && it.isNotBlank() } ?: JSONObject.NULL)
        .put("state", state).put("progress", progress)
        .put("error", error ?: JSONObject.NULL)
        .put("current", BuildConfig.VERSION_NAME)

    private fun changed() { listener?.invoke() }

    /** Look for a newer app (at most every 3 hours unless forced); a newer one is downloaded + checked in the
     *  background so it is ready to install. Runs on its own thread. */
    fun check(ctx: Context, force: Boolean = false) {
        if (state in setOf("checking", "downloading", "installing")) return
        if (!force && System.currentTimeMillis() - lastCheck < CHECK_EVERY_MS && lastCheck > 0) return
        lastCheck = System.currentTimeMillis()
        val app = ctx.applicationContext
        Thread({
            val before = state
            state = "checking"; changed()
            try {
                val doc = JSONObject(httpText(portal(app) + "/bridge/latest.json"))
                latest = doc
                app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                    .putInt("seen_code", doc.optInt("version_code")).apply()
                error = null
                if (UpdateRules.newer(doc, BuildConfig.VERSION_CODE)) {
                    Log.i(TAG, "update available: ${doc.optString("version_name")} (code ${doc.optInt("version_code")}, this app ${BuildConfig.VERSION_CODE})")
                    val r = ready
                    state = if (before == "ready" && r != null && r.name == "CCTV-${doc.optInt("version_code")}.apk" && r.isFile) "ready" else "idle"
                    if (state != "ready") fetch(app, doc)
                } else {
                    Log.i(TAG, "up to date (code ${BuildConfig.VERSION_CODE}, newest ${doc.optInt("version_code")})")
                    state = "idle"
                }
            } catch (e: Exception) {
                Log.w(TAG, "check: ${e.message}")
                state = "idle"                            // offline now: try again later, nothing to show
            }
            changed()
        }, "update-check").start()
    }

    /** Download + verify (no install): state "ready" with the file, or "error". Called on the checking thread. */
    private fun fetch(app: Context, doc: JSONObject) {
        try {
            state = "downloading"; progress = 0; error = null; changed()
            val url = doc.optString("url")
            if (!UpdateRules.urlAllowed(url, portal(app))) throw IllegalStateException("unexpected download address")
            val dir = File(app.cacheDir, "updates").apply { mkdirs(); listFiles()?.forEach { it.delete() } }
            val apk = File(dir, "CCTV-${doc.optInt("version_code")}.apk")
            download(url, apk, doc.optLong("size", 0))
            verify(app, apk, doc)
            Log.i(TAG, "update ${doc.optString("version_name")} downloaded, sha256 + signature ok - ready to install")
            ready = apk
            state = "ready"
        } catch (e: Exception) {
            Log.w(TAG, "update download failed: ${e.message}")
            error = e.message ?: "update failed"
            state = "error"
        }
        changed()
    }

    /** Install (the caller made sure installs from this app are allowed). Uses the ready file, else downloads first. */
    fun downloadAndInstall(ctx: Context) {
        val doc = latest ?: return
        if (!available() || state == "downloading" || state == "installing" || state == "checking") return
        val app = ctx.applicationContext
        Thread({
            try {
                var apk = ready
                if (state != "ready" || apk == null || !apk.isFile) {
                    fetch(app, doc)
                    apk = ready
                    if (state != "ready" || apk == null) return@Thread
                }
                verify(app, apk, doc)                    // again: the file sat in the cache
                state = "installing"; changed()
                install(app, apk)
            } catch (e: Exception) {
                Log.w(TAG, "update failed", e)
                error = e.message ?: "update failed"
                state = "error"; changed()
            }
        }, "update-install").start()
    }

    private fun conn(url: String, read: Int): HttpURLConnection =
        (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 20_000; readTimeout = read; instanceFollowRedirects = false   // our own portal: no redirects
            setRequestProperty("User-Agent", "CCTVPortalApp/${BuildConfig.VERSION_NAME}")
        }

    private fun httpText(url: String): String {
        val c = conn(url, 20_000)
        try {
            if (c.responseCode != 200) throw IllegalStateException("HTTP ${c.responseCode}")
            return c.inputStream.bufferedReader().use { it.readText().take(50_000) }
        } finally { c.disconnect() }
    }

    private fun download(url: String, to: File, size: Long) {
        val c = conn(url, 60_000)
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
        return UpdateRules.hex(md.digest())
    }

    private fun certs(info: PackageInfo?): Set<String> {
        if (info == null) return emptySet()
        @Suppress("DEPRECATION")
        val sigs = if (Build.VERSION.SDK_INT >= 28 && info.signingInfo != null) {
            val si = info.signingInfo!!
            if (si.hasMultipleSigners()) si.apkContentsSigners else si.signingCertificateHistory
        } else info.signatures
        return (sigs ?: emptyArray()).map { s -> UpdateRules.hex(MessageDigest.getInstance("SHA-256").digest(s.toByteArray())) }.toSet()
    }

    @Suppress("DEPRECATION")
    private fun flags() = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES

    /** This app's signing certificate(s), SHA-256 hex. */
    fun installedCerts(ctx: Context): Set<String> = certs(ctx.packageManager.getPackageInfo(ctx.packageName, flags()))

    private fun verify(ctx: Context, apk: File, doc: JSONObject) {
        if (!UpdateRules.shaOk(doc.optString("sha256"), sha256(apk))) throw IllegalStateException("the download is damaged - try again")
        Log.i(TAG, "sha256 ok")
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
            // Android 12+: no prompt only when this app installed the current version itself (after the first
            // in-app update); otherwise Android still asks once (one tap).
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
                state = if (ready?.isFile == true) "ready" else "error"   // cancelled: still ready for the next tap
                changed()
            }
        }
    }
}

/** The update decisions, without Android (unit-tested on the JVM: app/src/test). */
object UpdateRules {
    val TEST_PORTAL = Regex("^http://127\\.0\\.0\\.1:\\d{2,5}$")

    fun newer(doc: JSONObject?, current: Int): Boolean = (doc?.optInt("version_code") ?: 0) > current

    /** The server marked versions below min_supported_code as too old (the app then says "Update required"). */
    fun required(doc: JSONObject?, current: Int): Boolean =
        newer(doc, current) && current < (doc?.optInt("min_supported_code") ?: 0)

    /** Only APKs from the portal's own release folder (https, or the emulator test's 127.0.0.1 mock portal). */
    fun urlAllowed(url: String, portal: String): Boolean {
        val base = portal.trimEnd('/')
        if (!(base.startsWith("https://") || TEST_PORTAL.matches(base))) return false
        val rest = url.removePrefix("$base/bridge/android/")
        return url.startsWith("$base/bridge/android/") && Regex("^CCTV-Android-\\d+\\.\\d+\\.\\d+\\.apk$").matches(rest)
    }

    fun shaOk(want: String, got: String): Boolean = want.length == 64 && want.lowercase() == got.lowercase()

    fun hex(b: ByteArray): String = b.joinToString("") { "%02x".format(it) }
}

/** Android's installer reports here (needs the person's OK first, then success / failure). */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = Updater.installResult(context, intent)
}
