package ai.welovegoogle.cctv

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView

/**
 * First launch: one screen with what the phone needs, one line each. Already granted items show a tick and are
 * never asked again. Only "no battery restrictions" is needed to go on (without it Android stops the bridge with
 * the screen off); after one "no" the person can still continue. Camera / microphone are asked only by "Share this
 * camera", installing updates only when updating.
 */
object Perms {
    private const val PREFS = "setup"

    fun isXiaomi() = Build.MANUFACTURER.lowercase() in setOf("xiaomi", "redmi", "poco")

    fun notifications(ctx: Context) = Build.VERSION.SDK_INT < 33 ||
        ctx.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    fun battery(ctx: Context) = (ctx.getSystemService(Context.POWER_SERVICE) as PowerManager).isIgnoringBatteryOptimizations(ctx.packageName)

    fun wifiName(ctx: Context) = LanNet.hasWifiNamePermission(ctx)

    fun autostartSeen(ctx: Context) = !isXiaomi() || prefs(ctx).getBoolean("autostart_seen", false)

    fun done(ctx: Context) = prefs(ctx).getBoolean("done", false)

    fun setDone(ctx: Context) = prefs(ctx).edit().putBoolean("done", true).apply()

    fun markAutostart(ctx: Context) = prefs(ctx).edit().putBoolean("autostart_seen", true).apply()

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun json(ctx: Context) = org.json.JSONObject()
        .put("notifications", notifications(ctx)).put("battery", battery(ctx))
        .put("wifi_name", wifiName(ctx)).put("autostart", autostartSeen(ctx)).put("xiaomi", isXiaomi())

    /** Xiaomi / Redmi / POCO: the Autostart list (MIUI / HyperOS), else this app's settings page. */
    fun openAutostart(a: Activity) {
        val tries = listOf(
            Intent().setComponent(ComponentName("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity")),
            Intent("miui.intent.action.OP_AUTO_START").addCategory(Intent.CATEGORY_DEFAULT),
            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${a.packageName}")))
        for (i in tries) {
            try { a.startActivity(i); return } catch (_: ActivityNotFoundException) {} catch (_: SecurityException) {}
        }
    }

    @SuppressLint("BatteryLife")
    fun askBattery(a: Activity): Boolean = try {
        a.startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${a.packageName}")))
        true
    } catch (_: ActivityNotFoundException) { false }
}

class PermissionScreen(
    private val a: Activity,
    private val askNotifications: () -> Unit,
    private val askWifiName: () -> Unit,
    private val onContinue: () -> Unit,
) {
    private val dp = a.resources.displayMetrics.density
    private fun px(v: Int) = (v * dp).toInt()
    private var batteryAsked = false
    private val list = LinearLayout(a).apply { orientation = LinearLayout.VERTICAL }
    private val go = Button(a)
    private val note = TextView(a)
    val view: View = build()

    private fun build(): View {
        val col = LinearLayout(a).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(px(22), px(40), px(22), px(28))
        }
        col.addView(TextView(a).apply {
            text = "Set up this phone"; textSize = 26f; setTextColor(Color.WHITE); typeface = Typeface.DEFAULT_BOLD
        })
        col.addView(TextView(a).apply {
            text = "Allow these once. Then this phone keeps your cameras connected, also with the screen off."
            textSize = 16f; setTextColor(Color.parseColor("#9aa6b2")); setPadding(0, px(8), 0, px(18))
        })
        col.addView(list)
        note.apply { textSize = 14f; setTextColor(Color.parseColor("#f5b83d")); setPadding(0, px(12), 0, 0); visibility = View.GONE }
        col.addView(note)
        go.apply {
            text = "Continue"; textSize = 18f; isAllCaps = false; setTextColor(Color.parseColor("#1a1300"))
            background = GradientDrawable().apply { cornerRadius = px(10).toFloat(); setColor(Color.parseColor("#f5b83d")) }
            setOnClickListener { Perms.setDone(a); onContinue() }
        }
        col.addView(go, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, px(56)).apply { topMargin = px(22) })
        col.addView(TextView(a).apply {
            text = "Camera and microphone are asked only when you share this phone's camera."
            textSize = 13f; setTextColor(Color.parseColor("#6b7785")); setPadding(0, px(14), 0, 0)
        })
        refresh()
        return ScrollView(a).apply { setBackgroundColor(Color.parseColor("#0f1419")); addView(col) }
    }

    /** Called again when the person comes back from a system screen. */
    fun refresh() {
        list.removeAllViews()
        if (Build.VERSION.SDK_INT >= 33) row("Notifications", "Shows that your cameras are connected.", Perms.notifications(a), "Allow") { askNotifications() }
        row("No battery limits", "Keeps the cameras on when the screen is off. Needed.", Perms.battery(a), "Allow") {
            batteryAsked = true
            if (!Perms.askBattery(a)) refresh()
        }
        row("Wi-Fi name", "So we can tell you which Wi-Fi to go back to. Optional.", Perms.wifiName(a), "Allow") { askWifiName() }
        if (Perms.isXiaomi()) row("Autostart", "Xiaomi: switch on CCTV in the list, then come back.", Perms.autostartSeen(a), "Open") {
            Perms.markAutostart(a); Perms.openAutostart(a)
        }
        val ok = Perms.battery(a)
        go.isEnabled = ok || batteryAsked
        go.alpha = if (go.isEnabled) 1f else 0.45f
        go.text = if (ok) "Continue" else if (batteryAsked) "Continue anyway" else "Continue"
        note.visibility = if (!ok && batteryAsked) View.VISIBLE else View.GONE
        note.text = "Without “No battery limits” the phone may stop the cameras when the screen turns off."
    }

    private fun row(title: String, line: String, done: Boolean, action: String, onTap: () -> Unit) {
        val r = LinearLayout(a).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            setPadding(px(14), px(12), px(12), px(12))
            background = GradientDrawable().apply {
                cornerRadius = px(10).toFloat(); setColor(Color.parseColor("#161d24"))
                setStroke(px(1), Color.parseColor(if (done) "#2e7d4f" else "#2a333d"))
            }
        }
        val texts = LinearLayout(a).apply { orientation = LinearLayout.VERTICAL }
        texts.addView(TextView(a).apply { text = title; textSize = 17f; setTextColor(Color.WHITE); typeface = Typeface.DEFAULT_BOLD })
        texts.addView(TextView(a).apply { text = line; textSize = 14f; setTextColor(Color.parseColor("#9aa6b2")) })
        r.addView(texts, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        if (done) {
            r.addView(TextView(a).apply { text = "✓"; textSize = 22f; setTextColor(Color.parseColor("#4cc38a")); setPadding(px(10), 0, px(6), 0) })
        } else {
            r.addView(Button(a).apply {
                text = action; isAllCaps = false; textSize = 15f; setTextColor(Color.parseColor("#1a1300"))
                background = GradientDrawable().apply { cornerRadius = px(8).toFloat(); setColor(Color.parseColor("#f5b83d")) }
                minWidth = px(84); minimumHeight = px(44)
                setOnClickListener { onTap() }
            }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, px(44)))
        }
        list.addView(r, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(10) })
    }
}
