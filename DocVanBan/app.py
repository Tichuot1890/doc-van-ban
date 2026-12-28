"""Đọc Văn Bản - đọc tiếng Việt bằng AI ngay trên máy, không cần API hay token.

Chạy: python app.py   (trên Windows: bấm đúp CHAY.bat)
"""
import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.request
import uuid
import webbrowser
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = Path(__file__).resolve().parent
LOCAL = os.environ.get("LOCALAPPDATA")
DATA = Path(os.environ.get("DVB_DATA") or (Path(LOCAL) / "DocVanBan" if LOCAL else HERE / "data"))
EXE = os.environ.get("DVB_EXE", "")  # Đường dẫn file .exe khi chạy bản có cửa sổ riêng.
OUT = Path(os.environ.get("DVB_OUT") or HERE / "KetQua")
DATA.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)
if not EXE:
    # Để bản .exe dùng tiếp đúng thư mục này.
    (DATA / "noi-luu.txt").write_text(str(OUT), encoding="utf-8")

LOG = DATA / "nhat-ky.txt"


BACKUP = DATA / "ban-truoc"
FRESH = DATA / "vua-cap-nhat.txt"  # Có từ lúc cài bản mới tới khi bản mới chạy được.
SKIP = DATA / "bo-qua.txt"  # Bản bị lỗi, không tự cài lại nữa.


def open_again():
    """Mở lại chương trình. Người gọi phải tự thoát sau đó."""
    if EXE:
        subprocess.Popen([EXE], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}, cwd=str(Path(EXE).parent))
    elif sys.platform == "win32":
        os.startfile(HERE / "CHAY.bat")
    else:
        os.execv(sys.executable, [sys.executable, *sys.argv])


def roll_back():
    """Bản vừa tự cài không mở được: trả lại bản trước và mở lại."""
    try:
        bad = FRESH.read_text(encoding="utf-8")
        FRESH.unlink()
        if not (BACKUP / "app.py").exists():
            return False
        for path in BACKUP.rglob("*"):
            if path.is_file():
                (HERE / path.relative_to(BACKUP)).write_bytes(path.read_bytes())
        SKIP.write_text(bad, encoding="utf-8")
        print("Bản", bad, "không mở được, đã trả về bản trước.")
        os.environ["DVB_UPDATED"] = "1"
        open_again()
        return True
    except OSError:
        return False


def show_crash(kind, error, trace):
    """Chạy ngầm thì không có cửa sổ, nên lỗi lúc mở phải hiện bằng hộp thoại."""
    traceback.print_exception(kind, error, trace)
    if roll_back():
        return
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

PORT = 8790 if EXE else 8765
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


def tighten(x, sr, speed):
    """Đọc nhanh thì bớt khoảng nghỉ trước, giống người thật, nên lời nói ít bị ép hơn.
    Trả về âm thanh mới và phần tốc độ còn phải ép."""
    hop = sr // 100
    k = len(x) // hop
    if speed <= 1.01 or k < 50:
        return x, speed
    level = np.sqrt((x[: k * hop].reshape(k, hop) ** 2).mean(1))
    quiet = np.pad((level < 0.03 * np.percentile(level, 95)).astype(int), 1)
    edge = np.diff(quiet)
    keep, at, fade = [], 0, hop // 2
    ramp = np.linspace(0, 1, fade, dtype=np.float32)
    for a, b in zip(np.where(edge == 1)[0], np.where(edge == -1)[0]):
        drop = int((b - a - 12) * (1 - 1 / speed ** 2.5)) * hop
        if a == 0 or b == k or drop < 3 * hop:
            continue
        cut = (a + b) // 2 * hop - drop // 2
        head, tail = x[at:cut].copy(), x[cut + drop: cut + drop + fade]
        head[-fade:] = head[-fade:] * (1 - ramp) + tail * ramp
        keep.append(head)
        at = cut + drop + fade
    if not keep:
        return x, speed
    out = np.concatenate(keep + [x[at:]])
    return out, max(1.0, speed * len(out) / len(x))


def change_voice(x, speed, pitch, sr):
    """Nâng hoặc hạ giọng theo nửa cung, tốc độ đọc vẫn đúng như đã chọn."""
    x, speed = tighten(x, sr, speed)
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
BRIGHT = [(60, -6), (180, -1), (1000, 0), (3500, 2), (9000, 1.5), (20000, 0)]
WARM = [(50, 0), (130, 2.5), (400, 1), (2500, 0), (7000, -1.5), (20000, -4)]
DEEP = [(40, 0), (100, 3), (300, 1), (1500, 0), (4000, 1), (20000, -2)]
FILM = [(60, -10), (130, 0), (400, 1), (2200, 2), (6500, 0), (11000, -10), (20000, -24)]
HORN = [(100, -45), (380, -12), (700, 2), (1800, 6), (3000, 0), (4200, -25), (20000, -60)]


def style(name, gender, group, about, base, hz, speed, sample, **fx):
    return {"name": name, "gender": gender, "group": group, "about": about, "base": base,
            "hz": hz, "speed": speed, "sample": sample, "fx": fx}


