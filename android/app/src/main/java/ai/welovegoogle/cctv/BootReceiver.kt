package ai.welovegoogle.cctv

import android.app.NotificationManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** After a restart of the phone or an app update: start the camera bridge again if it was switched on (its pairing
 *  is kept in the app's own storage, so no code is needed again). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action !in setOf(Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED,
                "android.intent.action.QUICKBOOT_POWERON", "com.htc.intent.action.QUICKBOOT_POWERON")) return
        if (action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            context.getSystemService(NotificationManager::class.java)?.cancel(BridgeService.UPDATE_ID)
        }
        if (BridgeService.isOn(context)) BridgeService.start(context, null)
    }
}
