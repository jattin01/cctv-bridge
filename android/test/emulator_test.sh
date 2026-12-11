#!/usr/bin/env bash
# Emulator smoke test of the Android app (run by .github/workflows/android.yml inside android-emulator-runner).
#   install the previous release -> install this build over it (same key, newer version) -> first-launch permission
#   screen -> bridge service pairs with a mock portal -> 3 test cameras (open / password / wrong password) ->
#   app update keeps the pairing and restarts the bridge -> reboot restarts it -> Wi-Fi off / on is reported and the
#   cameras come back.
# Needs: $NEW_APK, $PREV_APK (may be missing), mediamtx + ffmpeg + the mock portal started by start_test_env.sh.
set -uo pipefail
PKG=ai.welovegoogle.cctv
STATE=/tmp/mock-state.json
OUT=/tmp/emu-out; mkdir -p "$OUT"
pass=0; fail=0
ok()   { echo "PASS: $*"; pass=$((pass+1)); }
bad()  { echo "FAIL: $*"; echo "::error title=emulator::$*"; fail=$((fail+1)); }
st()   { python3 -c "import json,sys,time; d=json.load(open('$STATE')); print(eval(sys.argv[1]))" "$1" 2>/dev/null; }
# wait_for <seconds> <python expression on d that must be True>
wait_for() {
  local end=$((SECONDS+$1))
  while [ $SECONDS -lt $end ]; do
    [ "$(st "$2")" = "True" ] && return 0
    sleep 3
  done
  return 1
}
boot_wait() {
  adb wait-for-device
  for _ in $(seq 1 120); do [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ] && break; sleep 2; done
  sleep 5
}
setup_adb() {
  adb root >/dev/null 2>&1; sleep 3; adb wait-for-device
  adb reverse tcp:8765 tcp:8765 >/dev/null
}
cams_ok() {   # open + locked send pictures, wrong reports a login error
  echo "all(c['ok'] for c in d['last']['cameras'] if c['key'] in ('dev:1:1','dev:2:1')) and len(d['last']['cameras'])==3 and any(c['key']=='dev:3:1' and not c['ok'] and '401' in (c.get('error') or '') for c in d['last']['cameras'])"
}

boot_wait
setup_adb
adb shell settings put global package_verifier_enable 0 >/dev/null 2>&1

# 1. update over the previous release (same signing key, newer version code)
if [ -s "${PREV_APK:-}" ]; then
  adb install "$PREV_APK" >/dev/null && echo "previous release installed"
  if adb install -r "$NEW_APK" | tee "$OUT/install.txt" | grep -q Success; then ok "new APK installs over the previous release (same key)"; else bad "new APK does not install over the previous release: $(cat "$OUT/install.txt")"; fi
else
  echo "no previous release APK - fresh install only"
  adb install "$NEW_APK" | grep -q Success && ok "fresh install" || bad "install failed"
fi
adb shell dumpsys package $PKG | grep -E "versionName|versionCode" | head -2

# 2. first launch: the permission screen (one screen, one line each)
adb shell pm grant $PKG android.permission.POST_NOTIFICATIONS 2>/dev/null
adb shell am start -W -n $PKG/.MainActivity >/dev/null
sleep 8
adb shell uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; adb pull /sdcard/ui.xml "$OUT/ui1.xml" >/dev/null 2>&1
adb exec-out screencap -p > "$OUT/1-permissions.png"
if grep -q "Set up this phone" "$OUT/ui1.xml" && grep -q "No battery limits" "$OUT/ui1.xml"; then ok "permission screen shown on first launch"; else bad "permission screen missing"; fi
adb shell dumpsys deviceidle whitelist +$PKG >/dev/null
adb shell pm grant $PKG android.permission.ACCESS_FINE_LOCATION 2>/dev/null
adb shell pm grant $PKG android.permission.ACCESS_COARSE_LOCATION 2>/dev/null
adb shell am start -n $PKG/.MainActivity >/dev/null; sleep 3   # comes back: refresh shows ticks
adb shell uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; adb pull /sdcard/ui.xml "$OUT/ui2.xml" >/dev/null 2>&1
adb exec-out screencap -p > "$OUT/2-permissions-granted.png"
b=$(python3 - "$OUT/ui2.xml" <<'PY'
import re, sys
x = open(sys.argv[1]).read()
m = re.search(r'text="Continue"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', x)
print("" if not m else f"{(int(m[1])+int(m[3]))//2} {(int(m[2])+int(m[4]))//2}")
PY
)
if [ -n "$b" ]; then adb shell input tap $b; sleep 2; ok "Continue enabled after the needed permission"; else bad "Continue button not found / not enabled"; fi

# 3. the bridge service pairs (mock portal, code) and sends the test cameras
adb shell am start-foreground-service -n $PKG/.BridgeService --es code 123456 --es portal http://127.0.0.1:8765 >/dev/null
if wait_for 240 "d['pairs']==1 and d['heartbeats']>0"; then ok "bridge paired with the code and sends heartbeats"; else bad "no pairing / heartbeat"; fi
if wait_for 150 "$(cams_ok)"; then ok "open + password cameras send pictures; wrong password reported as a login error"; else bad "cameras not as expected: $(st "d['last'].get('cameras')")"; fi
st "d['frames']"
if wait_for 30 "d['last'].get('wifi_state')=='ok'"; then ok "Wi-Fi state reported (ok)"; else bad "Wi-Fi state not reported: $(st "d['last'].get('wifi_state')")"; fi
adb shell dumpsys activity services $PKG | grep -q "BridgeService" && ok "foreground service running" || bad "service not running"
adb shell dumpsys jobscheduler | grep -q "$PKG/.BridgeWatchdog" && ok "watchdog job scheduled" || bad "watchdog job missing"
if wait_for 30 "any(v.endswith('(${APP_CODE:-0})') for v in d['app_versions'])"; then ok "app version reported to the portal ($(st "d['app_versions']"))"; else bad "app version not reported: $(st "d['app_versions']")"; fi

