import json
import urllib.request
from pathlib import Path

token = Path("/home/ubuntu/.config/fatfish-qr/token").read_text(encoding="utf-8").strip()
base = f"http://127.0.0.1:8765/{token}"
with urllib.request.urlopen(base, timeout=10) as resp:
    page = resp.read().decode("utf-8")
assert 'id="thline"' in page, "missing thline element"
assert 'id="snhint"' in page, "missing snhint element"
assert "已达总时长上限" in page, "missing thinking script"
print("PANEL_PAGE_OK status =", resp.status)

with urllib.request.urlopen(f"{base}/status", timeout=10) as resp:
    payload = json.loads(resp.read().decode("utf-8"))
for key in ("a", "u", "r", "s", "k", "e", "g", "d", "l", "o", "n", "q"):
    assert key in payload, f"missing field {key}"
print("STATUS_FIELDS_OK", {k: payload[k] for k in ("a", "k", "e", "g", "d", "l")})
