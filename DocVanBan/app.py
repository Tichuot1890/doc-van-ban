"""Đọc Văn Bản - đọc tiếng Việt bằng AI ngay trên máy, không cần API hay token.

Chạy: python app.py   (trên Windows: bấm đúp CHAY.bat)
"""
import hashlib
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


def voice_height(x, sr):
    """Độ cao trung bình của giọng (Hz), 0 nếu không đo được."""
    import soxr
    y = soxr.resample(x[: sr * 60], sr, 8000)
    n, low, high = 400, 20, 123  # 400 Hz đến 65 Hz
    if len(y) < n * 4:
        return 0.0
    frames = np.lib.stride_tricks.sliding_window_view(y, n)[::160]
    frames = frames[np.sqrt((frames ** 2).mean(1)) > 0.25 * np.sqrt((y ** 2).mean())]
    frames = frames - frames.mean(1, keepdims=True)
    ac = np.fft.irfft(np.abs(np.fft.rfft(frames, 1024)) ** 2)[:, : high + 2]
    ac = ac / (ac[:, :1] + 1e-9) / (1 - np.arange(high + 2) / n)
    found = []
    for row in ac:
        top = row[low:high].max()
        if top < 0.6:
            continue
        for k in range(low, high):
            if row[k] >= 0.88 * top and row[k] >= row[k - 1] and row[k] >= row[k + 1]:
                found.append(8000 / k)
                break
    return float(np.median(found)) if len(found) >= 10 else 0.0


def convolve(x, h):
    """Tích chập theo từng khối, không tốn bộ nhớ với file dài."""
    size = 1 << max(15, int(len(h) * 2 - 1).bit_length())
    step = size - len(h) + 1
    spectrum = np.fft.rfft(h, size)
    out = np.zeros(len(x) + len(h) - 1, np.float32)
    for i in range(0, len(x), step):
        y = np.fft.irfft(np.fft.rfft(x[i: i + step], size) * spectrum, size)
        end = min(i + size, len(out))
        out[i:end] += y[: end - i].astype(np.float32)
    return out


