package ai.welovegoogle.cctv

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.app.DownloadManager
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.os.Build
import android.os.Environment
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import org.json.JSONObject

/**
 * CCTV portal app: the portal in a full-screen web view (live view, alerts, search, bridges, TV mode) plus the phone
 * camera for the portal's "Share camera" page. Only the portal's own address is opened inside the app; every other
 * link opens in the normal browser. The camera is given only to the portal, after Android's own permission prompt.
 */
class MainActivity : ComponentActivity() {
    private lateinit var web: WebView
    private lateinit var root: FrameLayout
    private val portal: Uri = Uri.parse(BuildConfig.PORTAL_URL)
    private var pendingPermission: PermissionRequest? = null
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private var fullscreen: View? = null
    @Volatile private var currentUrl: String = ""
    @Volatile private var lastPortalLoad = false     // the last finished main-frame page was the portal
    @Volatile private var offline = false            // the "No connection" page is shown (not the portal)

    /** The page calling the JS interface is the portal (not the offline page, not another site). */
    private fun fromPortal(): Boolean {
        if (offline) return false
        val u = currentUrl
        if (u.isBlank() || u == "about:blank") return lastPortalLoad
        return isPortal(Uri.parse(u))
    }

    private val codeRe = Regex("^[0-9A-Za-z-]{6,12}$")

    private val askNotify = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    /** For the portal's "Connect cameras" / "Install a bridge -> This Android phone": switch the bridge on with the
     *  6-digit code, say what app this is, and a native "Pair with code" box. */
    inner class AppBridge {
        @JavascriptInterface
        fun bridgeStart(code: String): String {
            if (!fromPortal()) return "refused"
            if (!codeRe.matches(code)) return "bad code"
            runOnUiThread { askPermissionsNow(); BridgeService.start(this@MainActivity, code) }
            return "ok"
        }

        /** What app / phone this is (no secrets): the portal tells old apps from new ones with it. */
        @JavascriptInterface
        fun appInfo(): String = JSONObject()
            .put("app_version", BuildConfig.VERSION_NAME)
            .put("app_code", BuildConfig.VERSION_CODE)
            .put("bridge_version", BuildConfig.BRIDGE_VERSION)
            .put("device_name", deviceName())
            .put("model", Build.MODEL)
            .put("manufacturer", Build.MANUFACTURER)
            .put("android", Build.VERSION.RELEASE)
            .toString()

        /** Native "Pair with code" box (the code the portal shows); OK starts the bridge with it. */
        @JavascriptInterface
        fun pairWithCode(prefill: String?): String {
            if (!fromPortal()) return "refused"
            val pre = prefill?.takeIf { codeRe.matches(it) } ?: ""
            runOnUiThread { showPairDialog(pre) }
            return "ok"
        }

        /** Notifications + no battery restrictions (asked when the person taps "Use this phone"). */
        @JavascriptInterface
        fun askPermissions(): String {
            if (!fromPortal()) return "refused"
            runOnUiThread { askPermissionsNow() }
            return "ok"
        }

        @JavascriptInterface
        fun bridgeStatus(): String = if (fromPortal()) BridgeService.status(this@MainActivity) else "{}"

        @JavascriptInterface
        fun bridgeStop(): String {
            if (!fromPortal()) return "refused"
            runOnUiThread { BridgeService.stop(this@MainActivity) }
            return "ok"
        }
    }

