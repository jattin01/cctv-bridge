"""cctv-bridge command line.

    cctv-bridge run [--server URL] [--console]   run the agent (the service does this)
    cctv-bridge pair CODE [--server URL]         pair with a 6-digit code from the portal
    cctv-bridge status                           show what the running bridge is doing
    cctv-bridge scan [--json]                    find cameras on this network and print them (+ what was scanned)
    cctv-bridge test URL                         try to read one picture from an RTSP / HTTP address
    cctv-bridge doctor                           check this machine (network, portal, FFmpeg)
    cctv-bridge forget                           unpair (a new code is needed afterwards)
    cctv-bridge version
"""
from __future__ import annotations

import argparse
import json
import signal
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cctv-bridge", description="CCTV Bridge - connects local cameras to the portal")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--server")
    r.add_argument("--console", action="store_true")
    p = sub.add_parser("pair")
    p.add_argument("code")
    p.add_argument("--server")
    sub.add_parser("status")
    sub.add_parser("scan").add_argument("--json", action="store_true", help="also print the scan diagnostics as JSON")
    t = sub.add_parser("test")
    t.add_argument("url")
    sub.add_parser("doctor")
    sub.add_parser("forget")
    sub.add_parser("version")
    a = ap.parse_args(argv)

    if a.cmd in (None, "version"):
        from . import __version__
        print(f"cctv-bridge {__version__}")
        return 0
    if a.cmd == "run":
        from .agent import Agent
        ag = Agent(a.server)

        def stop(*_):
            ag.shutdown(0)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        return ag.run()
    if a.cmd == "pair":
        from .agent import Agent
        ag = Agent(a.server)
        d = ag.pair(a.code, a.server)
        print(f"Paired: {d['bridge_id']} · site {d.get('site')}. Restart the service (or it picks this up within a minute).")
        return 0
    if a.cmd == "status":
        import urllib.request
        try:
            req = urllib.request.Request("http://127.0.0.1:47652/api/status", headers={"Host": "localhost"})
            d = json.loads(urllib.request.urlopen(req, timeout=5).read())
        except OSError:
            print("The bridge service is not running on this machine.")
            return 1
        print(f"{d['bridge_id'] or 'not paired'} · {d['message']}")
        for c in d["cameras"]:
            print(f"  {'OK ' if c['ok'] else 'ERR'} {c['name']}: {c['fps']} fps {c['error']}")
        if d.get("claim_code"):
            print(f"Code for the portal: {d['claim_code']}")
        return 0
    if a.cmd == "scan":
        from . import discovery
        from .agent import BUILTIN_SETTINGS
        found, diag = discovery.scan_with_diag(BUILTIN_SETTINGS, progress=print)
        for f in found:
            print(f"{f['host']:<16} {f['kind']:<6} onvif={'yes' if f['onvif'] else 'no ':<3} "
                  f"make={','.join(f['guess']) or '?':<12} ports={f['ports']}")
        print(diag["summary"])
        for p in diag["problems"]:
            print("!", p["text"])
        if diag["others"]:
            print("Other devices that answered (not cameras):")
            for o in diag["others"]:
                print(f"  {o['host']:<16} ports={o['ports']} {o.get('name') or ''}")
        if a.json:
            print(json.dumps(diag, indent=1))
        return 0
    if a.cmd == "test":
        from .connectors import default_registry
        from .connectors.builtin import grab_one
        from .profiles import mask
        try:
            fr = grab_one(default_registry(), a.url, {"transport": "tcp", "connect_sec": 8, "read_sec": 8})
            print(f"OK: {fr.shape[1]}x{fr.shape[0]} from {mask(a.url)}")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"FAILED: {e}")
            return 1
    if a.cmd == "doctor":
        return doctor()
    if a.cmd == "forget":
        from .state import Identity, home
        h = home()
        i = Identity.load(h)
        Identity(server=i.server).save(h)
        print("Unpaired. Restart the service; it will show a new code.")
        return 0
    return 2


def doctor() -> int:
    import platform
    import shutil
    import socket
    from . import __version__, discovery
    from .state import Identity, home
    ok = True
    h = home()
    ident = Identity.load(h)
    print(f"cctv-bridge {__version__} · Python {platform.python_version()} · {platform.platform()}")
    print(f"Data folder: {h}")
    print(f"Paired: {'yes, ' + ident.bridge_id if ident.paired else 'no'} · portal {ident.server or '(default)'}")
    try:
        import cv2
        print(f"OpenCV {cv2.__version__} (FFmpeg: {'yes' if 'FFMPEG' in cv2.getBuildInformation() else 'NO'})")
    except ImportError:
        print("OpenCV missing - reinstall the bridge")
        ok = False
    print(f"Local addresses: {', '.join(discovery.local_ips()) or 'none on a private network'}")
    server = ident.server or "https://cctv-agent.welovegoogle.ai"
    host = server.split("//", 1)[-1].split("/")[0]
    try:
        socket.create_connection((host, 443), timeout=8).close()
        print(f"Portal {host}:443 reachable")
    except OSError as e:
        print(f"Portal {host}:443 NOT reachable ({e}) - check internet / firewall / proxy")
        ok = False
    print(f"Disk free: {shutil.disk_usage(str(h)).free // 1_000_000} MB")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
