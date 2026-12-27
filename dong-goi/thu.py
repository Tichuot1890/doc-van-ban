"""Thử bản đã cài trên Windows: giọng thật, không có mạng. Ghi kết quả vào thư mục ket-qua."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

URL = "http://127.0.0.1:8790"
exe = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "DocVanBan" / "DocVanBan.exe"
out = Path("ket-qua").resolve()
out.mkdir(exist_ok=True)
report = {}


def api(path, data=None, raw=False):
    body = None if data is None else json.dumps(data).encode()
    with urllib.request.urlopen(urllib.request.Request(URL + path, body), timeout=60) as r:
        return r.read() if raw else json.loads(r.read())


def shot(name):
    from PIL import ImageGrab
    ImageGrab.grab().save(out / name)


def speak(**k):
    began = time.time()
    data = {"text": "Xin chào mọi người, hôm nay là ngày 27 tháng 12. Đây là đoạn đọc thử để kiểm tra giọng, "
                    "tốc độ và chất lượng âm thanh trên máy Windows.",
            "voice": "Adam", "speed": 1.15, "pitch": 0, "mode": "fp32", "format": "mp3"} | k
    job = api("/api/speak", data)["id"]
    while True:
        j = api(f"/api/job?id={job}")
        if j["state"] == "error":
            raise RuntimeError(j["error"])
        if j["state"] == "done":
            return api(f"/api/audio?id={job}", raw=True), j["seconds"], round(time.time() - began, 1)
        time.sleep(0.3)


def wait_open(limit=120):
    began = time.time()
    while time.time() - began < limit:
        try:
            return api("/api/version"), round(time.time() - began, 1)
        except OSError:
            time.sleep(0.5)
    raise RuntimeError("Chương trình không mở được")


try:
    subprocess.Popen([str(exe)])
    info, took = wait_open()
    report["mở"] = [info["version"], info["exe"], took]
    time.sleep(8)
    shot("1-mo.png")
    for mode in ("fp32", "int8"):
        audio, seconds, took = speak(mode=mode, pitch=3)
        (out / f"adam-{mode}.mp3").write_bytes(audio)
        report[mode] = [seconds, took]
        audio, seconds, took = speak(mode=mode, pitch=3)
        report[mode + " lần 2"] = [seconds, took]
    names = [v["name"] for v in api("/api/voices") if v["group"] != "Giọng gốc"]
    for n, name in enumerate(names, 1):
        audio, seconds, took = speak(voice=name, preview=True, speed=1)
        (out / f"mau-{n:02}.mp3").write_bytes(audio)
        report[f"mau-{n:02}"] = [name, seconds, took]
    if "goc" in sys.argv:
        for n, v in enumerate(v for v in api("/api/voices") if v["group"] == "Giọng gốc"):
            audio, seconds, took = speak(voice=v["name"], speed=1, mode="int8")
            (out / f"goc-{n:02}.mp3").write_bytes(audio)
            report[f"goc-{n:02}"] = [v["name"], seconds, v["gender"], v["region"], v["about"]]
    # Sách
    text = "\n".join(f"Chương {c}\n" + "Buổi sáng hôm ấy trời se lạnh, làn sương mỏng còn vương trên mái ngói cũ. " * 6 for c in (1, 2))
    request = urllib.request.Request(URL + "/api/book/import", text.encode(), {"X-Name": "sach.txt"})
    book = json.loads(urllib.request.urlopen(request).read())
    api("/api/book/start", {"id": book["id"], "parts": [0, 1], "title": "Sách thử", "voice": "Adam", "speed": 1.15, "pitch": 3, "mode": "int8"})
    time.sleep(3)
    subprocess.run(["taskkill", "/IM", "DocVanBan.exe"], capture_output=True)  # Đóng cửa sổ như bấm dấu X.
    time.sleep(3)
    report["đóng cửa sổ khi đang đọc"] = api("/api/book?id=" + book["id"])["state"]
    began = time.time()
    second = subprocess.Popen([str(exe)])
    report["mở lần hai thoát với mã"] = second.wait(60)
    time.sleep(2)
    shot("2-sach.png")
    while api("/api/book?id=" + book["id"])["state"] == "running" and time.time() - began < 300:
        time.sleep(1)
    book = api("/api/book?id=" + book["id"])
    report["sách"] = [book["state"], [x["seconds"] for x in book["parts"]]]
    subprocess.run(["taskkill", "/IM", "DocVanBan.exe"], capture_output=True)
    time.sleep(5)
    left = subprocess.run(["tasklist", "/FI", "IMAGENAME eq DocVanBan.exe"], capture_output=True, text=True).stdout
    report["đóng hẳn"] = "DocVanBan.exe" not in left
    report["file"] = sorted(str(p.relative_to(Path.home())) for p in (Path.home() / "Music").rglob("*.mp3"))
    report["ổn"] = book["state"] == "done"
except Exception as e:
    report["lỗi"] = f"{type(e).__name__}: {e}"
    try:
        shot("loi.png")
    except Exception as x:
        report["không chụp được"] = str(x)
for log in (Path(os.environ["LOCALAPPDATA"]) / "DocVanBan").glob("nhat-ky*.txt"):
    (out / log.name).write_bytes(log.read_bytes()[-20000:])
report["tiến trình"] = subprocess.run(["tasklist", "/FI", "IMAGENAME eq DocVanBan.exe"], capture_output=True, text=True).stdout
text = json.dumps(report, ensure_ascii=False, indent=1)
(out / "bao-cao.json").write_text(text, encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
print(text)
sys.exit(0 if report.get("ổn") else 1)