    private fun deviceName(): String =
        Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME)?.takeIf { it.isNotBlank() }
            ?: "${Build.MANUFACTURER} ${Build.MODEL}"

    private fun versionText() = "App ${BuildConfig.VERSION_NAME} · bridge ${BuildConfig.BRIDGE_VERSION}"

    private fun askPermissionsNow() {
        if (Build.VERSION.SDK_INT >= 33 && ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED) askNotify.launch(Manifest.permission.POST_NOTIFICATIONS)
        askBatteryExemption()
    }

    /** "Pair with code": type the 6-digit code from the portal; the bridge on this phone starts with it. */
    private fun showPairDialog(prefill: String) {
        val pad = (20 * resources.displayMetrics.density).toInt()
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(pad, pad / 2, pad, 0) }
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER
            hint = "123456"
            textSize = 28f
            letterSpacing = 0.2f
            setText(prefill)
            setSelection(text.length)
        }
        box.addView(TextView(this).apply { text = "Type the 6-digit code shown in the portal. Keep this phone on the Wi-Fi of the cameras and on the charger." })
        box.addView(input)
        box.addView(TextView(this).apply { text = versionText(); textSize = 12f; alpha = 0.7f; setPadding(0, pad / 2, 0, 0) })
        AlertDialog.Builder(this)
            .setTitle("Pair with code")
            .setView(box)
            .setPositiveButton("Pair") { _, _ ->
                val code = input.text.toString().trim()
                if (!codeRe.matches(code)) {
                    Toast.makeText(this, "That is not a pairing code (6 digits)", Toast.LENGTH_LONG).show()
                } else {
                    askPermissionsNow()
                    BridgeService.start(this, code)
                    Toast.makeText(this, "Starting the camera bridge…", Toast.LENGTH_SHORT).show()
                    // tell the page (the code is only digits / letters / '-', checked above)
                    web.evaluateJavascript("window.dispatchEvent(new CustomEvent('cctvapp:pair',{detail:{code:'$code'}}))", null)
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    @SuppressLint("BatteryLife")
    private fun askBatteryExemption() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) return
        try {
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
        } catch (_: ActivityNotFoundException) { }
    }

    private val askCamera = registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        val req = pendingPermission ?: return@registerForActivityResult
        pendingPermission = null
        if (ok) req.grant(req.resources) else req.deny()
    }

    private val pickFiles = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        val uris = if (res.resultCode == Activity.RESULT_OK) {
            val d = res.data
            when {
                d?.clipData != null -> Array(d.clipData!!.itemCount) { d.clipData!!.getItemAt(it).uri }
                d?.data != null -> arrayOf(d.data!!)
                else -> null
            }
        } else null
        fileCallback?.onReceiveValue(uris)
        fileCallback = null
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        root = FrameLayout(this)
        web = WebView(this)
        web.setBackgroundColor(Color.parseColor("#0f1419"))
        root.addView(web, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        setContentView(root)

        CookieManager.getInstance().setAcceptCookie(true)
        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
            allowContentAccess = false
            userAgentString = "$userAgentString CCTVPortalApp/${BuildConfig.VERSION_NAME}"
        }

        web.addJavascriptInterface(AppBridge(), "CCTVApp")
        if (BridgeService.isOn(this)) BridgeService.start(this, null)      // keep the phone's bridge running

        web.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                currentUrl = url ?: ""
                if (isPortal(Uri.parse(currentUrl))) offline = false
            }

            override fun onPageFinished(view: WebView, url: String?) {
                if (offline || url == null) return
                currentUrl = url
                lastPortalLoad = isPortal(Uri.parse(url))
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) {
                if (!offline) currentUrl = url ?: currentUrl          // hash routes (#/cameras ...) after login
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val u = request.url
                if (isPortal(u)) { if (request.isForMainFrame) { offline = false; currentUrl = u.toString() }; return false }
                openOutside(u)
                return true
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) showOffline(error.description?.toString() ?: "")
            }
        }

        web.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest) {
                runOnUiThread {
                    val wantsCamera = request.resources.contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE)
                    if (!isPortal(request.origin) || !wantsCamera) { request.deny(); return@runOnUiThread }
                    if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                        request.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE))
                    } else {
                        pendingPermission = request
                        askCamera.launch(Manifest.permission.CAMERA)
                    }
                }
            }

            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = callback
                return try {
                    pickFiles.launch(params.createIntent().putExtra(Intent.EXTRA_ALLOW_MULTIPLE,
                        params.mode == FileChooserParams.MODE_OPEN_MULTIPLE))
                    true
                } catch (e: ActivityNotFoundException) {
                    fileCallback = null
                    false
                }
            }

            override fun onShowCustomView(view: View, callback: CustomViewCallback) {   // full-screen video
                fullscreen = view
                root.addView(view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
                web.visibility = View.GONE
            }

            override fun onHideCustomView() {
                fullscreen?.let { root.removeView(it) }
                fullscreen = null
                web.visibility = View.VISIBLE
            }
        }

        web.setDownloadListener { url, userAgent, disposition, mime, _ ->
            val u = Uri.parse(url)
            if (!isPortal(u)) { openOutside(u); return@setDownloadListener }
            val name = URLUtil.guessFileName(url, disposition, mime)
            val req = DownloadManager.Request(u)
                .addRequestHeader("Cookie", CookieManager.getInstance().getCookie(url) ?: "")
                .addRequestHeader("User-Agent", userAgent)
                .setMimeType(mime)
                .setTitle(name)
                .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
            (getSystemService(DOWNLOAD_SERVICE) as DownloadManager).enqueue(req)
            Toast.makeText(this, "Downloading $name", Toast.LENGTH_SHORT).show()
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    fullscreen != null -> web.webChromeClient?.onHideCustomView()
                    web.canGoBack() -> web.goBack()
                    else -> finish()
                }
            }
        })

        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)   // live view / TV mode / Share camera
        if (savedInstanceState != null) web.restoreState(savedInstanceState) else web.loadUrl(startUrl())
    }

    /** TV boxes start in TV mode (#/tv); phones open the dashboard. */
    private fun startUrl(): String {
        val tv = packageManager.hasSystemFeature(PackageManager.FEATURE_LEANBACK)
        return BuildConfig.PORTAL_URL.trimEnd('/') + if (tv) "/#/tv" else "/"
    }

    private fun isPortal(u: Uri?): Boolean =
        u != null && u.scheme == "https" && u.host.equals(portal.host, ignoreCase = true) &&
            (u.port == -1 || u.port == 443)

    private fun openOutside(u: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, u))
        } catch (e: ActivityNotFoundException) {
            Toast.makeText(this, "No app can open this link", Toast.LENGTH_SHORT).show()
        }
    }

    private fun showOffline(reason: String) {
        offline = true
        lastPortalLoad = false
        val safe = reason.replace(Regex("[<>&\"']"), "")
        val html = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
            <body style="margin:0;background:#0f1419;color:#e6eaee;font:16px system-ui;display:grid;place-items:center;height:100vh;text-align:center">
            <div style="padding:24px"><h2 style="margin:0 0 8px">No connection</h2>
            <p style="color:#9aa6b2;margin:0 0 20px">The CCTV portal could not be reached. Check the internet connection.<br><small>$safe</small><br><small>${versionText()}</small></p>
            <a href="${BuildConfig.PORTAL_URL}" style="background:#f5b83d;color:#1a1300;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:600">Try again</a></div></body>"""
        // no base address: this page is not the portal (the bridge buttons do not work on it); the link is absolute
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }

    override fun onPause() {
        super.onPause()
        CookieManager.getInstance().flush()
    }

    override fun onDestroy() {
        web.destroy()
        super.onDestroy()
    }
}
