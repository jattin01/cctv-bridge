package ai.welovegoogle.cctv

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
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
import android.widget.FrameLayout
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat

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

    private val askNotify = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    /** For the portal's "Install a bridge -> This Android phone": switch the bridge on with the 6-digit code. */
    inner class AppBridge {
        private fun fromPortal() = isPortal(Uri.parse(currentUrl))

        @JavascriptInterface
        fun bridgeStart(code: String): String {
            if (!fromPortal()) return "refused"
            if (!Regex("^[0-9A-Za-z-]{6,12}$").matches(code)) return "bad code"
            runOnUiThread {
                if (Build.VERSION.SDK_INT >= 33) askNotify.launch(Manifest.permission.POST_NOTIFICATIONS)
                askBatteryExemption()
                BridgeService.start(this@MainActivity, code)
            }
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
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) {
                currentUrl = url ?: currentUrl
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val u = request.url
                if (isPortal(u)) return false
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
        val safe = reason.replace(Regex("[<>&\"']"), "")
        val html = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
            <body style="margin:0;background:#0f1419;color:#e6eaee;font:16px system-ui;display:grid;place-items:center;height:100vh;text-align:center">
            <div style="padding:24px"><h2 style="margin:0 0 8px">No connection</h2>
            <p style="color:#9aa6b2;margin:0 0 20px">The CCTV portal could not be reached. Check the internet connection.<br><small>$safe</small></p>
            <a href="${BuildConfig.PORTAL_URL}" style="background:#f5b83d;color:#1a1300;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:600">Try again</a></div></body>"""
        web.loadDataWithBaseURL(BuildConfig.PORTAL_URL, html, "text/html", "utf-8", null)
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
