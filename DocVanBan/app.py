"""Đọc Văn Bản - đọc tiếng Việt bằng AI ngay trên máy, không cần API hay token.

Chạy: python app.py   (trên Windows: bấm đúp CHAY.bat)
"""
import io
import json
import logging
import os
import re
import shutil
import ssl
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

HERE = Path(__file__).resolve().parent
LOCAL = os.environ.get("LOCALAPPDATA")
DATA = Path(os.environ.get("DVB_DATA") or (Path(LOCAL) / "DocVanBan" if LOCAL else HERE / "data"))
OUT = HERE / "KetQua"
DATA.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)

LOG = DATA / "nhat-ky.txt"


def show_crash(kind, error, trace):
    """Chạy ngầm thì không có cửa sổ, nên lỗi lúc mở phải hiện bằng hộp thoại."""
    traceback.print_exception(kind, error, trace)
    if sys.platform == "win32":
        import ctypes
        text = f"Chương trình không mở được.\n\n{kind.__name__}: {str(error)[:400]}\n\nChi tiết: {LOG}"
        ctypes.windll.user32.MessageBoxW(None, text, "Đọc Văn Bản", 0x10)


if sys.stdout is None or sys.stderr is None or os.environ.get("DVB_LOG"):
    sys.stdout = sys.stderr = open(LOG, "w" if LOG.exists() and LOG.stat().st_size > 1_000_000 else "a", encoding="utf-8", errors="replace", buffering=1)
    sys.excepthook = show_crash

# Phải đặt trước khi nạp thư viện tải mô hình.
os.environ.setdefault("HF_HOME", str(DATA / "models"))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import numpy as np  # noqa: E402

PORT = 8765
MAX_TEXT = 200_000
MAX_ZIP = 30_000_000
REPO = "Tichuot1890/doc-van-ban"
NEWS_URL = f"https://raw.githubusercontent.com/{REPO}/main/DocVanBan/version.json"
ZIP_URL = f"https://github.com/{REPO}/archive/refs/heads/main.zip"
VERSION = json.loads((HERE / "version.json").read_text(encoding="utf-8"))
MODES = {"fp32", "int8"}
SAMPLE = ("Xin chào cả nhà! Hôm nay mình sẽ kể cho các bạn nghe một câu chuyện cực kỳ thú vị. "
          "Xem đến cuối nhé!")
PREVIEWS = DATA / "nghe-thu"
PREVIEWS.mkdir(exist_ok=True)
HISTORY = DATA / "history.json"
FONTS = {p.name: p for p in (HERE / "fonts").glob("*.woff2")}


# ---------------------------------------------------------------- âm thanh
def change_speed(x, speed, sr):
    """Đổi tốc độ mà giữ nguyên cao độ (thuật toán WSOLA)."""
    if abs(speed - 1) < 0.01 or len(x) < sr // 5:
        return x
    n = int(sr * 0.04) // 2 * 2
    hop, seek = n // 2, int(sr * 0.012)
    win = np.hanning(n + 1)[:n].astype(np.float32)
    pad = np.concatenate([np.zeros(seek, np.float32), x, np.zeros(n * 2 + seek, np.float32)])
    frames = int(len(x) / speed / hop) + 1
    out = np.zeros(frames * hop + n, np.float32)
    prev = seek
    for i in range(frames):
        target = seek + int(i * hop * speed)
        if target + seek + n > len(pad):
            break
        if i:
            want = pad[prev + hop: prev + hop + n]
            if len(want) < n:
                break
            area = pad[target - seek: target + seek + n]
            # So khớp ở 1/4 độ phân giải cho nhanh.
            score = np.correlate(area[::4], want[::4], "valid")
            power = np.convolve(area[::4] ** 2, np.ones(len(want[::4]), np.float32), "valid")
            target = target - seek + 4 * int(np.argmax(score / np.sqrt(power + 1e-6)))
        out[i * hop: i * hop + n] += pad[target: target + n] * win
        prev = target
    return out[: int(len(x) / speed)]


