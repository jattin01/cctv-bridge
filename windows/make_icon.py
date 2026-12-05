"""Writes windows/cctv.ico (setup + tray program icon) from the same drawing the tray uses."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from tray import COLORS, make_icon  # noqa: E402

out = Path(__file__).parent / "cctv.ico"
make_icon(COLORS["ok"], 256).save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
print("wrote", out)
