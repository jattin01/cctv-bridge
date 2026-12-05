package ai.welovegoogle.cctv

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** After a restart: start the camera bridge again if it was switched on. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action in setOf(Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED) && BridgeService.isOn(context)) {
            BridgeService.start(context, null)
        }
    }
}