def change_voice(x, speed, pitch, sr):
    """Nâng hoặc hạ giọng theo nửa cung, tốc độ đọc vẫn đúng như đã chọn."""
    ratio = 2 ** (pitch / 12)
    if pitch and len(x):
        import soxr
        x = soxr.resample(x, sr * ratio, sr).astype(np.float32)
    return change_speed(x, speed / ratio, sr)


def save_audio(x, sr, path):
    peak = float(np.abs(x).max()) if len(x) else 0
    if peak > 0:
        x = x * (0.92 / peak)
    if path.suffix == ".mp3":
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(192)
        enc.set_in_sample_rate(sr)
        enc.set_channels(1)
        enc.set_quality(2)
        enc.silence()
        pcm = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
        path.write_bytes(bytes(enc.encode(pcm)) + bytes(enc.flush()))
    else:
        import soundfile as sf
        sf.write(str(path), x, sr, subtype="PCM_16")


def wave_shape(x, n=160):
    """n mức cao thấp (0-100) để vẽ sóng âm."""
    if not len(x):
        return []
    edges = np.linspace(0, len(x), n + 1).astype(int)
    v = np.array([np.sqrt(np.mean(x[a:b] ** 2)) if b > a else 0 for a, b in zip(edges, edges[1:])])
    return [int(i) for i in np.round(100 * v / (v.max() or 1))]


# ---------------------------------------------------------------- các bản đã đọc
def read_history():
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remember(name, info):
    data = {k: v for k, v in read_history().items() if (OUT / k).exists()}
    data[name] = info
    tmp = HISTORY.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(HISTORY)


def fill_in(path):
    """Bổ sung thời lượng và sóng âm cho file chưa có thông tin."""
    info = {"title": re.sub(r"^\d{8}-\d{6} ", "", path.stem), "voice": "", "seconds": 0, "wave": []}
    try:
        import soundfile as sf
        audio, sr = sf.read(str(path), dtype="float32", always_2d=True)
        info.update(seconds=round(len(audio) / sr, 1), wave=wave_shape(audio[:, 0]))
    except Exception:
        traceback.print_exc()
    remember(path.name, info)


def recordings(limit=50):
    info = read_history()
    for p in OUT.glob("*.*"):
        if p.suffix in (".mp3", ".wav") and p.name not in info:
            fill_in(p)
    info = read_history()
    files = [p for p in OUT.iterdir() if p.suffix in (".mp3", ".wav")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"file": p.name, "at": int(p.stat().st_mtime * 1000),
             **info.get(p.name, {"title": p.stem, "voice": "", "seconds": 0, "wave": []})}
            for p in files[:limit]]


# ---------------------------------------------------------------- bộ đọc
def models_size():
    total = 0
    for folder, _, names in os.walk(os.environ["HF_HOME"]):
        for name in names:
            try:
                path = os.path.join(folder, name)
                total += 0 if os.path.islink(path) else os.path.getsize(path)
            except OSError:
                pass
    return total