# 3b. hi-res still from the main stream (bridge 2.5.0): a crop of the "open" camera, uploaded as multipart
curl -fsS -X POST http://127.0.0.1:8765/test/still -d '{"rid":"emu-still-01","track":"t1","deadline_ms":8000}' >/dev/null
if wait_for 60 "len(d['stills'])>=1"; then
  st "d['stills'][0]['meta']" > "$OUT/still1.json"
  if [ "$(st "d['stills'][0]['meta']['main_w']==640 and d['stills'][0]['pictures'][0]['sha_ok'] and d['stills'][0]['meta']['stills'][0]['track_ref']=='t1'")" = "True" ]; then
    ok "still: crop of the 640x360 main stream uploaded, sha256 matches (cold start $(st "d['stills'][0]['meta']['capture_delay_ms']") ms)"
  else bad "still metadata wrong: $(cat "$OUT/still1.json")"; fi
else bad "no still uploaded (results: $(st "d['still_results']"))"; fi
sleep 6
curl -fsS -X POST http://127.0.0.1:8765/test/still -d '{"rid":"emu-still-02","track":"t2","deadline_ms":1500}' >/dev/null
if wait_for 30 "len(d['stills'])>=2"; then ok "second still from the warm stream within the 1.5 s deadline (capture delay $(st "d['stills'][1]['meta']['capture_delay_ms']") ms)"
else bad "second still missing (results: $(st "d['still_results']"))"; fi

# 4. update (same APK again = package replaced): pairing kept, bridge back by itself, no new pairing
n0=$(st "len(d['started_at'])")
adb install -r "$NEW_APK" >/dev/null
if wait_for 240 "len(d['started_at'])>$n0 and d['pairs']==1 and time.time()-d['last']['t']<20"; then
  ok "after the update the bridge restarted by itself with its saved pairing (no new code)"
else bad "bridge did not come back after the update"; fi

# 4b. in-app update check (app 1.0.18+): the app reads <portal>/bridge/latest.json (here the mock portal, which
#     announces version ${APP_CODE}+1 with this APK as its file), downloads it and checks its SHA-256. The same APK is
#     then refused by the package check ("not newer than this app") - nothing is installed.
if wait_for 180 "d['manifest_gets']>0 and d['apk_gets']>0"; then ok "update check read /bridge/latest.json and downloaded the announced APK"
else bad "no update check against /bridge/latest.json (gets: $(st "d['manifest_gets']"), apk: $(st "d['apk_gets']"))"; fi
for _ in $(seq 1 30); do adb logcat -d -s CCTVUpdate > "$OUT/update.txt" 2>/dev/null; grep -q "not newer than this app\|ready to install" "$OUT/update.txt" && break; sleep 3; done
grep -q "update available: 1.0.$(( ${APP_CODE:-0} + 1 ))" "$OUT/update.txt" && ok "the app found the newer version 1.0.$(( ${APP_CODE:-0} + 1 ))" || bad "update not found: $(tail -5 "$OUT/update.txt")"
grep -q "sha256 ok" "$OUT/update.txt" && ok "downloaded APK SHA-256 checked" || bad "SHA-256 not checked: $(tail -5 "$OUT/update.txt")"
grep -q "not newer than this app" "$OUT/update.txt" && ok "an APK that is not really newer is refused (package check)" || bad "package check missing: $(tail -5 "$OUT/update.txt")"

# 5. reboot: BOOT_COMPLETED starts it again
n1=$(st "len(d['started_at'])")
adb reboot
boot_wait
setup_adb
if wait_for 240 "len(d['started_at'])>$n1 and d['pairs']==1"; then ok "bridge started again after a reboot"; else bad "bridge not started after reboot"; fi
if wait_for 120 "$(cams_ok)"; then ok "cameras back after the reboot"; else bad "cameras not back after the reboot"; fi

# 6. network loss and return
adb shell svc wifi disable
if wait_for 90 "d['last'].get('wifi_state') in ('off','left')"; then ok "Wi-Fi off reported ($(st "d['last'].get('wifi_state')"))"; else bad "Wi-Fi off not reported"; fi
adb exec-out screencap -p > "$OUT/3-wifi-off.png"
adb shell svc wifi enable
if wait_for 120 "d['last'].get('wifi_state')=='ok'"; then ok "Wi-Fi back reported"; else bad "Wi-Fi back not reported"; fi
if wait_for 150 "$(cams_ok)"; then ok "cameras back after the Wi-Fi returned"; else bad "cameras not back after the Wi-Fi returned"; fi

adb logcat -d -s CCTVBridge CCTVLan CCTVUpdate python.stdout python.stderr AndroidRuntime > "$OUT/logcat.txt" 2>/dev/null
st "{k: d[k] for k in ('pairs','heartbeats','started_at','frames','wifi','versions','app_versions','manifest_gets','apk_gets','still_results')}"
echo "emulator test: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