STYLES = [
    style("Robot tinh nghịch", "male", "Hoạt hình", "hoạt hình, cao và vui nhộn", "Trúc Ly", 285, 1.05,
          "Ha ha, tớ đây! Hôm nay chúng mình cùng đi phiêu lưu nhé, nhanh lên nào!",
          robot=0.22, eq=BRIGHT, compress=0.25),
    style("Cậu bé lém lỉnh", "male", "Hoạt hình", "trẻ con, hiếu động", "Ngọc Linh", 265, 1.08,
          "Mẹ ơi, con làm xong bài tập rồi! Con ra sân đá bóng một tí thôi nhé!", eq=BRIGHT, compress=0.15),
    style("Cô bé trong trẻo", "female", "Hoạt hình", "trẻ con, trong và cao", "Quỳnh Anh", 305, 1.0,
          "A, bướm kìa! Bà ơi bà, sao con bướm lại có nhiều màu thế ạ?", eq=BRIGHT),
    style("Quái vật hang sâu", "male", "Hoạt hình", "phản diện, rất trầm và vang", "Adam", 72, 0.85,
          "Kẻ nào dám bước vào hang của ta? Các ngươi sẽ phải hối hận!",
          robot=0.12, eq=DEEP, compress=0.3, room=(1.28, 0.21)),
    style("Thuyết minh kiếm hiệp", "male", "Phim", "phim võ hiệp xưa, chậm và rõ", "Thiện Minh", 118, 0.95,
          "Mười năm trước, trên đỉnh núi tuyết, hai đại cao thủ đã có một trận quyết đấu kinh thiên động địa.",
          eq=FILM, compress=0.35, room=(0.4, 0.06)),
    style("Nữ hiệp giang hồ", "female", "Phim", "phim võ hiệp, dứt khoát", "Đoan Trang", 215, 1.0,
          "Các hạ là ai? Muốn qua cây cầu này, trước hết hãy hỏi thanh kiếm trong tay ta!",
          eq=FILM, compress=0.3, room=(0.56, 0.09)),
    style("Đại hiệp trầm hùng", "male", "Phim", "phim võ hiệp, trầm và vang", "Xuân Vĩnh", 95, 0.9,
          "Giang hồ hiểm ác, lòng người khó đoán. Tại hạ xin cáo từ, hẹn ngày tái ngộ!",
          eq=DEEP, compress=0.25, room=(0.96, 0.15)),
    style("Trailer phim bom tấn", "male", "Phim", "rất trầm, dồn lực", "Đức Trí", 82, 0.85,
          "Mùa hè này, một người sẽ thay đổi tất cả. Khi bóng tối trở lại, ai sẽ đứng lên?",
          eq=DEEP, compress=0.5, room=(0.8, 0.11)),
    style("Phim tài liệu", "male", "Phim", "điềm đạm, ấm", "Phạm Tuyên", 112, 0.92,
          "Giữa cánh rừng già, sự sống vẫn lặng lẽ tiếp diễn qua hàng triệu năm.", eq=WARM, compress=0.25),
    style("Kể chuyện ma", "male", "Phim", "chậm, trầm, rờn rợn", "Thiền Tâm Đức", 90, 0.8,
          "Đêm hôm đó, trời không trăng. Bỗng nhiên, có tiếng gõ cửa. Nhưng ngoài kia, không có ai cả.",
          eq=DEEP, compress=0.2, room=(1.6, 0.21)),
    style("Bình luận bóng đá", "male", "Bình luận và MC", "nhanh, cao trào", "Hải Đăng", 160, 1.2,
          "Bóng được chuyền sang cánh phải, một pha xử lý tuyệt vời! Cú sút! Và vào! Không thể tin được!",
          eq=BRIGHT, compress=0.5, room=(0.48, 0.06)),
    style("Bình luận game", "male", "Bình luận và MC", "rất nhanh, sôi nổi", "Adam bựa", 170, 1.25,
          "Ối trời ơi, lao vào rồi! Một mạng, hai mạng, quét sạch cả đội luôn anh em ơi!",
          eq=BRIGHT, compress=0.45),
    style("MC sân khấu", "male", "Bình luận và MC", "sang sảng, có tiếng vang", "Minh Triết", 135, 1.0,
          "Kính thưa quý vị, xin một tràng pháo tay thật lớn để chào đón tiết mục tiếp theo!",
          eq=BRIGHT, compress=0.35, room=(1.04, 0.15)),
    style("Quảng cáo sôi động", "female", "Bình luận và MC", "tươi, nhanh", "Thục Đoan", 240, 1.15,
          "Siêu giảm giá cuối tuần! Mua một tặng một, nhanh tay kẻo lỡ cả nhà ơi!", eq=BRIGHT, compress=0.45),
    style("Loa phường buổi sáng", "female", "Bình luận và MC", "tiếng loa sắt, vọng", "Mai Anh", 215, 0.92,
          "Đây là đài truyền thanh phường. Mời bà con ra quân tổng vệ sinh vào sáng chủ nhật.",
          eq=HORN, compress=0.5, echo=(0.24, 0.35)),
    style("Radio đêm khuya", "female", "Đời thường", "ấm, chậm, thủ thỉ", "Thùy Dung", 185, 0.88,
          "Nếu đêm nay bạn chưa ngủ được, hãy ngồi lại đây và nghe tôi kể một câu chuyện nhỏ.",
          eq=WARM, compress=0.3),
    style("Thiếu nữ đôi mươi", "female", "Đời thường", "trẻ trung, tươi sáng", "Mỹ Duyên", 250, 1.03,
          "Trời hôm nay đẹp quá! Mình vừa tìm được một quán cà phê siêu xinh luôn nè.", eq=BRIGHT, compress=0.1),
    style("Chàng trai miền Trung", "male", "Đời thường", "trẻ, gần gũi", "Quang Sơn", 140, 1.05,
          "Chào cả nhà, hôm nay mình dẫn mọi người đi ăn món ngon quê mình nghe!", eq=BRIGHT, compress=0.15),
    style("Ông cụ kể chuyện", "male", "Đời thường", "già, chậm, hơi run", "Thái Sơn", 105, 0.8,
          "Ngày xưa, khi ông còn nhỏ bằng các cháu, làng mình chưa có điện đâu.",
          tremble=0.25, eq=WARM, compress=0.15),
    style("Bà kể cổ tích", "female", "Đời thường", "già, hiền, hơi run", "Ngọc Huyền", 175, 0.82,
          "Ngày xửa ngày xưa, ở một ngôi làng nọ, có hai chị em rất thương nhau.",
          tremble=0.2, eq=WARM, compress=0.15),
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
    pitch = 0.0
    if not learned(job["voice"]):
        # Giọng chưa có dấu vân riêng thì đưa giọng gốc về độ cao cần đạt.
        hz = base_height(st["base"], audio, sr)
        pitch = float(np.clip(12 * np.log2(st["hz"] / hz), -6, 6)) if hz else 0.0
    audio = change_voice(audio, job["speed"] * st["speed"], pitch + job["pitch"], sr)
    return apply_style(audio, sr, st["fx"]) if len(audio) > sr // 5 else audio


# ---------------------------------------------------------------- cảm xúc
# Mỗi giọng có ba sắc thái: thường, cao trào, trầm buồn. Xem giong.py.
FEEL = {"nhe": 0.0, "vua": 0.35, "manh": 0.6}
TAKES = {"nhe": 1, "vua": 2, "manh": 3}  # Đọc mấy lượt rồi giữ lượt truyền cảm nhất.
SENTENCE = re.compile(r"[^.!?…\n]*(?:[.!?…]+[\"”’')\]]*(?=\s|$)|\n|$|[.!?…])")
SAD = re.compile(r"\b(buồn|khóc|nước mắt|cô đơn|cô độc|lẻ loi|lạnh lẽo|trống vắng|vĩnh biệt|qua đời|mãi mãi không|chia tay"
                 r"|thở dài|đau (đớn|lòng|khổ)|xót xa|nghẹn ngào|tiếc nuối|nhớ nhung|tuyệt vọng|ly biệt|hy sinh|tang|mồ côi"
                 r"|lặng (lẽ|im|người)|u ám|hiu quạnh|bơ vơ|tủi thân|héo hon)\b", re.I)
# Giọng vốn sôi nổi hoặc trầm lắng thì câu thường cũng nghiêng về phía đó.
LEAN = {"Bình luận bóng đá": 1, "Bình luận game": 1, "Quảng cáo sôi động": 1, "MC sân khấu": 1, "Robot tinh nghịch": 1,
        "Cậu bé lém lỉnh": 1, "Kể chuyện ma": 2, "Radio đêm khuya": 2}


def mood_of(sentence):
    end = re.sub(r"[\"”’')\]\s]+$", "", sentence)
    if end.endswith("!"):
        return 1
    if SAD.search(end) or end.endswith(("...", "…")):
        return 2
    return 0


def by_mood(text):
    """Chia văn bản thành các đoạn liền nhau cùng sắc thái: (sắc thái, đoạn, có xuống dòng trước đó)."""
    runs, para = [], False
    for m in SENTENCE.finditer(text):
        part = m.group(0)
        if not part.strip():
            para = para or "\n" in part
            continue
        mood = mood_of(part)
        # Câu quá ngắn thì theo câu trước để giọng không đổi liên tục.
        if runs and not para and (runs[-1][0] == mood or len(part.strip()) < 10):
            runs[-1][1] += part
        elif runs and para and runs[-1][0] == mood:
            runs[-1][1] += "\n" + part
        else:
            runs.append([mood, part, para])
        para = part.endswith("\n")
    return runs


def learned(name):
    from giong import GIONG
    return bool(GIONG.get(name, [""])[0])


def voice_prints(name, base):
    """Ba dấu vân giọng [thường, cao trào, trầm buồn]; thiếu cái nào thì dùng giọng gốc."""
    from giong import GIONG
    base = np.ravel(base).astype(np.float32)
    read = [np.frombuffer(base64.b64decode(x), "<f2").astype(np.float32) if x else None
            for x in GIONG.get(name, ["", "", ""])]
    main = base if read[0] is None else read[0]
    return [main] + [main if x is None else x for x in read[1:]]


def pitch_track(x, sr):
    """Độ cao theo từng 20 ms, 0 là chỗ không có thanh."""
    import soxr
    y = soxr.resample(x, sr, 8000)
    n, low, high = 400, 16, 133
    if len(y) < n * 2:
        return np.zeros(1)
    fr = np.lib.stride_tricks.sliding_window_view(y, n)[::160]
    loud = np.sqrt((fr ** 2).mean(1))
    fr = fr - fr.mean(1, keepdims=True)
    ac = np.fft.irfft(np.abs(np.fft.rfft(fr, 1024)) ** 2)[:, : high + 2]
    ac = ac / (ac[:, :1] + 1e-9) / (1 - np.arange(high + 2) / n)
    mid = np.where((ac[:, 1:-1] >= ac[:, :-2]) & (ac[:, 1:-1] >= ac[:, 2:]), ac[:, 1:-1], 0)[:, low - 1:]
    top = mid.max(1)
    lag = np.argmax(mid >= 0.88 * top[:, None], 1) + low
    return np.where((loud > 0.12 * np.percentile(loud, 90)) & (top > 0.6), 8000 / lag, 0)


def liveliness(x, sr):
    """Giọng lên xuống nhiều hay ít, tính bằng nửa cung."""
    hz = pitch_track(x, sr)
    hz = hz[hz > 0]
    if len(hz) < 8:
        return 0.0
    st = 12 * np.log2(hz / np.median(hz))
    return float(np.std(st[np.abs(st) < 10]))


def best_take(takes, sr):
    """Bỏ lượt dài ngắn bất thường (đọc thừa, thiếu chữ), rồi lấy lượt truyền cảm nhất."""
    if len(takes) == 1:
        return takes[0]
    usual = np.median([len(x) for x in takes]) if len(takes) > 2 else min(len(x) for x in takes)
    fine = [x for x in takes if abs(len(x) / usual - 1) < 0.18] or takes
    return max(fine, key=lambda x: liveliness(x, sr))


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

    def prepare(self, job):
        first = not EXE and not (DATA / f"ready-{job['mode']}").exists()
        job["base"] = models_size() if first else 0
        job["state"] = "download" if first else "loading"
        self.load(job["mode"])

    def synth(self, job, text):
        """Đọc text thành âm thanh gốc. Trả về None nếu người dùng dừng."""
        from vieneu._v3_turbo_engine.rep_history import DEFAULT_REP_WINDOW
        from vieneu_utils.core_utils import gaps_to_silence, join_audio_chunks
        from vieneu_utils.phonemize_text import normalize_to_chunks_v3_with_gaps
        chunks, gaps, moods = [], [], []
        for mood, part, para in by_mood(text):
            c, g = normalize_to_chunks_v3_with_gaps(part, max_chars=256)
            if c:
                gaps += (["para" if para else "sentence"] if chunks else []) + list(g)
                chunks += c
                moods += [mood] * len(c)
        job.update(state="reading", done=0, total=len(chunks), started=time.time())
        if not chunks:
            return np.zeros(0, np.float32)
        base = STYLE.get(job["voice"], {}).get("base", job["voice"])
        original, codes = self.tts._resolve_ref(base, None, False, True)
        base = np.ravel(original)
        prints, count = voice_prints(job["voice"], base), TAKES[job["feel"]]
        if job["mode"] == "int8" or len(text) > 2000:
            count = 1
        elif "part" in job:  # Đọc sách
            count = max(1, count - 1)
        amount, lean = FEEL[job["feel"]], LEAN.get(job["voice"], 0)
        sampling = dict(temperature=0.8, top_k=25, top_p=0.95, max_new_frames=300,
                        repetition_penalty=1.2, repetition_window=DEFAULT_REP_WINDOW)
        size, parts, sr = np.linalg.norm(base), [], self.tts.sample_rate
        for c, mood in zip(chunks, moods):
            if job["cancel"]:
                return None
            part = amount * (1 if mood else 0.6) * (1 if job["voice"] in STYLE else 0.6)
            emb = prints[0] + part * (prints[mood or lean] - prints[0])
            emb = (emb / np.linalg.norm(emb) * size).astype(np.float32)
            # Câu thường của giọng gốc thì giữ đúng nguyên bản.
            plain = not mood and not lean and not learned(job["voice"])
            how = (original, codes, codes is not None) if plain else (emb, None, False)
            takes = []
            for _ in range(count):
                if job["cancel"]:
                    return None
                takes += self.tts._infer_chunks([c], *how, 1, sampling)
            wave = best_take(takes, sr)
            parts.append(wave * 10 ** ((0, 1.5, -1.5)[mood] * amount / 20))
            job["done"] += 1
        audio = join_audio_chunks(parts, self.tts.sample_rate, silence_ps=gaps_to_silence(gaps))
        return np.asarray(self.tts._apply_watermark(audio), np.float32)

    def speak(self, job):
        self.prepare(job)
        audio = self.synth(job, job["text"])
        if audio is None:
            job["state"] = "cancelled"
            return
        if not job["total"]:
            raise ValueError("Văn bản không có chữ nào để đọc.")
        sr = self.tts.sample_rate
        job["state"] = "saving"
        audio = shape(audio, job, sr)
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


WAITING = []


def run(job):
    WAITING.append(job)
    with READER.lock:
        WAITING.remove(job)
        if job["cancel"]:
            job["state"] = "cancelled"
            return
        try:
            READER.speak(job)
        except BaseException as e:
            traceback.print_exc()
            job.update(state="error", error=explain(e))


# ---------------------------------------------------------------- mở sách
MAX_BOOK = 100_000_000
NUMBER = (r"(\d+|[ivxlcdm]+|một|hai|ba|bốn|tư|năm|sáu|bảy|tám|chín|mười|nhất|nhì|cuối)")
CHAPTER = re.compile(rf"(chương|hồi|phần|quyển|tập|bài|chapter|part)\s+(thứ\s+)?{NUMBER}\b", re.I)
SPECIAL = re.compile(r"(lời (nói đầu|mở đầu|tựa|giới thiệu|bạt|kết|cảm ơn|tác giả|nhà xuất bản|người dịch)"
                     r"|mở đầu|dẫn nhập|vĩ thanh|kết luận|phụ lục|ngoại truyện|đoạn kết|prologue|epilogue)"
                     r"(\s*[:.\-].*)?", re.I)
END = tuple(".!?…:;,\"”’»)")


class Html(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "blockquote", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
    SKIP = {"script", "style", "head", "title", "rt", "rp"}

    def __init__(self):
        super().__init__()
        self.paras, self.buffer, self.skip, self.head = [], [], 0, False

    def flush(self):
        text = " ".join("".join(self.buffer).split())
        if text:
            self.paras.append((self.head, text))
        self.buffer = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            if tag == "br" and self.head:
                self.buffer.append(" ")
                return
            self.flush()
            self.head = tag in ("h1", "h2")

    def handle_startendtag(self, tag, attrs):
        if tag not in self.SKIP:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        if tag in self.BLOCK and tag != "br":
            self.flush()
            self.head = False

    def handle_data(self, data):
        if not self.skip:
            self.buffer.append(data)


def open_zip(body):
    try:
        z = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile:
        raise ValueError("File bị hỏng, không mở được.") from None
    if sum(i.file_size for i in z.infolist()) > 1_000_000_000:
        raise ValueError("File quá lớn.")
    return z


def from_txt(body):
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = body.decode("utf-16", "replace")
    else:
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = body.decode("cp1258", "replace")
    lines = [x.strip() for x in text.splitlines()]
    return [(False, x) for x in lines if x] if not wrapped(lines) else join_lines(lines)


def wrapped(lines):
    """Văn bản bị ngắt dòng cứng: nhiều dòng dài gần bằng nhau và không kết thúc câu."""
    full = [x for x in lines if len(x) > 40]
    if len(full) < 20:
        return False
    return max(map(len, full)) < 130 and sum(not x.endswith(END) for x in full) > 0.6 * len(full)


def join_lines(lines):
    out, buffer = [], ""
    usual = sorted(len(x) for x in lines if x)
    usual = usual[int(len(usual) * 0.8)] if usual else 0
    for x in lines + [""]:
        title = bool(is_title(x))
        if buffer and (not x or title or is_title(buffer)):
            out.append((False, buffer))
            buffer = ""
        if not x:
            continue
        if buffer.endswith("-") and buffer[-2:-1].isalpha() and x[0].islower():
            buffer = buffer[:-1] + x
        else:
            buffer = f"{buffer} {x}".strip()
        subtitle = (out and buffer == x and CHAPTER.fullmatch(out[-1][1].rstrip(" .:"))
                    and len(x) <= 80 and not x.endswith(END))
        if (subtitle or x.endswith((".", "!", "?", "…", "”", '"', ":"))) and len(x) < usual * 0.85:
            out.append((False, buffer))
            buffer = ""
    return out


def from_docx(body):
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
    z = open_zip(body)
    try:
        root = ET.fromstring(z.read("word/document.xml"))
    except (KeyError, ET.ParseError):
        raise ValueError("File Word bị hỏng, không mở được.") from None
    heads = set()
    if "word/styles.xml" in z.namelist():
        for st in ET.fromstring(z.read("word/styles.xml")).iter(w + "style"):
            name = st.find(w + "name")
            if name is not None and re.fullmatch(r"heading [12]", name.get(w + "val", ""), re.I):
                heads.add(st.get(w + "styleId"))

    def text_of(node):
        if node.tag == w + "t":
            return node.text or ""
        if node.tag in (w + "tab", w + "br", w + "cr"):
            return " "
        if node.tag == fallback:
            return ""
        return "".join(text_of(k) for k in node if k.tag != w + "p")

    out = []
    for para in root.iter(w + "p"):
        text = " ".join(text_of(para).split())
        kind = para.find(f"{w}pPr/{w}pStyle")
        if text:
            out.append((kind is not None and kind.get(w + "val") in heads, text))
    return out


def from_epub(body):
    z = open_zip(body)
    names = set(z.namelist())
    try:
        box = ET.fromstring(z.read("META-INF/container.xml"))
        opf = next(e.get("full-path") for e in box.iter() if e.tag.endswith("rootfile"))
        pack = ET.fromstring(z.read(opf))
    except (KeyError, StopIteration, ET.ParseError):
        raise ValueError("File EPUB bị hỏng, không mở được.") from None
    folder = opf.rpartition("/")[0]
    items = {e.get("id"): e for e in pack.iter() if e.tag.endswith("}item")}
    locked = z.read("META-INF/encryption.xml").decode("utf-8", "replace") if "META-INF/encryption.xml" in names else ""
    title = next((e.text for e in pack.iter() if e.tag.endswith("}title") and e.text), "")
    out = []
    for ref in (e for e in pack.iter() if e.tag.endswith("}itemref")):
        item = items.get(ref.get("idref"))
        if item is None or "nav" in (item.get("properties") or "").split():
            continue
        path = os.path.normpath(os.path.join(folder, unquote(item.get("href", "")))).replace("\\", "/")
        if path not in names:
            continue
        if item.get("href", "") in locked:
            raise ValueError("Sách này có khoá bản quyền nên không mở được.")
        page = Html()
        page.feed(z.read(path).decode("utf-8", "replace"))
        page.flush()
        out += page.paras
    return out, title


def from_pdf(body):
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(body)
    except pdfium.PdfiumError as e:
        locked = "password" in str(e).lower()
        raise ValueError("PDF này có mật khẩu nên không mở được." if locked
                         else "File PDF bị hỏng, không mở được.") from None
    pages = []
    for page in pdf:
        text = page.get_textpage().get_text_range()
        text = text.replace("\ufffe", "").replace("\xad", "")
        pages.append([" ".join(x.split()) for x in text.splitlines()])
        page.close()
    pdf.close()
    if sum(len(x) for page in pages for x in page) < 40 * len(pages):
        raise ValueError("PDF này là ảnh chụp hoặc bản quét, không có chữ để đọc. "
                         "Hãy tìm bản PDF có chữ, Word hoặc EPUB.")
    # Bỏ số trang và dòng đầu, cuối trang lặp lại.
    edge = {}
    bare = [re.sub(r"\d+", "#", x) for page in pages for x in {*page[:2], *page[-2:]}]
    for x in bare:
        edge[x] = edge.get(x, 0) + 1
    often = max(4, len(pages) * 0.2)
    lines = []
    for page in pages:
        page = [x for x in page if x]
        for i, x in enumerate(page):
            near = i < 2 or i >= len(page) - 2
            key = re.sub(r"\d+", "#", x)
            if near and (re.fullmatch(r"[-–\s]*\d+[-–\s]*", x)
                         or edge.get(key, 0) >= often and not (is_title(x) and i < 2)):
                continue
            lines.append(x)
    return join_lines(lines)


def is_title(x):
    if not x or len(x) > 110:
        return False
    if SPECIAL.fullmatch(x):
        return True
    m = CHAPTER.match(x)
    if not m:
        return False
    rest = x[m.end():].strip()
    # "Phần hai của câu chuyện là..." là câu văn, không phải tên chương.
    return not rest or not rest[0].islower() and not (rest[0] in ",;" or len(x) > 60 and x.endswith("."))


def split_chapters(paras):
    paras = [(h, unicodedata.normalize("NFC", re.sub(r"[\x00-\x1f\u200b\ufeff]", " ", t)).strip()) for h, t in paras]
    paras = [(h and len(t) <= 160, t) for h, t in paras
             if t and not re.fullmatch(r"mục lục\W*", t, re.I)]
    found, title, lines = [], "", []
    for head, text in paras:
        if head or is_title(text):
            found.append([title, lines])
            title, lines = re.sub(r"[\s.…_]{3,}\d+$", "", text).strip(), []
        elif title and not lines and CHAPTER.fullmatch(title.rstrip(" .:")) and len(text) <= 80 and not text.endswith(END):
            title = f"{title.rstrip(' .:')}: {text}"
        else:
            lines.append(text)
    found.append([title, lines])
    key = [(m.group(0) if (m := CHAPTER.match(t)) else t).lower() for t, _ in found]
    chapters, above = [], ""
    for i, (title, lines) in enumerate(found):
        if not lines:
            # Dòng mục lục thì bỏ; tên phần lớn thì ghép vào chương ngay sau.
            if title and key[i] not in key[i + 1:]:
                above = f"{above}{title}. "
            continue
        body = "\n".join(lines)
        if not title and not chapters:
            title = "Phần đầu sách"
            if len(body) < 60 and len(found) > 2:
                continue  # Chỉ là tên sách ở trang đầu.
        chapters.append((above + title, body))
        above = ""
    if above and not chapters:
        chapters.append(("Phần đầu sách", above))
    single = len(chapters) == 1
    out = []
    for title, body in chapters:
        pieces = pack(body, 15_000 if single else 60_000)
        for n, piece in enumerate(pieces, 1):
            name = title if len(pieces) == 1 else f"Phần {n}" if single else f"{title} ({n})"
            out.append({"title": name[:200], "text": piece})
    return out


def pack(text, limit):
    """Chia text thành các đoạn không quá limit ký tự, ưu tiên cắt ở chỗ xuống dòng rồi tới hết câu."""
    units = []
    for para in text.split("\n"):
        if len(para) <= limit:
            units.append(para + "\n")
            continue
        for part in re.split(r"(?<=[.!?…])\s+", para):
            while len(part) > limit:
                cut = part.rfind(" ", limit // 2, limit)
                cut = cut if cut > 0 else limit
                units.append(part[:cut] + " ")
                part = part[cut:].lstrip()
            units.append(part + " ")
        units[-1] = units[-1].rstrip() + "\n"
    out = [""]
    for u in units:
        if out[-1] and len(out[-1]) + len(u) > limit + 1:
            out.append("")
        out[-1] += u
    return [x.strip() for x in out if x.strip()]


def open_book(name, body):
    stem, _, kind = name.rpartition(".")
    kind, title = kind.lower(), ""
    if kind == "txt":
        paras = from_txt(body)
    elif kind == "docx":
        paras = from_docx(body)
    elif kind == "epub":
        paras, title = from_epub(body)
    elif kind == "pdf":
        paras = from_pdf(body)
    elif kind == "doc":
        raise ValueError("File .doc đời cũ chưa đọc được. Hãy mở bằng Word và lưu thành .docx.")
    else:
        raise ValueError("Chỉ mở được file TXT, Word (.docx), PDF và EPUB.")
    parts = split_chapters(paras)
    text = "".join(x["text"] for x in parts)
    if not re.search(r"\w", text):
        raise ValueError("Không tìm thấy chữ nào trong file này.")
    letters = sum(c.isalpha() for c in text)
    marks = sum("\u1ea0" <= c <= "\u1ef9" or c in "đĐăĂơƠưƯ" for c in text)
    warning = ""
    if marks < letters * 0.03:
        warning = ("Chữ trong file có vẻ không phải tiếng Việt, hoặc dùng phông cũ như VNI, TCVN3 nên sẽ đọc sai. "
                   "Hãy xem kỹ dòng trích ở mỗi chương trước khi đọc.")
    return " ".join((title or stem).split())[:120] or "Sách", parts, warning


# ---------------------------------------------------------------- đọc sách
BOOKS_DIR = DATA / "books"
BOOKS_DIR.mkdir(exist_ok=True)
BOOKS = {}
BOOKS_LOCK = threading.RLock()
BLOCK = 1500


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for tries in range(20):
        try:
            return tmp.replace(path)
        except PermissionError:  # Phần mềm diệt virus đang mở file.
            if tries == 19:
                raise
            time.sleep(0.1)


def keep_book(book):
    with BOOKS_LOCK:
        write_json(BOOKS_DIR / book["id"] / "book.json", {k: v for k, v in book.items() if k != "live"})


def load_books():
    for path in BOOKS_DIR.glob("*/book.json"):
        try:
            book = json.loads(path.read_text(encoding="utf-8"))
            if book["state"] == "running":
                book["state"] = "paused"
            BOOKS[book["id"]] = book | {"live": None}
        except (OSError, ValueError, KeyError, TypeError):
            traceback.print_exc()


def running_book():
    return next((b for b in list(BOOKS.values()) if b["state"] == "running"), None)


def add_book(name, body):
    title, parts, warning = open_book(name, body)
    book = {"id": uuid.uuid4().hex, "title": title, "warning": warning, "state": "new", "error": "",
            "created": int(time.time() * 1000), "folder": "", "settings": None, "live": None,
            "parts": [{"title": x["title"], "chars": len(x["text"]), "about": x["text"][:140].replace("\n", " "),
                       "pick": True, "file": "", "seconds": 0, "wave": [], "blocks": []} for x in parts]}
    folder = BOOKS_DIR / book["id"]
    folder.mkdir()
    write_json(folder / "text.json", [x["text"] for x in parts])
    keep_book(book)
    BOOKS[book["id"]] = book
    return book


def brief(book):
    picked = [x for x in book["parts"] if x["pick"] or x["file"]]
    return {"id": book["id"], "title": book["title"], "state": book["state"],
            "done": sum(bool(x["file"]) for x in picked), "total": len(picked), "created": book["created"]}


def book_view(book):
    view = {k: book[k] for k in ("id", "title", "state", "error", "warning", "settings", "folder")}
    view["parts"] = [{k: x[k] for k in ("title", "chars", "about", "pick", "seconds", "wave")}
                     | {"file": bool(x["file"]) and (OUT / x["file"]).exists(), "lost": bool(x["file"])}
                     for x in book["parts"]]
    live = book["live"]
    if live and book["state"] == "running":
        view["live"] = {k: live[k] for k in ("state", "part", "percent", "left")}
        if live["state"] == "download":
            view["live"]["mb"] = max(0, models_size() - live["base"]) // 1_000_000
    return view


def safe_name(text, limit):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    text = " ".join(text.split())[:limit].strip(" .")
    return f"_{text}" if re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)", text, re.I) else text or "Sách"


def start_book(book, data):
    picks = data.get("parts")
    settings = {k: data.get(k) for k in ("voice", "mode")} | {"feel": data.get("feel", "vua")}
    settings |= {"speed": float(data.get("speed", 1)), "pitch": float(data.get("pitch", 0))}
    if (not isinstance(picks, list) or settings["voice"] not in NAMES or settings["mode"] not in MODES
            or settings["feel"] not in FEEL            or not 0.5 <= settings["speed"] <= 2 or not -6 <= settings["pitch"] <= 6):
        raise ValueError("Lựa chọn không hợp lệ.")
    with BOOKS_LOCK:
        other = running_book()
        if other:
            raise ValueError(f"Đang đọc cuốn “{other['title']}”. Hãy tạm dừng cuốn đó trước.")
        for i, part in enumerate(book["parts"]):
            if part["file"] and not (OUT / part["file"]).exists() and i in picks:
                part.update(file="", blocks=[])
            part["pick"] = i in picks or bool(part["file"])
        if not any(x["pick"] and not x["file"] for x in book["parts"]):
            raise ValueError("Hãy chọn ít nhất một chương để đọc.")
        if book["settings"] != settings:
            # Đổi giọng thì đọc lại từ đầu chương đang dở, các chương xong vẫn giữ.
            for part in book["parts"]:
                if not part["file"]:
                    part["blocks"] = []
            shutil.rmtree(BOOKS_DIR / book["id"] / "work", ignore_errors=True)
        title = " ".join(str(data.get("title") or book["title"]).split())[:120]
        if not book["folder"]:
            book["title"] = title or book["title"]
            name, n = safe_name(book["title"], 80), 1
            while (OUT / (name if n == 1 else f"{name} ({n})")).exists():
                n += 1
            book["folder"] = name if n == 1 else f"{name} ({n})"
        book.update(settings=settings, state="running", error="")
        book["live"] = {**settings, "state": "waiting",
                        "part": next(i for i, x in enumerate(book["parts"]) if x["pick"] and not x["file"]), "percent": 0, "left": 0,
                        "cancel": False, "done": 0, "total": 0, "base": 0, "started": 0}
        keep_book(book)
    threading.Thread(target=run_book, args=(book,), daemon=True).start()


def stay_awake(on):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


def run_book(book):
    live = book["live"]
    try:
        stay_awake(True)
        texts = json.loads((BOOKS_DIR / book["id"] / "text.json").read_text(encoding="utf-8"))
        jobs = [i for i, x in enumerate(book["parts"]) if x["pick"] and not x["file"]]
        clock = {"spent": 0.0, "chars": 0}
        for n, i in enumerate(jobs):
            after = sum(book["parts"][k]["chars"] for k in jobs[n + 1:])
            if not read_part(book, i, texts[i], after, clock):
                book["state"] = "paused"
                return
        book["state"] = "done"
    except BaseException as e:
        traceback.print_exc()
        book.update(state="error", error=explain(e))
    finally:
        stay_awake(False)
        try:
            keep_book(book)
        except OSError:
            traceback.print_exc()


def read_part(book, index, text, after, clock):
    part, live = book["parts"][index], book["live"]
    work = BOOKS_DIR / book["id"] / "work"
    work.mkdir(exist_ok=True)
    title = part["title"].rstrip(" .:")
    # Phần chia theo độ dài không có tên thật, nên không đọc tên lên.
    intro = "" if re.fullmatch(r"Phần đầu sách|Phần \d+", title) and len(text) > 200 else f"{title}.\n"
    blocks = pack(intro + text, BLOCK)
    for b, block in enumerate(blocks):
        path = work / f"{index}-{b}.npy"
        left = sum(map(len, blocks[b:])) + after
        live.update(part=index, percent=round(100 * b / len(blocks)))
        if clock["chars"]:
            live["left"] = round(clock["spent"] / clock["chars"] * left)
        if b < len(part["blocks"]) and path.exists():
            continue
        del part["blocks"][b:]
        live["state"] = "waiting"
        while WAITING and not live["cancel"]:
            time.sleep(0.1)
        with READER.lock:
            if live["cancel"]:
                return False
            READER.prepare(live)
            began = time.time()
            audio = READER.synth(live, block)
            if audio is None:
                return False
            sr = READER.tts.sample_rate
            audio = shape(audio, live, sr) if len(audio) else np.zeros(sr // 10, np.float32)
        clock["spent"] += time.time() - began
        clock["chars"] += len(block)
        audio = np.pad(audio, (0, int(sr * 0.45)))
        peak = max(float(np.abs(audio).max()), 1e-4)
        tmp = work / "block.tmp"
        with open(tmp, "wb") as f:
            np.save(f, np.round(audio / peak * 32767).astype(np.int16))
        tmp.replace(path)
        part["blocks"].append({"peak": peak, "size": len(audio)})
        book["rate"] = sr
        keep_book(book)
    live.update(state="saving", percent=100)
    join_part(book, index, work)
    keep_book(book)
    for path in work.glob(f"{index}-*.npy"):
        path.unlink(missing_ok=True)
    return True


def id3(title, album, track):
    def frame(kind, text):
        data = b"\x01" + text.encode("utf-16")
        return kind + len(data).to_bytes(4, "big") + b"\0\0" + data
    body = frame(b"TIT2", title) + frame(b"TALB", album) + frame(b"TRCK", track)
    size = bytes(len(body) >> k & 0x7F for k in (21, 14, 7, 0))
    return b"ID3\x03\0\0" + size + body


def join_part(book, index, work):
    """Ghép các đoạn thành một file MP3, mỗi lúc chỉ giữ một đoạn trong bộ nhớ."""
    import lameenc
    part, sr = book["parts"][index], book["rate"]
    top = max(x["peak"] for x in part["blocks"])
    total = sum(x["size"] for x in part["blocks"])
    enc = lameenc.Encoder()
    enc.set_bit_rate(128)
    enc.set_in_sample_rate(sr)
    enc.set_channels(1)
    enc.set_quality(2)
    enc.silence()
    folder = OUT / book["folder"]
    folder.mkdir(parents=True, exist_ok=True)
    digits = max(2, len(str(len(book["parts"]))))
    name = f"{index + 1:0{digits}} {safe_name(part['title'], 70)}.mp3"
    tmp, level = folder / "dang-luu.tmp", []
    with open(tmp, "wb") as f:
        f.write(id3(part["title"], book["title"], f"{index + 1}/{len(book['parts'])}"))
        for b, info in enumerate(part["blocks"]):
            x = np.load(work / f"{index}-{b}.npy").astype(np.float32) * (0.92 * info["peak"] / top)
            f.write(bytes(enc.encode(x.astype("<i2").tobytes())))
            level += [float(np.sqrt(np.mean((k / 32768) ** 2))) for k in np.array_split(x, max(1, len(x) // (sr // 4)))]
        f.write(bytes(enc.flush()))
    tmp.replace(folder / name)
    level = np.array(level)
    wave = [float(k.mean()) for k in np.array_split(level, min(160, len(level)))]
    part.update(file=f"{book['folder']}/{name}", seconds=round(total / sr, 1), blocks=[],
                wave=[round(100 * k / (max(wave) or 1)) for k in wave])


def delete_book(book):
    if book["state"] == "running":
        raise ValueError("Hãy tạm dừng cuốn này trước khi xoá.")
    BOOKS.pop(book["id"], None)
    shutil.rmtree(BOOKS_DIR / book["id"], ignore_errors=True)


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
load_books()


# ---------------------------------------------------------------- cập nhật
ALLOWED = re.compile(r"(\w+\.py|index\.html|version\.json|requirements\.txt|CHAY\.bat|HUONG-DAN\.txt"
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
    if EXE and files["requirements.txt"].split() != (HERE / "requirements.txt").read_bytes().split():
        raise ValueError(f"Bản {info['version']} cần bộ cài mới. Tải tại github.com/{REPO}/releases/latest")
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


def online_version(timeout=8):
    try:
        info = json.loads(fetch(NEWS_URL, 1_000_000, timeout))
        info["newer"] = number(info["version"]) > number(VERSION["version"])
        info["skip"] = SKIP.exists() and SKIP.read_text(encoding="utf-8") == info["version"]
        return info
    except (KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("Thông tin phiên bản trên GitHub không đọc được.") from None


def install(files, version):
    """Thay file chương trình. Nếu lỗi giữa chừng thì trả lại bản cũ."""
    backup = BACKUP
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
        FRESH.write_text(version, encoding="utf-8")
    except OSError:
        for name, body in old.items():
            if body is None:
                (HERE / name).unlink(missing_ok=True)
            else:
                (HERE / name).write_bytes(body)
        raise


def update_at_start():
    """Có bản mới thì cài luôn trước khi mở trang. Không có mạng thì bỏ qua."""
    if os.environ.get("DVB_UPDATED") or os.environ.get("DVB_PORT"):
        return
    try:
        info = online_version(4)
        if not info["newer"] or info["skip"]:
            return
        info, files = read_update(fetch(ZIP_URL, MAX_ZIP, 60))
        install(files, info["version"])
    except (ValueError, OSError) as e:
        print("Chưa tự cập nhật được:", e, flush=True)
        return
    print("Đã tự cập nhật lên", info["version"], flush=True)
    restart(0)


def restart(port):
    os.environ["DVB_PORT"] = str(port or "")
    os.environ["DVB_UPDATED"] = "1"
    open_again()
    os._exit(0)


# ---------------------------------------------------------------- máy chủ nội bộ
PAGES = set()
SHOW = []  # Hàm đưa cửa sổ của bản .exe lên trước.


def quit_when_unused():
    """Không còn trang nào mở trong 5 phút thì tự thoát để trả lại bộ nhớ."""
    unused = 0
    while unused < 30:
        time.sleep(10)
        unused = 0 if PAGES or READER.lock.locked() or running_book() else unused + 1
    os._exit(0)


def quit_browser_version():
    """Bản .exe và bản CHAY.bat dùng chung dữ liệu nên không chạy cùng lúc."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:8765/api/version", timeout=1) as answer:
            if "history" in json.loads(answer.read(1_000_000)):
                opener.open(urllib.request.Request("http://127.0.0.1:8765/api/quit", b"{}"), timeout=2).close()
                time.sleep(1)
    except (OSError, ValueError):
        pass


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
            return self.send(200, VERSION | {"exe": bool(EXE)})
        if url.path == "/api/update/online":
            try:
                return self.send(200, online_version())
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if url.path == "/api/books":
            return self.send(200, sorted(map(brief, list(BOOKS.values())), key=lambda b: -b["created"]))
        if url.path == "/api/book":
            book = BOOKS.get(q.get("id"))
            return self.send(200, book_view(book)) if book else self.send(404, {"error": "Không tìm thấy cuốn sách này."})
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
            if "book" in q:
                book, n = BOOKS.get(q["book"]), q.get("part", "")
                parts = book["parts"] if book else []
                file = parts[int(n)]["file"] if re.fullmatch(r"\d{1,6}", n) and int(n) < len(parts) else ""
                path = OUT / file if file else None
            elif "id" in q:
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
            if running_book():
                raise ValueError("Đang đọc sách. Hãy tạm dừng cuốn sách rồi cập nhật.")
            if not READER.lock.acquire(blocking=False):
                raise ValueError("Đang đọc văn bản. Hãy chờ xong hoặc bấm Dừng rồi cập nhật.")
            try:
                install(files, info["version"])
            except OSError as e:
                READER.lock.release()
                raise ValueError(f"Không ghi được file mới, bản cũ vẫn giữ nguyên. ({e.strerror})") from None
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(200, info)
        threading.Timer(0.5, restart, [self.server.server_port]).start()

    def import_book(self, size):
        if size > MAX_BOOK:
            self.close_connection = True
            return self.send(400, {"error": "File lớn quá 100 MB nên không mở được."})
        body = self.rfile.read(size)
        try:
            book = add_book(unquote(self.headers.get("X-Name", "")), body)
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self.send(400, {"error": f"Không mở được file này. ({type(e).__name__})"})
        self.send(200, book_view(book))

    def book_action(self, action, data):
        book = BOOKS.get(data.get("id"))
        if not book:
            return self.send(404, {"error": "Không tìm thấy cuốn sách này."})
        try:
            if action == "start":
                start_book(book, data)
            elif action == "pause":
                if book["live"]:
                    book["live"]["cancel"] = True
            elif action == "delete":
                delete_book(book)
                return self.send(200, {})
            else:
                return self.send(404, {"error": "not found"})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(200, book_view(book))

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        if self.local() and self.path in ("/api/update/check", "/api/update/apply", "/api/update/download"):
            return self.update(size, not self.path.endswith("check"), self.path.endswith("download"))
        if self.local() and self.path == "/api/book/import":
            return self.import_book(size)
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
            if self.path.startswith("/api/book/"):
                return self.book_action(self.path[10:], data)
            if self.path == "/api/show":
                for show in SHOW:
                    show()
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
            feel = data.get("feel", "vua")
            if not text:
                return self.send(400, {"error": "Hãy nhập văn bản trước."})
            if len(text) > MAX_TEXT:
                return self.send(400, {"error": "Mỗi lượt đọc tối đa 200.000 ký tự. Hãy chia nhỏ văn bản."})
            if (data.get("voice") not in NAMES or data.get("mode") not in MODES or feel not in FEEL
                    or data.get("format") not in {"mp3", "wav"} or not 0.5 <= speed <= 2 or not -6 <= pitch <= 6):
                return self.send(400, {"error": "Lựa chọn không hợp lệ."})
        except (ValueError, TypeError, AttributeError):
            return self.send(400, {"error": "Yêu cầu không hợp lệ."})
        job = dict(id=uuid.uuid4().hex, text=text, voice=data["voice"], speed=speed, pitch=pitch, feel=feel, mode=data["mode"],
                   format=data["format"], state="queued", done=0, total=0, error=None, file=None,
                   seconds=0, cancel=False, started=0,
                   preview=preview, path=None)
        JOBS[job["id"]] = job
        if preview:
            # Mỗi giọng chỉ phải tạo mẫu một lần cho mỗi tốc độ và chất lượng.
            from giong import GIONG
            key = json.dumps([job["voice"], feel, STYLE.get(job["voice"]), GIONG.get(job["voice"])], ensure_ascii=False)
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


def main(ready=None, show=None):
    """ready(url) được gọi khi máy chủ chạy; ready(None) nếu chương trình đã mở sẵn."""
    logging.basicConfig(level=logging.WARNING)
    server, again = None, int(os.environ.get("DVB_PORT") or 0)
    running = None if again else already_running()
    if running and ready:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(urllib.request.Request(running + "/api/show", b"{}"), timeout=5).close()
        return ready(None)
    if running:
        if not os.environ.get("DVB_NO_BROWSER"):
            webbrowser.open(running)
        return
    if EXE:
        quit_browser_version()
    update_at_start()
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
    FRESH.unlink(missing_ok=True)
    threading.Thread(target=quit_when_unused, daemon=True).start()
    if show:
        SHOW.append(show)
    if ready:
        ready(url)
    elif not os.environ.get("DVB_NO_BROWSER") and port != again:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    main()