class Reader:
    def __init__(self):
        self.lock = threading.Lock()
        self.tts = None
        self.mode = None

    def load(self, mode):
        if self.tts is not None and self.mode == mode:
            return
        self.tts = None
        from vieneu import Vieneu
        self.tts = Vieneu(precision=mode, backend="onnx")
        self.mode = mode
        (DATA / f"ready-{mode}").touch()

    def speak(self, job):
        from vieneu_utils.core_utils import gaps_to_silence, join_audio_chunks
        from vieneu_utils.phonemize_text import normalize_to_chunks_v3_with_gaps
        first = not (DATA / f"ready-{job['mode']}").exists()
        job["base"] = models_size() if first else 0
        job["state"] = "download" if first else "loading"
        self.load(job["mode"])
        chunks, gaps = normalize_to_chunks_v3_with_gaps(job["text"], max_chars=256)
        if not chunks:
            raise ValueError("Văn bản không có chữ nào để đọc.")
        job.update(state="reading", total=len(chunks), started=time.time())
        emb, codes = self.tts._resolve_ref(job["voice"], None, False, True)
        sampling = dict(temperature=0.8, top_k=25, top_p=0.95, max_new_frames=300,
                        repetition_penalty=1.2)
        from vieneu._v3_turbo_engine.rep_history import DEFAULT_REP_WINDOW
        sampling["repetition_window"] = DEFAULT_REP_WINDOW
        parts = []
        for c in chunks:
            if job["cancel"]:
                job["state"] = "cancelled"
                return
            parts += self.tts._infer_chunks([c], emb, codes, True, 1, sampling)
            job["done"] += 1
        sr = self.tts.sample_rate
        job["state"] = "saving"
        audio = join_audio_chunks(parts, sr, silence_ps=gaps_to_silence(gaps))
        audio = self.tts._apply_watermark(audio)
        audio = change_voice(np.asarray(audio, np.float32), job["speed"], job["pitch"], sr)
        if not len(audio):
            raise ValueError("Không tạo được âm thanh từ văn bản này.")
        seconds = round(len(audio) / sr, 1)
        if job["preview"]:
            save_audio(audio, sr, job["path"])
            job.update(seconds=seconds, state="done")
            return
        words = re.sub(r"[^\w ]", "", job["text"][:60]).split()[:5]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = OUT / f"{stamp} {' '.join(words) or 'doc'}.{job['format']}"
        save_audio(audio, sr, path)
        remember(path.name, {"title": " ".join(job["text"].split())[:140], "voice": job["voice"],
                             "seconds": seconds, "wave": wave_shape(audio)})
        job.update(path=path, file=path.name, seconds=seconds, state="done")


READER = Reader()
JOBS = {}


def explain(e):
    text = f"{type(e).__name__}: {e}"
    low = text.lower()
    if isinstance(e, ValueError):
        return str(e)
    if "dll load failed" in low:
        return ("Máy thiếu bộ Visual C++ của Microsoft. Cài file tại "
                "https://aka.ms/vs/17/release/vc_redist.x64.exe rồi mở lại chương trình.")
    if any(k in low for k in ("connect", "proxy", "ssl", "getaddrinfo", "resolve", "timeout", "timed out", "offline", "huggingface",
                              "localentrynotfound", "max retries")):
        return "Chưa tải được bộ giọng. Kiểm tra mạng rồi bấm đọc lại; phần đã tải xong được giữ nguyên."
    if "no space" in low:
        return "Ổ đĩa đã đầy. Xoá bớt file rồi thử lại."
    if isinstance(e, MemoryError) or "alloc" in low:
        return "Máy không đủ bộ nhớ. Đóng bớt ứng dụng hoặc chọn chế độ Nhanh."
    return f"Có lỗi khi đọc: {text[:300]}"


def run(job):
    with READER.lock:
        if job["cancel"]:
            job["state"] = "cancelled"
            return
        try:
            READER.speak(job)
        except BaseException as e:
            traceback.print_exc()
            job.update(state="error", error=explain(e))


def voices():
    import importlib.util
    root = Path(importlib.util.find_spec("vieneu").origin).parent
    data = json.loads((root / "assets" / "voices_v3_turbo.json").read_text(encoding="utf-8"))
    out = [{"name": n, "gender": v.get("gender", ""), "about": v.get("description", "")}
           for n, v in data["presets"].items()]
    top = ["Adam", "Adam bựa"]
    return sorted(out, key=lambda v: top.index(v["name"]) if v["name"] in top else 9)


VOICES = voices()
NAMES = {v["name"] for v in VOICES}


# ---------------------------------------------------------------- cập nhật
ALLOWED = re.compile(r"(app\.py|index\.html|version\.json|requirements\.txt|CHAY\.bat|HUONG-DAN\.txt"
                     r"|fonts/[\w.-]+\.(woff2|txt))")


