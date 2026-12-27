"""Giả làm bản cũ rồi mở lên: bản .exe phải tự tải bản trên main, tự mở lại và đọc được."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
root = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "DocVanBan"
file = root / "app" / "version.json"
info = json.loads(file.read_text(encoding="utf-8"))
info["version"] = "1.0.0"
file.write_text(json.dumps(info), encoding="utf-8")
subprocess.Popen([str(root / "DocVanBan.exe")])
seen, end = "", time.time() + 120
while time.time() < end:
    try:
        seen = json.loads(urllib.request.urlopen("http://127.0.0.1:8790/api/version", timeout=5).read())["version"]
        if seen != "1.0.0":
            break
    except OSError:
        pass
    time.sleep(1)
time.sleep(5)
tasks = subprocess.run(["tasklist", "/FI", "IMAGENAME eq DocVanBan.exe"], capture_output=True, text=True).stdout
print("Bản sau khi mở:", seen, "| số tiến trình:", tasks.count("DocVanBan.exe"))
log = Path(os.environ["LOCALAPPDATA"]) / "DocVanBan" / "nhat-ky.txt"
print(log.read_text(encoding="utf-8", errors="replace")[-1500:])
subprocess.run(["taskkill", "/F", "/IM", "DocVanBan.exe"], capture_output=True)
sys.exit(0 if seen not in ("", "1.0.0") else 1)
