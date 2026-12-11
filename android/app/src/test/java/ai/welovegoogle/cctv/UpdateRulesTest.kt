package ai.welovegoogle.cctv

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** The update decisions of the in-app updater against a manifest like <portal>/bridge/latest.json. */
class UpdateRulesTest {
    private val portal = "https://cctv-agent.welovegoogle.ai"
    private fun manifest(code: Int, min: Int = 0) = JSONObject(
        """{"version_code": $code, "version_name": "1.0.$code", "bridge_version": "2.5.0",
           "url": "$portal/bridge/android/CCTV-Android-1.0.$code.apk",
           "sha256": "${"ab".repeat(32)}", "size": 64000000, "min_supported_code": $min, "changelog": "x"}""")

    @Test fun findsANewerVersion() {
        assertTrue(UpdateRules.newer(manifest(18), 16))
        assertFalse(UpdateRules.newer(manifest(16), 16))
        assertFalse(UpdateRules.newer(manifest(15), 16))
        assertFalse(UpdateRules.newer(null, 16))
    }

    @Test fun requiredOnlyBelowTheMinimum() {
        assertTrue(UpdateRules.required(manifest(18, min = 17), 16))
        assertFalse(UpdateRules.required(manifest(18, min = 16), 16))
        assertFalse(UpdateRules.required(manifest(18), 16))
    }

    @Test fun downloadsOnlyFromThePortalsReleaseFolder() {
        val m = manifest(18)
        assertTrue(UpdateRules.urlAllowed(m.getString("url"), portal))
        assertTrue(UpdateRules.urlAllowed("$portal/bridge/android/CCTV-Android-1.0.18.apk", "$portal/"))
        assertFalse(UpdateRules.urlAllowed("https://evil.example/bridge/android/CCTV-Android-1.0.18.apk", portal))
        assertFalse(UpdateRules.urlAllowed("$portal/bridge/android/../x.apk", portal))
        assertFalse(UpdateRules.urlAllowed("$portal/bridge/android/latest.apk?x=CCTV-Android-1.0.1.apk", portal))
        assertFalse(UpdateRules.urlAllowed("$portal.evil.example/bridge/android/CCTV-Android-1.0.18.apk", portal))
        assertFalse(UpdateRules.urlAllowed("http://cctv-agent.welovegoogle.ai/bridge/android/CCTV-Android-1.0.18.apk",
            "http://cctv-agent.welovegoogle.ai"))
        assertTrue(UpdateRules.urlAllowed("http://127.0.0.1:8765/bridge/android/CCTV-Android-1.0.18.apk", "http://127.0.0.1:8765"))
    }

    @Test fun shaMustMatchExactly() {
        assertTrue(UpdateRules.shaOk("AB".repeat(32), "ab".repeat(32)))
        assertFalse(UpdateRules.shaOk("ab".repeat(31), "ab".repeat(31)))
        assertFalse(UpdateRules.shaOk("ab".repeat(32), "cd".repeat(32)))
        assertEquals("00ff", UpdateRules.hex(byteArrayOf(0, -1)))
    }
}