def number(v):
    if not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", str(v)):
        raise ValueError("File ZIP này không có số phiên bản hợp lệ.")
    return tuple(int(x) for x in v.split("."))


def read_update(body):
    """Kiểm tra file ZIP, trả về (thông tin phiên bản, các file)."""
    wrong = "Đây không phải file cập nhật của Đọc Văn Bản. Hãy chọn file DocVanBan.zip."
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            # File ZIP tải từ GitHub có thêm một thư mục bọc ngoài.
            tops = [i.filename[:-len("version.json")] for i in z.infolist()
                    if re.fullmatch(r"([\w.-]+/)?DocVanBan/version\.json", i.filename)]
            if len(tops) != 1:
                raise ValueError(wrong)
            items = [i for i in z.infolist() if not i.is_dir() and i.filename.startswith(tops[0])]
            if len(items) > 100 or sum(i.file_size for i in items) > MAX_ZIP * 2:
                raise ValueError(wrong)
            files = {i.filename[len(tops[0]):]: z.read(i) for i in items}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError):
        raise ValueError(wrong) from None
    need = {"app.py", "index.html", "version.json", "requirements.txt", "CHAY.bat"}
    if not need <= files.keys() or not all(ALLOWED.fullmatch(n) for n in files):
        raise ValueError(wrong)
    try:
        info = json.loads(files["version.json"])
        new = number(info["version"])
        compile(files["app.py"], "app.py", "exec")
    except (SyntaxError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("File cập nhật bị hỏng. Hãy tải lại file ZIP.") from None
    if new <= number(VERSION["version"]):
        raise ValueError(f"File này là bản {info['version']}, không mới hơn bản {VERSION['version']} đang dùng.")
    return info, files


def fetch(url, limit, timeout):
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    request = urllib.request.Request(url, headers={"User-Agent": f"DocVanBan/{VERSION['version']}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as answer:
            body = answer.read(limit + 1)
    except OSError as e:
        print("Không tải được", url, e, flush=True)
        raise ValueError("Không kết nối được GitHub. Kiểm tra mạng rồi thử lại.") from None
    if len(body) > limit:
        raise ValueError("File tải về lớn bất thường nên đã bỏ qua.")
    return body


def online_version():
    try:
        info = json.loads(fetch(NEWS_URL, 1_000_000, 8))
        info["newer"] = number(info["version"]) > number(VERSION["version"])
        return info
    except (KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("Thông tin phiên bản trên GitHub không đọc được.") from None


def install(files):
    """Thay file chương trình. Nếu lỗi giữa chừng thì trả lại bản cũ."""
    backup = DATA / "ban-truoc"
    shutil.rmtree(backup, ignore_errors=True)
    old = {}
    for name in files:
        path = HERE / name
        old[name] = path.read_bytes() if path.exists() else None
        if old[name] is not None:
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            (backup / name).write_bytes(old[name])
    try:
        for name, body in files.items():
            (HERE / name).parent.mkdir(parents=True, exist_ok=True)
            (HERE / name).write_bytes(body)
    except OSError:
        for name, body in old.items():
            if body is None:
                (HERE / name).unlink(missing_ok=True)
            else:
                (HERE / name).write_bytes(body)
        raise


def restart(port):
    os.environ["DVB_PORT"] = str(port)
    if sys.platform == "win32":
        os.startfile(HERE / "CHAY.bat")
        os._exit(0)
    os.execv(sys.executable, [sys.executable, *sys.argv])


# ---------------------------------------------------------------- máy chủ nội bộ
PAGES = set()


def quit_when_unused():
    """Không còn trang nào mở trong 5 phút thì tự thoát để trả lại bộ nhớ."""
    unused = 0
    while unused < 30:
        time.sleep(10)
        unused = 0 if PAGES or READER.lock.locked() else unused + 1
    os._exit(0)


def already_running():
    """Nếu chương trình đang chạy sẵn thì trả về địa chỉ của nó."""
    url = f"http://127.0.0.1:{PORT}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url + "/api/version", timeout=2) as answer:
            info = json.loads(answer.read(1_000_000))
        if "history" not in info:
            return None
        if info["version"] == VERSION["version"]:
            return url
        # Bản cũ còn chạy: tắt nó để dùng bản mới.
        opener.open(urllib.request.Request(url + "/api/quit", b"{}"), timeout=2).close()
        time.sleep(1)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, kind="application/json; charset=utf-8", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        """Chỉ nhận yêu cầu từ chính trang này, không từ website khác."""
        ok = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in ok and (not origin or urlparse(origin).netloc in ok)

    def stay(self):
        """Giữ kết nối với trang đang mở, để biết khi nào trang đóng."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        PAGES.add(self)
        try:
            while True:
                self.wfile.write(b":\n\n")
                self.wfile.flush()
                time.sleep(5)
        except OSError:
            pass
        finally:
            PAGES.discard(self)

    def do_GET(self):
        if not self.local():
            return self.send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path.startswith("/fonts/") and url.path[7:] in FONTS:
            return self.send(200, FONTS[url.path[7:]].read_bytes(), "font/woff2")
        if url.path == "/api/stay":
            return self.stay()
        if url.path == "/api/version":
            return self.send(200, VERSION)
        if url.path == "/api/update/online":
            try:
                return self.send(200, online_version())
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if url.path == "/api/recordings":
            return self.send(200, recordings())
        if url.path == "/api/voices":
            return self.send(200, VOICES)
        if url.path == "/api/job":
            job = JOBS.get(q.get("id"))
            if not job:
                return self.send(404, {"error": "Không tìm thấy lượt đọc này."})
            view = {k: job[k] for k in ("state", "done", "total", "error", "file", "seconds", "voice")}
            if job["state"] == "download":
                view["mb"] = max(0, models_size() - job["base"]) // 1_000_000
            if job["state"] == "reading" and job["done"]:
                each = (time.time() - job["started"]) / job["done"]
                view["left"] = round(each * (job["total"] - job["done"]))
            return self.send(200, view)
        if url.path == "/api/audio":
            if "id" in q:
                path = (JOBS.get(q["id"]) or {}).get("path")
            else:
                path = next((p for p in OUT.iterdir() if p.name == q.get("name")
                             and p.suffix in (".mp3", ".wav")), None)
            if not path or not path.exists():
                return self.send(404, {"error": "File không còn trong thư mục KetQua."})
            return self.audio(path, "download" in q)
        self.send(404, {"error": "not found"})

    def audio(self, path, download):
        body = path.read_bytes()
        kind = "audio/mpeg" if path.suffix == ".mp3" else "audio/wav"
        extra = {"Accept-Ranges": "bytes"}
        if download:
            extra["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.name)}"
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if m and int(m[1]) < len(body):
            a = int(m[1])
            b = min(int(m[2]) if m[2] else len(body) - 1, len(body) - 1)
            extra["Content-Range"] = f"bytes {a}-{b}/{len(body)}"
            return self.send(206, body[a:b + 1], kind, extra)
        self.send(200, body, kind, extra)

    def update(self, size, apply, online=False):
        if size > MAX_ZIP:
            self.close_connection = True
            return self.send(400, {"error": "File quá lớn, không phải file cập nhật của Đọc Văn Bản."})
        body = self.rfile.read(size)
        try:
            if online:
                body = fetch(ZIP_URL, MAX_ZIP, 60)
            info, files = read_update(body)
            if not apply:
                return self.send(200, info)
            if not READER.lock.acquire(blocking=False):
                raise ValueError("Đang đọc văn bản. Hãy chờ xong hoặc bấm Dừng rồi cập nhật.")
            try:
                install(files)
            except OSError as e:
                READER.lock.release()
                raise ValueError(f"Không ghi được file mới, bản cũ vẫn giữ nguyên. ({e.strerror})") from None
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(200, info)
        threading.Timer(0.5, restart, [self.server.server_port]).start()

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        if self.local() and self.path in ("/api/update/check", "/api/update/apply", "/api/update/download"):
            return self.update(size, not self.path.endswith("check"), self.path.endswith("download"))
        if not self.local() or size > MAX_TEXT * 8:
            self.close_connection = True
            return self.send(403, {"error": "Văn bản quá dài hoặc yêu cầu không hợp lệ."})
        try:
            data = json.loads(self.rfile.read(size) or b"{}")
            if self.path == "/api/cancel":
                job = JOBS.get(data.get("id"))
                if job:
                    job["cancel"] = True
                return self.send(200, {})
            if self.path == "/api/quit":
                self.send(200, {})
                threading.Timer(0.3, os._exit, [0]).start()
                return
            if self.path == "/api/open":
                if sys.platform == "win32":
                    os.startfile(OUT)
                return self.send(200, {"path": str(OUT)})
            if self.path != "/api/speak":
                return self.send(404, {"error": "not found"})
            preview = data.get("preview") is True
            text = SAMPLE if preview else str(data.get("text", "")).strip()
            speed = float(data.get("speed", 1))
            pitch = float(data.get("pitch", 0))
            if not text:
                return self.send(400, {"error": "Hãy nhập văn bản trước."})
            if len(text) > MAX_TEXT:
                return self.send(400, {"error": "Mỗi lượt đọc tối đa 200.000 ký tự. Hãy chia nhỏ văn bản."})
            if (data.get("voice") not in NAMES or data.get("mode") not in MODES
                    or data.get("format") not in {"mp3", "wav"} or not 0.5 <= speed <= 2 or not -6 <= pitch <= 6):
                return self.send(400, {"error": "Lựa chọn không hợp lệ."})
        except (ValueError, TypeError, AttributeError):
            return self.send(400, {"error": "Yêu cầu không hợp lệ."})
        job = dict(id=uuid.uuid4().hex, text=text, voice=data["voice"], speed=speed, pitch=pitch, mode=data["mode"],
                   format=data["format"], state="queued", done=0, total=0, error=None, file=None,
                   seconds=0, cancel=False, started=0,
                   preview=preview, path=None)
        JOBS[job["id"]] = job
        if preview:
            # Mỗi giọng chỉ phải tạo mẫu một lần cho mỗi tốc độ và chất lượng.
            number = sorted(NAMES).index(job["voice"])
            job["path"] = PREVIEWS / f"{number}-{job['mode']}-{speed:.2f}-{pitch:+.1f}.mp3"
            if job["path"].exists():
                job["state"] = "done"
                return self.send(200, {"id": job["id"]})
        threading.Thread(target=run, args=(job,), daemon=True).start()
        self.send(200, {"id": job["id"]})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"


def main():
    logging.basicConfig(level=logging.WARNING)
    server, again = None, int(os.environ.get("DVB_PORT") or 0)
    running = None if again else already_running()
    if running:
        if not os.environ.get("DVB_NO_BROWSER"):
            webbrowser.open(running)
        return
    # Vừa cập nhật xong thì chờ lấy lại đúng cổng cũ để trang đang mở tự nối lại.
    for port in [again] * 10 * bool(again) + list(range(PORT, PORT + 20)):
        try:
            server = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            if port == again:
                time.sleep(0.5)
    if server is None:
        sys.exit("Không mở được cổng nội bộ nào.")
    url = f"http://127.0.0.1:{port}"
    print(f"\n  Đọc Văn Bản {VERSION['version']} đang chạy tại {url}\n"
          "  Bấm Thoát trên trang để tắt.\n", flush=True)
    threading.Thread(target=quit_when_unused, daemon=True).start()
    if not os.environ.get("DVB_NO_BROWSER") and port != again:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    main()