def equalize(x, sr, points):
    """points: các cặp (Hz, dB)."""
    n = 2048
    freq = np.fft.rfftfreq(n, 1 / sr)
    hz, db = zip(*points)
    gain = 10 ** (np.interp(np.log(freq + 1), np.log(np.array(hz) + 1.0), db) / 20)
    h = np.roll(np.fft.irfft(gain, n), n // 2) * np.hanning(n)
    return convolve(x, h)[n // 2: n // 2 + len(x)]


def compress(x, sr, amount):
    """Làm giọng đều và chắc hơn; amount từ 0 đến 1."""
    hop = sr // 100
    k = len(x) // hop + 1
    level = np.sqrt((np.pad(x, (0, k * hop - len(x))).reshape(k, hop) ** 2).mean(1)) + 1e-6
    level = np.convolve(np.pad(level, 4, "edge"), np.ones(9) / 9, "valid")
    gate = max(float(np.percentile(level, 95)), 1e-5)
    gain = (np.maximum(level, gate * 0.12) / gate) ** (-0.6 * amount)
    curve = np.interp(np.arange(len(x)), np.arange(k) * hop + hop / 2, gain)
    return (np.tanh(x * curve / gate * 0.32) * 0.8).astype(np.float32)


def add_room(x, sr, seconds, wet):
    n = int(sr * seconds)
    t = np.arange(n) / sr
    h = np.random.default_rng(7).standard_normal(n) * np.exp(-6.9 * t / seconds)
    h[: int(sr * 0.012)] = 0
    h = np.convolve(h, np.ones(6) / 6, "same")
    return np.pad(x, (0, n - 1)) + wet * convolve(x, h / np.sqrt((h ** 2).sum()))


def add_echo(x, sr, delay, gain):
    d = int(sr * delay)
    out = np.pad(x, (0, d * 3))
    for i in (1, 2, 3):
        out[d * i: d * i + len(x)] += x * gain ** i
    return out


def robot(x, sr, mix):
    """Màu kim loại nhẹ: trộn với các bản trễ vài phần nghìn giây."""
    out = x.copy()
    for ms, g in ((5.0, 1.0), (10.0, 0.6), (15.0, 0.35)):
        d = int(sr * ms / 1000)
        out[d:] += mix * g * x[:-d]
    return out


def tremble(x, sr, depth):
    """Giọng run nhẹ của người lớn tuổi; depth tính bằng phần nghìn giây."""
    t = np.arange(len(x), dtype=np.float64)
    shift = depth / 1000 * sr * (np.sin(2 * np.pi * 5.3 * t / sr) + 0.5 * np.sin(2 * np.pi * 3.1 * t / sr))
    return np.interp(t + shift, t, x).astype(np.float32)


def apply_style(x, sr, fx):
    if "tremble" in fx:
        x = tremble(x, sr, fx["tremble"])
    if "robot" in fx:
        x = robot(x, sr, fx["robot"])
    if "eq" in fx:
        x = equalize(x, sr, fx["eq"])
    if "compress" in fx:
        x = compress(x, sr, fx["compress"])
    if "echo" in fx:
        x = add_echo(x, sr, *fx["echo"])
    if "room" in fx:
        x = add_room(x, sr, *fx["room"])
    return x.astype(np.float32)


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


# ---------------------------------------------------------------- giọng phong cách
# Mỗi giọng dựa trên một giọng gốc. hz là độ cao cần đạt, speed nhân với tốc độ người dùng chọn.
BRIGHT = [(60, -8), (180, -2), (1000, 0), (3500, 4), (9000, 3), (20000, 0)]
WARM = [(50, 0), (130, 4), (400, 1), (2500, -1), (7000, -3), (20000, -8)]
DEEP = [(40, 0), (100, 5), (300, 1), (1500, 0), (4000, 2), (20000, -4)]
FILM = [(60, -24), (140, -3), (400, 1), (2200, 3), (5500, -2), (9000, -20), (20000, -40)]
HORN = [(100, -45), (380, -12), (700, 2), (1800, 6), (3000, 0), (4200, -25), (20000, -60)]


def style(name, gender, group, about, base, hz, speed, sample, **fx):
    return {"name": name, "gender": gender, "group": group, "about": about, "base": base,
            "hz": hz, "speed": speed, "sample": sample, "fx": fx}


STYLES = [
    style("Robot tinh nghịch", "male", "Hoạt hình", "hoạt hình, cao và vui nhộn", "Trúc Ly", 285, 1.05,
          "Ha ha, tớ đây! Hôm nay chúng mình cùng đi phiêu lưu nhé, nhanh lên nào!",
          robot=0.4, eq=BRIGHT, compress=0.5),
    style("Cậu bé lém lỉnh", "male", "Hoạt hình", "trẻ con, hiếu động", "Ngọc Linh", 265, 1.08,
          "Mẹ ơi, con làm xong bài tập rồi! Con ra sân đá bóng một tí thôi nhé!", eq=BRIGHT, compress=0.3),
    style("Cô bé trong trẻo", "female", "Hoạt hình", "trẻ con, trong và cao", "Quỳnh Anh", 305, 1.0,
          "A, bướm kìa! Bà ơi bà, sao con bướm lại có nhiều màu thế ạ?", eq=BRIGHT),
    style("Quái vật hang sâu", "male", "Hoạt hình", "phản diện, rất trầm và vang", "Thái Sơn", 72, 0.85,
          "Kẻ nào dám bước vào hang của ta? Các ngươi sẽ phải hối hận!",
          robot=0.25, eq=DEEP, compress=0.6, room=(1.6, 0.35)),
    style("Thuyết minh kiếm hiệp", "male", "Phim", "phim võ hiệp xưa, chậm và rõ", "Thiện Minh", 118, 0.95,
          "Mười năm trước, trên đỉnh núi tuyết, hai đại cao thủ đã có một trận quyết đấu kinh thiên động địa.",
          eq=FILM, compress=0.7, room=(0.5, 0.1)),
    style("Nữ hiệp giang hồ", "female", "Phim", "phim võ hiệp, dứt khoát", "Đoan Trang", 215, 1.0,
          "Các hạ là ai? Muốn qua cây cầu này, trước hết hãy hỏi thanh kiếm trong tay ta!",
          eq=FILM, compress=0.6, room=(0.7, 0.15)),
    style("Đại hiệp trầm hùng", "male", "Phim", "phim võ hiệp, trầm và vang", "Quốc Tuấn", 95, 0.9,
          "Giang hồ hiểm ác, lòng người khó đoán. Tại hạ xin cáo từ, hẹn ngày tái ngộ!",
          eq=DEEP, compress=0.5, room=(1.2, 0.25)),
    style("Trailer phim bom tấn", "male", "Phim", "rất trầm, dồn lực", "Minh Đức", 82, 0.85,
          "Mùa hè này, một người sẽ thay đổi tất cả. Khi bóng tối trở lại, ai sẽ đứng lên?",
          eq=DEEP, compress=1.0, room=(1.0, 0.18)),
    style("Phim tài liệu", "male", "Phim", "điềm đạm, ấm", "Phạm Tuyên", 112, 0.92,
          "Giữa cánh rừng già, sự sống vẫn lặng lẽ tiếp diễn qua hàng triệu năm.", eq=WARM, compress=0.5),
    style("Kể chuyện ma", "male", "Phim", "chậm, trầm, rờn rợn", "Thiền Tâm Đức", 90, 0.8,
          "Đêm hôm đó, trời không trăng. Bỗng nhiên, có tiếng gõ cửa. Nhưng ngoài kia, không có ai cả.",
          eq=DEEP, compress=0.4, room=(2.0, 0.35)),
    style("Bình luận bóng đá", "male", "Bình luận và MC", "nhanh, cao trào", "Hải Đăng", 160, 1.2,
          "Bóng được chuyền sang cánh phải, một pha xử lý tuyệt vời! Cú sút! Và vào! Không thể tin được!",
          eq=BRIGHT, compress=1.0, room=(0.6, 0.1)),
    style("Bình luận game", "male", "Bình luận và MC", "rất nhanh, sôi nổi", "Adam bựa", 155, 1.25,
          "Ối trời ơi, lao vào rồi! Một mạng, hai mạng, quét sạch cả đội luôn anh em ơi!",
          eq=BRIGHT, compress=0.9),
    style("MC sân khấu", "male", "Bình luận và MC", "sang sảng, có tiếng vang", "Minh Triết", 135, 1.0,
          "Kính thưa quý vị, xin một tràng pháo tay thật lớn để chào đón tiết mục tiếp theo!",
          eq=BRIGHT, compress=0.7, room=(1.3, 0.25)),
    style("Quảng cáo sôi động", "female", "Bình luận và MC", "tươi, nhanh", "Thục Đoan", 240, 1.15,
          "Siêu giảm giá cuối tuần! Mua một tặng một, nhanh tay kẻo lỡ cả nhà ơi!", eq=BRIGHT, compress=0.9),
    style("Loa phường buổi sáng", "female", "Bình luận và MC", "tiếng loa sắt, vọng", "Mai Anh", 215, 0.92,
          "Đây là đài truyền thanh phường. Mời bà con ra quân tổng vệ sinh vào sáng chủ nhật.",
          eq=HORN, compress=1.0, echo=(0.24, 0.35)),
    style("Radio đêm khuya", "female", "Đời thường", "ấm, chậm, thủ thỉ", "Thùy Dung", 185, 0.88,
          "Nếu đêm nay bạn chưa ngủ được, hãy ngồi lại đây và nghe tôi kể một câu chuyện nhỏ.",
          eq=WARM, compress=0.6),
    style("Thiếu nữ đôi mươi", "female", "Đời thường", "trẻ trung, tươi sáng", "Mỹ Duyên", 250, 1.03,
          "Trời hôm nay đẹp quá! Mình vừa tìm được một quán cà phê siêu xinh luôn nè.", eq=BRIGHT, compress=0.2),
    style("Chàng trai miền Trung", "male", "Đời thường", "trẻ, gần gũi", "Quang Sơn", 140, 1.05,
          "Chào cả nhà, hôm nay mình dẫn mọi người đi ăn món ngon quê mình nghe!", eq=BRIGHT, compress=0.3),
    style("Ông cụ kể chuyện", "male", "Đời thường", "già, chậm, hơi run", "Thanh Bình", 105, 0.8,
          "Ngày xưa, khi ông còn nhỏ bằng các cháu, làng mình chưa có điện đâu.",
          tremble=0.45, eq=WARM, compress=0.3),
    style("Bà kể cổ tích", "female", "Đời thường", "già, hiền, hơi run", "Kim Thanh", 175, 0.82,
          "Ngày xửa ngày xưa, ở một ngôi làng nọ, có hai chị em rất thương nhau.",
          tremble=0.35, eq=WARM, compress=0.3),
]
STYLE = {v["name"]: v for v in STYLES}
HEIGHTS = DATA / "do-cao-giong.json"


def base_height(base, audio, sr):
    """Đo giọng gốc một lần rồi nhớ lại, để giọng phong cách luôn giống nhau giữa các lượt."""
    try:
        known = json.loads(HEIGHTS.read_text(encoding="utf-8"))
        if base in known:
            return float(known[base])
    except (OSError, ValueError, TypeError):
        known = {}
    hz = voice_height(audio, sr)
    if hz and len(audio) > sr * 3:
        known[base] = round(hz, 1)
        HEIGHTS.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    return hz


def shape(audio, job, sr):
    st = STYLE.get(job["voice"])
    if not st:
        return change_voice(audio, job["speed"], job["pitch"], sr)
    hz = base_height(st["base"], audio, sr)
    pitch = float(np.clip(12 * np.log2(st["hz"] / hz), -6, 6)) if hz else 0.0
    audio = change_voice(audio, job["speed"] * st["speed"], pitch + job["pitch"], sr)
    return apply_style(audio, sr, st["fx"]) if len(audio) > sr // 5 else audio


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
        emb, codes = self.tts._resolve_ref(STYLE.get(job["voice"], {}).get("base", job["voice"]), None, False, True)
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
        audio = shape(np.asarray(audio, np.float32), job, sr)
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
    presets = data["presets"]
    out = []
    for st in STYLES:
        region = presets[st["base"]]["description"].split(" · ")[1]
        out.append({k: st[k] for k in ("name", "gender", "group", "about")} | {"region": region})
    basic = []
    for name, v in presets.items():
        _, region, *about = v["description"].split(" · ")
        about = re.sub(r"^(Phong cách|Giọng đọc) ", "", " ".join(about))
        basic.append({"name": name, "gender": v.get("gender", ""), "group": "Giọng gốc",
                      "region": region, "about": about})
    top = ["Adam", "Adam bựa"]
    basic.sort(key=lambda v: top.index(v["name"]) if v["name"] in top else 9)
    return basic[:2] + out + basic[2:]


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
            text = STYLE.get(data.get("voice"), {}).get("sample", SAMPLE) if preview else str(data.get("text", "")).strip()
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
            key = json.dumps([job["voice"], STYLE.get(job["voice"])], ensure_ascii=False)
            key = hashlib.sha256(key.encode()).hexdigest()[:12]
            job["path"] = PREVIEWS / f"{key}-{job['mode']}-{speed:.2f}-{pitch:+.1f}.mp3"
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
