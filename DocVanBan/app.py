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
# Mỗi giọng có ba sắc thái: thường, cao trào, trầm buồn. Xem GIONG ở cuối file.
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
    return bool(GIONG.get(name, [""])[0])


def voice_prints(name, base):
    """Ba dấu vân giọng [thường, cao trào, trầm buồn]; thiếu cái nào thì dùng giọng gốc."""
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


# ---------------------------------------------------------------- dấu vân giọng
# [thường, cao trào, trầm buồn] của từng giọng, tạo từ bộ giọng VieNeu-TTS v3 Turbo (Apache 2.0).
# Chuỗi rỗng nghĩa là dùng giọng gốc. Để trong file này vì bộ cập nhật của các bản cũ không nhận file .py khác.
GIONG = {
    "Adam": ["", "AKwoQeWqrrwZvDC7yK5UNDOubEEYvPw8Nz1FOJg5iqOAP5VBvb1hOYqyQzCVvJO+Lq3mvrm9hEFoMP6w1LCbvpO9izw9sYvApzTdL0C4dr20tci8zLsCuFW7XT+zugS90bifPgs9QzWEQPo0VS6wvaa50rxxsmVAK8AuO1W3ZbbutjA08C1au248LT00vAA4UzlTNzG9T6yOwBM4PEHvO42yqzr1vwYys7wDvNS3aTyQuEKuxDynrXi9pL0Qtc6+xDszuIO2wrg9M+c22r4kOjm5xbspN+1A1L3ZOFfAPrwBuRS3mLeHP0DA/rzRwKUu3zhUuE488LKMvmOsoMBLOSXCr79ZwH61sr7MQTe+xChRONfA/z0Dw3hB0LkeuUXAyjvqMjc3BrqMIYrA2r9VPRND3iyUtnM2KqnnPME9q7+xvlo3BUKHwJc9WUFXQpi8wTQwObK1Nb6KwGu7ZrkkPMU7N8H6NRi4470QvoY6izARQBs8ALzHNKKsMrVPPDS8", "grXkQHbAkrk1PFm5W75FNv48+rgwuQ9AiDGNNgU/6rkRM2hAEbf7L8K7orjouC+/VblCvpm/2ThiuaPBf8Ayv+zDz6dHPdfCNTl1vGa2RTgQPbu7irjdOMm86a/IOMY7Vz37Nyk/kbBANOy4J7GguBI0Or+ct2M4ZbrtO7I3ObU8uSG9jrGFMOO37rsEs/c8cLuoP2G+jjzfv867HDHxOae4QLnTOXM5pbaAsso6or3Gu7LAeT+hLTcwST2VOH7AQLDvui+8LzKKriMuAyknNyHBbjqmvR0wELzGPNU0Jzjavx7A47w0OSy+ZryMxLa4eD24pDBAuLicvvy7C78Kuc66NL6sKfcuP7z5PBbAr7vquhHCIC+DwME/A7x8NF25DjhoP/hAuD5VMxLD1b/ROENAnbO/O/k/mjh8OFA95rYkPDyn8j08wv620D6yPjqvZTHDOoM13jqQQOuzwLkytlY7GrnQPN++rL64wW1BNjZsuIs4Qbuiwua/s75cpNOw"],
    "Adam bựa": ["", "dLyMP+69mjXBNlq0irA0KvA0na2Tuf2vJbpOOi88j6iysD8/O7k4t2wxOy0nsBe5MbnXuUS82rDZOfm59b0Avo/BtrY0O8S1GDqCvfA53LmuOI23DryBKO64ib1AwFe3oCuRNgK84zNVPW048rshvAU5tLtGvrg7gbzIPiaxXTfGniI+0rMruyQ9QjB9slY40TUct2a62rEcvWm5pjQIPDI9VT3QLx07Ga4MvMMw5zvxuaa66zYOOS28Y7wLOXrAKa0QwFW6nTF6NdC4t7cJPho1oDsmv6+xBTTKOBK7UrhQvAq7tbavMwK4B8H0wIE08zwuvIc9Q71nwHi7J8BON6W8C72/vPO0/L3FQhyxQ6kIuR28HragwtY48DitqhcbTTk2uEA5S0E4LinARsBGQAc6mCz1OQ49j7pVtLYwWbb7u1E6fTEQwR21RjgaOnwyuTnFrN8yEiSjuSW93zlMtsS5y7caOJw1bcCFLSE6JpmHtI09JDXsuqi8j7vQvAs4", "Qr44OTwy+75btY05oDhtwIepsi0uv6Ix4rNLtfm0CzJmLZA95SkDvAC90qWPOZU1dbyGumy1bTxXQNE8LTYBwCA19LfWvB++VzPPtDu/GjkouMCrRTCqQKC3o7/9Pj61gLf2LTE8HzQaQDe2RLNgrl+zecCCvr84ZLuSON43WLXIuM29+TZ4vMG25Dn3utQ6S7fpOCS9dblRtVG7QLvPO3++gDgosLo9nrjlvss9dz2tvdu5GDSDOC+xlLgouRS8/Lzfufc51jkzubEn9z+LOs6857nzOMQ7yDwuuuS9QDdCvPO5q7LKuuG5s76Tvp0/0Dv/v348wbyMvmu8V7lLtfe0ZrbhsQo/o67JNAq5TUFXtCG/qDfgvSs8Y7nbsQotJihuOLyt1D0YK7e+OL//PHBAzTr/MBC4rMJjNIKwlzgfodm0cTLVuhK3Oj2XPPIvWzYjN9Etfz6gM0zAH7zMvOO89SH+vd27T71uMPE9qjY9uUwykrcqtk+vRSuguui8"],
    "Robot tinh nghịch": ["", "Crrxun+wG0BkOtCxkjr+uBY8+zKBN6Y1zjvHPc0wOLxXNrcwgD4Rr/G96b25L9szS77EMVCv6rCeNa24/rt7tv21irKZNhPA+L1TtTiumTSPGpe7oa3rqcU4sTicvAC5iKMaqDK8tDKzOmA0CbivNRWy/zo0sXc3X7uhrGq6XLrXONY6DLanNj03yjrsuPw/RigkPXS8t7eQORcxckAFsSk8zLnBvFI4/Tzfuhy7HbTEsl2xlTQgPj68FTm0MyjANb56vK04JkB7vSU407w+Oz+4VblvuQY9dDphrnY3Qzjothe7gyZuLVu4+LSUOsa1li8svyqwGrwowRE4gMAKPBS+Jb0wu4AxobyYOH28Kz5JPCe5YruKuea0MMHBuQo5FTfuueM8Sz6+PSK60L8+Pwosrj2oNpEyNjWYtXO43D6YvLC09TpowfO75zqEvYI4ajxCPQcpdTh3u8Y4W7ulPqOxmblFMkAu5bROMoC6JijaLbe0CrK6vWa6OTQGP2U1", "U7VeNey7tLumPK634bWFOD22tD0/MYE4ijwMtqw88bnCQA2nVTvCotK1Jr/pON07775FvDc2cLIhtmC6JLtoLKc2Ma0MKoK+eLjoMBu8ajuAs/+5VLTQPXCsmj76O5m1jbaROea1xDkiuRy2trOoMhJBYTWHMPArF77pPlK8q7EYPtCxP68qvfSyXrETuvk4tDXNPJW/UzvVNXe9bSRIsa06s71/OM0NXK5HtjI69zzRsx69SzZUOi69Mz7cvqmwgMB/ODQ6Lz0vtcm7kzolQCC/7rccNKo+QLuHLdy9L0DUMZe2Zbu+vSi8Taz4urQ7gbWOvV2rc64tOX64OzgbNguxOr6cnlk57DbStYW7Zj9xOySh4rz3OZM7JrhsvNIsrS8FswM9VbRYOau7Jja5Op43H7Xjphy9Lj3sNSg6gD7Uu2m6MThktGvAyT1RPcm2lrx6QFU62zWKP8CvXzuFN1u4LzTOuQ+9VbpptMkmIjqcvB4tSLfDuji8b72DPvIt"],
    "Cậu bé lém lỉnh": ["1iwSvOKsizs1O7q5KTaVsPU0Xq4OtIg8wTxLujc3WKjtuEMzLr4avJi4UL5btA66yr4rPA+6gDh6OXg7nr0QvbMsFDC+OA6+ZbTwuS65cDwdsDa+JbkAOZssd7xNvOq1Qi6rN769IzxbN3E8PT4YNU+xOT2YNiyyDbpivEDAMRwgt0I5KS2bln89LzTNuWIzFLphrMm98jnut829UTOUveQ5WbxPK4S34C/jOCaxwbgyPDi3XTSIPS2zKD7vLvXAUbwYOkE7Dj/2NU0xBrzJKlg2Rz4huOq4Yzz9OZY1SKGmKQ23jjfgNyy9l7dKL5m0WT1uvT+dnjgHvbumKLyKMuq9O79/uxesHsDKPBC8izUQQPO97TzeuNq1T70lw6Q9ELsMOdmzqUFMNIO4oMDcPcM1rj/zu9E00LRIwQS0ajOLuoK2Wz/iv6c8gj8eui4p6ayoLvy3ZjVvN/osOTokOBMpSL07tsC4kitjNXclx7rTOK22uDZqtA+wq7nELXO8", "6qAlujM3QDgHPGK2freosx01VawuuE02CDzWvMg2Dbn7MoCy2TVYv9y9uLtfsUq3NrjMMo28pDA4PIo6B73uuj65LDkKMU2+ubwxNGm+0SFYORG+6rl9O4MxzbATNWgtrLO6OBa7WzhAOKo8STkVOmQ2Qz4IOfk+rr7Vu6W/NbwavYU6Z7V0tGQxfD0uvBo82rOTs9O9YLg6vRI0njyuvPctQLzevIU3bLoKuLw4IbwPrLe4wbFkPAG8qj+HLf3A7bLMNcQ4kT5pNIU1cbfuNN2tX7hduTu7+TxdOmewGLB8sdKzzTpHPLy9G72Bq3W6STx2ugG72zUAvo6p5r7INeu4pr/kuBG0H7/bOli4jjIXQH/ADDqnt964IL7GwGM6HDdoPIG5u0EGuHq5Vr9LPW846D+Nua2sZ8BEwDI44DvnwJS7FjxRwJE8xz4QuLi4zbE5N0qyMzsNNjY42StVOJG4k7wqtCQz7i8iOJKzk6K8peo3zzejrHK8MjYwOkGx", "YrY4sBK6bq4qNxK337mYNVQ3WzUlMqIvkT9vvk40KrLXNbu4UL1xwN2xT77MNWS4A7k3JL+87jI2ODg5BbwWvPWuGzvPu0y9gr2Rr+O5TDYLute+Z7uHOJq4q7vKOPa3BTgbOSm1x7q/OUM60zvYM3U+sDuAPP05trcxtu6/cbyHuxg0LDozuLw8QzGrrNSupDNZtW6/xC5Sude2izQFug408LrTJpG2SK9RpJGzgCstvFS/WTpjPGS9JEG3tDnA5LhTOjs64jZ7t4075zGoPwLAcRnxukI8Gj10OPW5YbBFODq5arMbtFW+lb1puq+7ekAov32lWjy5tL+zJS1ruWS08MBTuGK1Kr19Ovy/jzlkPwq+fjustpKw4ryEwSc6wCh2OpgzCj/Jsk7AQL0ZPlQ5wz4MuEGzr7qmvzs8Xy50v1W6FT7avLE5RzzxIMG806uCPFmwgjs3Pok4ITnHOke0/rXlt727+bykM12cy7T/rs42mq8hs428NLzdMQG3"],
    "Cô bé trong trẻo": ["EzqAtuS7RD6lN4y2DLbVKEY1FzgVsps4ojeNLPuwXLYkqKQ9sTcatwk097tyNPq4UbVaOtczBzmVsM85Z7H0wKOxwLYVrNg2WaBvt1o9LDjlpKk4+TQlOL891TyjvV4xlToKOxQqbrRbJaA9cjwuOzctQTgoPIY2jb7QPnKvsbVUOqq2TrUPsdc7a7xOpuU6FLFkOy6/Zbm/uBe5Iiamt9A3M7ExvGc56bEktgs49LgOsXq7N7WXuIg0izteNgPCP7/kuig6GD6juG80SrRYPKWzFD50u/q3ODFKOGK3hzYesbi/hjfkpuyw0DkKPQc0LjsNuuqtTryxuog4iTAnPm6/IsDJt0i+WbgpM4e7Xrx8OLm1ki+ivaa6oLn4wJ4xA7SSOsE6NT4FOAo0z78mQkE5Wjq0t6o5LzFOvAY4Tzy0u843bD1Rwd68zT1buNU0wzASOUM3NDsHuuwku7XUPogzsDG0u56kajcstmK+0LdQM3K+Hzg0vMo14rVZPaC7", "TramtAU5njP8PFW30rllNAItGDZGuS42Z7gEuHYnarpVO583JD4uvxe55bcrIZG/ObTvLoOwhTS3NaamJb5VvnC27KzHORu7kC3dOz21cruiOsS+Z7oiOBw5QT33u1u5dLtJLZa96C2eMhJA0bOCNPEyyja3paA4XLcPOqm1a7dPOIs4F7ELJwA6ATs6OIg9WDizPLC8GLmbuHo00z54rB0/szcBvBY7bb3pubI5rrnYqoi4b7jHOhWtqT3suAzCJL0rNGk6HD8xu1E3wbtlM6q5nbfYuH+7ljDDuX21R7MztiyzpzgePiq4o6+ZrjAtujubtrs22bjsvT8t+by6Ptm/NL55s7a5i7zEOwyxzi3WPdm9PCMcEuKypb+5upa4FS4ENVK2pz/tNOWytMHvQNWzST6RLNCxhLmDvqY1yTsqv0erBjrOwCuxYz30Oie3qDyNNeu6xDeNuiS4yTBysnO8u7qLNvGxPCY9uTW5OTWXLsSxpjz2tjYzMTsPPp65", "ADhLtLy5P7ENM/avVLo5N1q8DziRLHqiqTpZvPasRbkSPdo68jslvnm7M8CpOWu4A7p8NpO5Q7MwttW86bXxv24zxytBt667Or87MVUufLe3uSEvFzKjOVU4tzjwNwU3HreqNxy1oi/otd07wDzeONw8qz0XPlk9ybzuPqAzvLrVOl8zo70MN6I/AbLBOGC36DoZO7G9PLZAvMq6VLvduSc6LbcRvQK2x7kTvZ41L7n3uKm5NzsIMKA2nz96twu/0MCiMWQvtLmtLRY2NjkkQOi+kjJ/vSe3mjGGMvm4ez6+PL29d7wovIy46btdNIGnJTjXuL+y17gYKZM9qbCQPSy7IcCJPLW8lrvHOAa1PjHEPCW9QzWjtGs1qL0FwHq3pbKzPmI41zlssNy6p72lP4M6gDlFu5AzVbtzvjE+pTlxuVG2Yj0TrbC+IzomPB+6+LNFPEM02jomN9mvMqyaNSc5kDjVq2q0dy8mNne8mbaTvCG7Baf8u+Ex5bh4PUS7"],
    "Quái vật hang sâu": ["Mr13v8OeaMHVL5a63T7QwACsnkF1waW3LDz3tKmxizR7uY8+mLx2v4+xxDk5Ooy9dzy2Ov64cTglugU/87quO3M2YzZqPCXBxbEEPlE7Zb3fOcu5eL7Qm9m5fr5ms/A2QzzpsD48d7jRQgo2oD1fuOs9jLz6vKW35cCuNqO5lrwTPEA2wLePtAY25zbHvBW+ErycPr2+9rjCuc6+vbY5QoYtQr3Ww2E7/bsZwXSxXTwRv904i0CfPta8b7RYvBq7dMDeuDc5VzEruNo+0DZpPa+oJrrnPXZBIj76OPW9/TIMuk7A3LaEtbzBVkEFumk0LTRutDO3Gq8FsQG7bLp7Oxw0fb2qvU2oWD0pPOqzwD0JPZW+i776wFM2RLV+uq0+hrZvOzy9Fj5gPVLBo8B+tXZAZ7yeumSmnLziPrA9wD7aO+w6PkCauLs/gEBGPGmziLzqtDc/izBitIjAbj6eOQC/u7Wnu6MxAr9wwDo8JT94vwVBX7nbwIU7yr99OWu3", "s7p2vTC/SsCuNT686jz/vVM85EBZvSK8mzzMtpU1oTXyPFVApMA0wHoydKhgK0u6wTx9POG7BUDaubA+w63UNjA+aDyxNOK/XKyHOOqsQzXDO+G/QC5duh+/xSQ9uMo82TzRq2o888CKQa43hDo6tt87BMAZvSO9RripNAW8W7D0mIg22bs1tSys4raROPir9bpcNZe9d73vu668hrwyQjk7R8CpwIA3q73dwTg/2jpvwFExaz9wQZDBUbfxMO29s7wGv4I/jjwIvCywWzlJMbq8Wb5js11DskCkKa6/GK/ztjvA7L2duEq+JD7ivjo4OK1kuVA7ULE7uxe8+axvu+y9UjUYvLYw5Dt+P4M0Bz09PB++rranvcU8ND8oPjy6I7iEM9u680D+OrrAdMBxvI5ASbB/vfi/s7uUsLCvAUEtOmc64zniuRg7+z9AO5Y0+Lvnva89xDCqsvy9ST6tt1i2oqr7uk05HbwRxEk83D17vVE+Fb9zwpw/qL2TO5uu", "irm/uNQ6KcBxPLu9pjvlvmG0wkCSv8ut/DWJMfO86rh8uChBeL7hvzI9sz2stPC81DnrOqU4B7FnvSM+vb1QOxE4KrYEPUTAiDTWP4k/9L7AtVy7abxyoIC+I8HfNJc1MLPutJQ9PbgnQaU3gTkAtp49arISuGg8bcC1PX+xIb3vOuQxnrwpPLA0pzl0vHu+471UNEi/071XJX+5ObTEPJ28LDVCxPyyHqwtwUOw1zfSviI4Dj/pMtS9oDnvuq29qb0otaSqJCvMNcJAZTQpQRK8GrpkPdpArjzWtw7Bu7ZlvFe/Qrstumm/8j9fvCM6zzhAuAW7Eii1Mqy/PrdAPC05WLyTthAvUkA2PQywFz9PPW673r9sw7Y9Qrzkv9Q+2DOpPzy4Cj9cQLm/FbycvM9AKTRhsZc81bh7QCI+RzwfOBQ9ZzxhwYpCUT6aNyo8cr1/Mr0+Fjn3N/a9ykBoNi/Br7qhuVGzgrvqumU+2Dz3va4987zsv886Yb5DPQ+4"],
    "Thuyết minh kiếm hiệp": ["", "KcAzQVy+xr3/NYG7K7wruO07dzxsNWu6qEDvPPU8nL78OggyYDbst1u78DYumpm8IbjBNL64izy6Ogs79bkrvI/AIzsfOxy+aL7+ttK0JTMCsx68ITKQNUm0bLUoudq0GS97sios7bfGtSU9fDS0sg87wL1qupguurhOPbgwHTBrt3+4GbOkOSs7xLOCwKU5n8CXPGrAxr5MMN+/lkDyKwBAO7U9PV8xbrBvv7QxvD0dv3S3GT1LPhi7dbS6LbG5Ejh1vLg0Iz1NLIC2VLR9PbQ0mLDYOWo7JrW2t2LA7boyoJcskLKPPA65t7hBwNOyDjwwvUw2mTJCv002J7lht9okf7oJv8Av1bW/Qcm6jTtBMqK+ajdFwBqo4LzavQi9FzsztYWt3zR9v6DANcHPMMoyJDvFoysxuLqUNnWq2Tceuqi8vzPGwVo5VDcJPvKzDbvfN6e82DKjMeKywbukp7Q7crxguUO5B8AYvoy6xzyuO/M5nb9jwDszoDcqsVc4", "Pb19sJw8mr8MsvghATtnuyI92DXquh6sZTzYNH27xjaRvDC4XTbMvCe8Gb3YOOm+Ebvurx837bmJM+s30bo+OpAuqrzBOiG/bLz5Oje0l7Hsupq4yjmcPpCkVr/fPM81E7g3Oa0xkzVzq8g9FCx8OYw5KbvGvliwFMC1P5Uqxrg6tA25gjwOPhy4fDzdvskujb2+QB/ADLw7PCXAyjiPOFg4eLoDt34iujdDwIg0nTkhwAk8Dj0KPDGq2r7EOWW69L3Otnk7SD46rhI6HTGPPjO1RLj5OgpBPTz8NoG/ADcWuv+8VLV6KKHBILkGvr6yDDqAvnq8pb2/uTc3p76XOLI7QaUKuYI+HLHfN5W2wz0ZPevAJ7nwvvCsFcAHvow6Iz6wLnkvbzZ6sY3Ac8AItNU6PLIQOOo2dbSKNCc0ermstDO7jz0AvDQ34y5qPBU5IDVVOP8wcz3HOxC48rgKsBK8vLyVvZO9ocFRnks8zzsHPgUn578nvsm4DTUlO6S6"],
    "Nữ hiệp giang hồ": ["4i9zOWW2QDwdtm80O7CZNU87E7jrtfE8LD4bOtc4ir41P5Q1qTbqvGc3RrpYwIg5lb4vPwS6AjmRskG8xbutvZw15TifpNS+obxBtjq1TDo7uVomqrkquTG9crK/QAe+LTi8OSe8A7dbQDiwlD4dOz4tdbfDN2AslLpJPHO1fb2orCm53jdns/uwIT2fq8ovZTmZPnO8bzSLtx0bKLEYuj+3Z7J1uGG43Bzetzc1urElM3e8ijWKNBU8dj3WLcelpbliMRg/rS0suCI88CGoPAK6W7OVukhAgjNwPLC1PyBdvVW6cjaoOCyyP7l8rXwwcLUPub8xiLcaMxu8jDlPO0G98L91u3Q2yL8bPIC2hrREPae7y7ZQrcEyDrYYOBs8w7akPN89hK0hN5K12ri7MkMoqboSM4+8LzeGuPqpC6JePHI+ej5iOB245zjwM/e+abqjtgGnVLqPQaQ4XrazMZy2s7hrvXe5RDRSt2w5yrHyvGE4ELi9Ox25d7wzNAE8", "QralOz81XDzgt0WuNyZHPoo7kC7cuLY4CTwXujU4FLwsPu8tzjxEtDsxgblgvbU5ar2HPd+49jqwMwY0K7wMuW81lC+NNbK+T8BSuLWyNzYQuOm4qBvqMja+Aj30P0y8Fjx/PNe88Ld6PqEyITyeOpY6NLVOPB43wcCNN0K5G7mptUK99DUtufa1gTwyu+As/LajPPy7kTCZvF60rDl8NIQ1M7fbugA2CDgmtdaz/DiqJne9nTGPPG46kjeLOEK2ObtarWU+YDpUuLo7BYxJOPY3ISz4KWo4tTuZO9y6FLO5us6kaDS6OQu947jZtD46DjhHvqE2Xb5Dt2m4TCvGtUWyfcBwuwc5TL0uPUYyhjA7PinATrsfuDi6miAEudszWTBQOZVAUDiHOne+LL1sN8A9ObTbsay5WjbDveg2162euYs8xz4/vQW1XznGuV28L7bCNmw4grQtQMKvtrQBPfC6Eb1yti67GjRRM2UiszapMgQ5cLrqMnq8VbbTOpA6", "XbxSNhuoDTtztUE0aL3vsNSqqzBiJYo98DplsBkRBb0JOiS0AzSFupwoa7qztQC5Nr+FOMq/2j4ZMui2PzZtuyupWbF1sVO4nrxoKuKz7Tbttgy6O7u/tAu+5bbiPRq6iLBwOrWlJCe1PJIzMj0drwlAiLs4tyg2Rby4PIuocLw4ODe1zjmRtD26Ujy7tAkySDM/OhW7XTR4vQC4ejgEOOo5NzhmvJqwUryttvE3Hrd8N7298zTWPRo1Cj5ern63dbNPtJc/hDdivPY3nTu2O6+85Lbat1ZCwbKbO2W5kDZ6tr68UT0OrEG7Obmhueq5hzFxuJGxdLTbtWK/07Bbto249b+As8MglL0rOhC5LDysPl2/PTfuKUowKzR9t8E6SLzOPPg5ljZELMm4X72otLgz1ynCKja6zDX8rjK9ITlxMPY9wzkvtmCwaT+dsXnATL3xLLe1a765Pvu5QTTCtp69dr2cvpS7fLCZrdQ67Dk5vDk9lrjELqe5iLyoKDk4"],
    "Đại hiệp trầm hùng": ["Vb+/OIa2IbnJvg0+W7WhvZG83jn1wKS5yTyuOW89dsATv0M4XzvGuQg6VregNWk2mMHuOny95UKcvFg9ED3QvH+xRrr7uY+//LkMu+Q/BcEuvYC4uLsDOSws/8HzPjS5ab4utvm4Za08RDY2Zju1IT5BecBGwMum88ODPpgyNbgcuoK720S/vze8cD7Buny5WsRzPfTBnrzAuWC+cDD7QnJAO7k+uN+4Y7zJw3w0JUCrwj3AZj6wQuTAhqnFtnu6maNlupZAjTonPF0tgzy1PQ00V71dP19CU6oyPLK8/jFqwau9PrnBMwK/9DYiwHQ4ujr9tFlCJsCNvsmwTDCxv/I0nbzVvfa2rLI4Oqs9hrCuvFXC7Tbnvm234TmTwLVAST2TPQu2DT77OArEZ8FXvtlAlLqSt741HcDNqs27XTx4uBBAXr1exPC92rafPBW85r0tvS6+LLTWPSbAjih6vb2xiMIIu1M0p713PcQ+wDk1w3xCUr1Hw4C//75TKeM9", "qsEtQGeyjzfCvXdANb7/vGKyWj1ssY68ET6KPYFAlcFMsyi5XrsHv4E2Prgev3+1171St+3BvEOOw+S67Tc9vWXAtDfrtRTCM8Eevk84Cr8SOak5ML9Fw7jA17i7OO64HDxfvjS0acJANJc4HTlCvrc5hbwmwL47fL5bQKk+jrVluOk0uUK5tgGzLLqQOHhADr9IOeXCgr1SvyC7mDyhPW9AwDwbwAEmzbrHwR+ylz9TwCHB3Ti2QdvCgLPHPSK84kCwuso8KLOCNmG3f73XPn612MDOJ45EhMGwr866s8Ccv7c1TjxyPjHAgzcywDk51jRfvqo/BsFjw7G7xjgFux42JbpCwJk1VL4pPQ81Lb/cuMHCvz6yuAg1YrDovhU93jXPuEU+/zt4ud/CPsPnvTs9ULD4OQu58sBxNjawczoCuRZBPahexK23jzmmPNi+O714PNfAha7YNdC+crs1wOY1gcE0vHs65cBGusYm5jaLv3lARLpVwre9q7wJPiNC", "xrS4PdI8AsGJMeg4TC9gv3e+kzwlwTi3GjwNrjK58rqou/U+dT3DvUo/OrOMQG6bmL0EPeS+NTCotbMxkLr2ONs9K7yZObbD1b3bOD0u87x0v3m6zqinQpUxVb8cOHk+Srp6upc4X7QrRK26IDbNPGBBQcDYs4q6bsQZOyeyX8GvNUjB6UF1uken/TzBvWO+QcU/QEvBesA9uPvBYzvDQPs6RLwTwkA4tb3Fw4+8Hjvkvp42ND1WPhy85rpBMb/A2MJdtPFAmTwGPQJABUBWQCQ8wLRPQc5BNzheOCvCpjrUwK3BdLnpOYrCj0HevyE6LjLpvbk12LqlsvC9vDoMu687/K7fu1o+WLEFPp09Kji4P0LCXbDgwE7AjrtuwYZBebHhPgnBAjohO5nCxcHNutJBoDHMu0A0LLa4PYo+YD+RtDQ6ZiGIwMG6AK5hO188A7/CtIk3Mj4pvALALrHNrhU8KsCdvo46ELy6PBVAfjjfwnZA78ELwJykTbhZo3o3"],
    "Trailer phim bom tấn": ["", "Wrk1QHa7SrmoOA6zwCrPvSs3Zqy7OWG8kDZhPke2R8CDOB84b7UHvcE5MDmVugC6R7gtq2U5lTJzrAq1/rouvBm+H7h6OEfAiL54vBK9Lbmmteq8yTqdNhO8V7qfOzA8HzBzvFik/rvMOFypepgptgwwEbfQvfI3FbyuN1G4tzlGvDy2B7aZPD86Y7oFuwlBSr03OhC9zLv0OPm7nz4bu306PDoTr7c6izUsvPsy8DpYvxq73DLuO8s4zbr8s1G8qaqvuHY9YD9uMCoumryhPBwtDC/UueY9rLcdM0jACLsTugmrLjOGNpG0Nrq8v+c7dTssvWI8PLeXvVi8tLl3NPu57bhdvaExybxuPa06pzixsIm49jXqvlGwuLvMttW3mjhPurU7ZSuivCk0k77dPG0z8DnDNpO0ZLCwuGi5IDP0JaWrQjybvxUxX7goPOGtv7IYrPq86jiVqBM5qbFxLO87U7ntuA66QS81ttoxTLVYNjw4cbp0vYezdbOiM4s5", "bLVYNPQ3qMAhte6vUrbfvWWutym+vAGzsSgPMZe5gLrosW21sjxfvBs5jTMiOzK6PbziuZ2tGDcxMncn3bRiqmc14bpiN+O/ejaIOKadprlJvAy6wrQ9PHA2EcAnP+U5Pbw5ti21pzNOQCs8mzFtNLc6L7ppvFOoab9fPMs30beJuCK5+TwQOPK4qjyYqWi5uL5rPMa+OL+ntm7Aujg9OSS1ji4dstK0ZZp4wYw8p67pv4KvwDrwNNe6OLngNEq5h7xOuiI5lTxAKBw5DjqUPfO0ea41Oo89SbX+rYW9KzAdvU2wGK9OM47ALTDDvx8917KuuSE59LwquRS2Kju2sBY7TqVturA42q4VN+sy1zjjK0a9ri1iwE25ILYyvAA9rDh5PDW42jReON++5bwKtlo02TQMNWcz271JNeol2THFLgc25zqtvKUy5DU/N5QvzrWjMpe6VjiIO965yTBDtGm0fL77udu7crlcMKM88aystCQ6Q7yYvZS7erkaL/6x"],
    "Phim tài liệu": ["S7xbQLu4r7YYugE6qTmyvpi44LU4tqM8TjSUPAU45CowOR85X7sFvGivEjK3tEg1prAzN/23cTp0vDu8tbnis+S+FiwcsFO8YLz9tZi9Yjp3QFuworAJuvC4GrixPTG7WT9ksSc9cr2vNrK3iTIovmy6SL3avTGuUb5OOkI2aLgbqzw0LbuDr4CyDDE6Nho/PDctP0HAQr0iuKmzmzdktfIyJj7Eu5Y+/C21L4k2HC0svMm5NTp6sEG4l7aqnpu4SjzmuEEukDxcIUE1MbcoOIW1RbXVMzw87L7/Mp+5obukvvK1pTZ5P4e4ELVQv3swvjBAuCg4Z7bSKQs3BzqjMpC/O8AiweO577wzO+22CzwJPK+ztjk5u1myxrlgsJk+cjTEOvA8FbhKOvwtncDBPfc+VDEuOkE2BTCvvbQ55LjeNccoz0BPvWA1gD4APA+9CrK4vfy8JbQwOTK1Ejxrtr0opbjdvKO3zTGHuekrebxas707FbO1tVC4zq3nN0c5", "K7lnQKc3Ui7yvIus4T0Xupm1XrrauI052LIiPaI1262BOr4/qTWPN2E4xLRPLlKzG7S6ONq56DabsPu72LokpFa+eS21NaC9M7qjtgu4WrkGO3a7jzigOiwxEDt9PD65Ajw5PC84A7smQPe1D6IWuWS7M70ru3Y4Xr85pJ00/Lk1NVC+abAgu/spwzS5NBIu+rm8P5i+JLbuuEy3Lzwzthg5vi2Rvhc89DRzLz+00jy/uSQxFDU8vOCwHb0QNVW8L7abvNkyNz0Bt7Ix4jBPOrY0Fam+M+U1FLqoPKS6871zvgS3ITXEPdS8sLC2wIM6ujfLvEA8kbJ0tJ0yC7nTM0+9rr5DwdowtL+dO52wBz7UOB+8JLV4wGy2BTMQuTM3QTgNOCRARLHpODK1rL2jQFJBdiXnrTM02Cz9uIo4ib3dOWkxFEESv8O28TmoPAm8cDVYs5ysg7e3sCE2UTcAsey1kr7puie7F7h6PFU4+7mfKJ0yzbk4uNm4bDnKNt01", "drylPe24jrwcvD87zKJkvqu38TOtvAs6njSgPKu3F7dktmy3rq1VwB40v7SOs3o5RLsbNq61uj9BvRG68TjEL767drK7OtS7r7thpRe3ka9aJxy+PrwHuEe+pL0BPm+5MDE4u008jriAPg65abDVtjQ4iLU2tbA3XsCgPGg4+LfPuvYz2DxmtmW9rzjjuLc8s7ToPfS+57Qvs9i8BSa9u1G8tjt9u8Q4wbnatH86dbipvgW7rzxeOm+75zB/sjS8OjlHtKs7rD3Ruesv5LHROQe4rDqhOZ4/EbsQOBkvUTj/voGu1DbROGerBLCtv14vyDU9HlQ6NbnRO1K45jc+Nym8i7vLvKe4NrsMNyE8kjzfOzy5wz1jvjkwu7L1tExAo7hBOrA5LDjuPnm4xr17tlJAyrO4OX+p7bpFssg6Fyu8OAc5q7aNvog1NECCO0KlObxbuh29nbZQO8C+DDxguKOxX76HvEO6M7Kou5A8dLu8u1A8fr0nvo6ygrw5OtU1"],
    "Kể chuyện ma": ["", "dr2DOnq3KrvpuwMiqTYYPFc5sEAOuXy3yDkNPf4+1LihNgc8Jr7Ls8CyiLgFLs+8C7sqtju/rT+7t9O1n7yqMwa+HbezMcW0uqyqnKQ5gb+mOOa6ZLz1t7m8t7EpOQ2tkrI1OVE42rpZQXi6KDqEscQ47L1Iuys7cbtzPna2mjs2vAQ6ry1cses89TwZtIeshrddrOO+gjuJvHDASj5ePoa5jbvXuJy1NbWVrCU0Ij5hvhi6azUOPVDA3b9RPaTApTYewBkxezsaNBS5aTaMQG+9Grsosrs+VbfdPMW+iywovPa2ArsbP82927i3vgu37T4nuaQ5wjmHvkYyiL9EO02vUr4Gv0esvb2oPirAEzmYuE7A+T2vwsQ+HTxcOCG6SjynNJU6cTlvM4TAfsAAPNM5fqxvO+WtrLq2siE8xbgbNDW03j8lvGc6QzyzPJo6Nj8yp624W7t8sEu8n7MgN4o3tLiavPu7tL47vBE8rx9POqA5Y7x+t9YzCbd9qdU4", "grxcNJA7rr9EPHS5E7c7PWM6tkDOvQE1hCsRPC08tbziP+46wb7DudU6Zbo+uPq83znvu326UDXHuDK3OrzDuMozAjYVvJa40DWKs+UzkK72PES7T7d3Of/Bf74aQFk4N7XRuZs9sr7SPfS4Zzr9NEGu1SFzu687SbqWOPA7jDbXr1u7eLnsOVa4sznXNng65DADPxy9dbfZJizBs7X1O983cCtKueg1mba1t/M+yTSTvf67k7QNPXm3u76nOIW8ZTQywPm6jzgKteusITiWQDvBSbxeOBFAsrTduDG6djk0uM82h6oGLvy5OLkCwYk/sDeou9E6Bb4/vh7AISzPN0E8gLwTti0/ML1QNcu+gTv9rH65j6/BvqI/Ubm5rfK5+jkSOY1ArjNEPhHCK7wbPPU9NjcZr7688Ly4uxk8Ua7KOra28z3usXU4JztNL0o5LjEUOnq0ujuqPhs5d7xhvFW5Aao8vImqMcB6wK4++7LgtgU8h74uwcy1+K5atVA8"],
    "Bình luận bóng đá": ["", "rbfiPVu0RTiLudg3Vr0kOdU6dbmRtKE6cTmZOZw4Tr2dPJg2Ijn8tKepv7nNtS+7G70+OTa6VLmsMhC5ubrSvue4L7s1O5e+wLw1OFiqUTTLN8O4Ezc+PGIzjDPHrbmeOKGfOdC4cjymPUK1fDPbpo077720Mt83mrwJp3S4vC5rvSi0VzyntZI5OT7jsNE5zLyvQO++CLasuOi8NT2TOMs3ZygkrbI077R6vMK6cj1+ujw0KbI0NhK4Yr4Lt5GwM7ZcunUwOT3vNNe597jhNek8LrjXNbw4dLbmO6y+17QztBW0ZzXDNyW6MS1Ov1c6xSh7vVG1Uro6vve3+b1BsNgoxLu+uYg8Krr1NwO2gTsass+ytSmAt5y34KUSvOCyBDsLL4k/Jbh+L6u8uLrrPaM84zljNhO1OZpStCe1UppOuTUoIEDtvUa62SWiPBYicLgDMOewWjEePc069rgUPoM4x7wzu3/AWrrJKty0mTP4LN6zHiDkt+i8rq9fPWQ3", "zrv9MV26J7eju820dL6Pu0A02DfmrJQpazl3NKMxCcCntJsgsilUvPW15rv/Ooy+mL4/vEi+1DspvF+w1DahJ+q6X7kGthGu1TMKOuM0Gi78tT2w57j4Kkm40LrVPLm23bbjsvG2gjR1OTkxGDo0ukI/brdYvI24c7gGPJqxR7cstBAwrjxns1+6hKedsn08FLM1PWy99i+huRm8nDt0Pee5UTkEt/esELymv1K057lhvuu7dTZMO7y0zjkeusq4pS6ssX879TlUvMy5vjg9LsK9CruANZxASrSRNsG3nTc9uVW26TYKsKW6bDJgvls0qjLtu4Avw7oavoa+nruUqi83EL17OVU4VzR1NKm7WD53Nwi9AjqBqVk5QrNPu5A517mlOdU35DrOtee+tL3yu6A6yTlMNgK7jLlGMAy3iDwot8o9eTgau2A4Vj5OOP67sbxvonO65TIfPVW6tjhvN7S8I7ysuG++irlksHA2OToFotk7WTfSvPC537m0Ovi4"],
    "Bình luận game": ["", "dLyMP+69mjXBNlq0irA0KvA0na2Tuf2vJbpOOi88j6iysD8/O7k4t2wxOy0nsBe5MbnXuUS82rDZOfm59b0Avo/BtrY0O8S1GDqCvfA53LmuOI23DryBKO64ib1AwFe3oCuRNgK84zNVPW048rshvAU5tLtGvrg7gbzIPiaxXTfGniI+0rMruyQ9QjB9slY40TUct2a62rEcvWm5pjQIPDI9VT3QLx07Ga4MvMMw5zvxuaa66zYOOS28Y7wLOXrAKa0QwFW6nTF6NdC4t7cJPho1oDsmv6+xBTTKOBK7UrhQvAq7tbavMwK4B8H0wIE08zwuvIc9Q71nwHi7J8BON6W8C72/vPO0/L3FQhyxQ6kIuR28HragwtY48DitqhcbTTk2uEA5S0E4LinARsBGQAc6mCz1OQ49j7pVtLYwWbb7u1E6fTEQwR21RjgaOnwyuTnFrN8yEiSjuSW93zlMtsS5y7caOJw1bcCFLSE6JpmHtI09JDXsuqi8j7vQvAs4", "Qr44OTwy+75btY05oDhtwIepsi0uv6Ix4rNLtfm0CzJmLZA95SkDvAC90qWPOZU1dbyGumy1bTxXQNE8LTYBwCA19LfWvB++VzPPtDu/GjkouMCrRTCqQKC3o7/9Pj61gLf2LTE8HzQaQDe2RLNgrl+zecCCvr84ZLuSON43WLXIuM29+TZ4vMG25Dn3utQ6S7fpOCS9dblRtVG7QLvPO3++gDgosLo9nrjlvss9dz2tvdu5GDSDOC+xlLgouRS8/Lzfufc51jkzubEn9z+LOs6857nzOMQ7yDwuuuS9QDdCvPO5q7LKuuG5s76Tvp0/0Dv/v348wbyMvmu8V7lLtfe0ZrbhsQo/o67JNAq5TUFXtCG/qDfgvSs8Y7nbsQotJihuOLyt1D0YK7e+OL//PHBAzTr/MBC4rMJjNIKwlzgfodm0cTLVuhK3Oj2XPPIvWzYjN9Etfz6gM0zAH7zMvOO89SH+vd27T71uMPE9qjY9uUwykrcqtk+vRSuguui8"],
    "MC sân khấu": ["FbmdPMWu27hLpei5lDG2te27hT6hur8tnz0lNYg527SDsE65c7OXs5GzYrp0Iki8Q7xLLFO1TjbjuXS6VrNWNQ22tjIcpb2z1rVCOnY7Va68uI0o8jaTulK7e7YxPP63H7xUK6Ktw7KTsNM587POMpk9NaEqvUK5CK36Pe+3PLwRr9aurTuFM2614jTUuc4yii7LPI++a7PcOEu3RSxqO3w2XbY5tEQ4B7uXuhsuETfivBK79jLvOnO2NTs2vWK6HzxGOm89/js0vdkxBLQ1OrG6F7knMEM96Lg+Oe63SDiDu9S6wzelOHm+lTcXu5S01z1HtD4vJbXotustWLRsMoS877scwKOxLLWRmLu8iT0KPta81jhDtoU4PLLwuCM+L7yjNQQ9TDqOr8W+Nb3gt3g9FLLPqca2rrsMuu8uwjpOJbEyBDxgu2c5Dz0cNYu6zrqtMfe2D7raOrOyazqbuO+/L7Uit5K8Yb8OMxA4RjXlpjI2lrglvy6uPrnRNLMo", "QLhBPZWxkbgyuNy2bzBhOYS68zw2ueA6Nj+NOKw9LrdmPEW4tbe7q302Mrxiu1O13rB/sJq+Izh2p8+5i7gtOhG0vTnOMl+1YboOMcs1UDtjuEqxSDhmv8+9iDmErBwxMrnsqOKb1rWQOLA2xrKEsRo6l6wXuRysiTJjNVi0GralskO0rDWzKRgs+DbcsI40i7WeOgq/Dqpeupm2yzTXNos8ZjVSuz45WLxOvHA2+znwuZey5TKdOGi2pTmzu9S1XT2TstM8LzkkuXq0cbyJOCmz67ppKSI9sLECNMm9wLt2unywPTlIPLS8iDVFuaO4PDxWuOW0bbwKvb0tGrZWnTy7qrpWv18u870rPf+7Bzp2PCO4I7UvucE7IzUOuH01qrhhOFVAODGVukO+CL4vOlQ8yLFmuP29ardao7a4CzlrNc04HkDpvdKuvzphOBWvxrx9OJG1tBnSOBE6sjSfM2m13LlwNeGyJMA1M7q0iTWfNTE6BLxWuZq0uravPCw5", "gLWEO3svR7s/NMWxhTY0t2m4Iz2mvWq4mDzCMoMyEq2ouyK0qLjDuXyoFro3Mfq8a72DL+e1PrBUuTW0Y7J2J6wjJLqTsb20G7CzPH48A7ySumQzxrCYsqq7x7swPPmxo7qZsPKwYTZLLgc69rA4L+09TrWoupGuJby7QJavibwSpwO4ND67NGer8TffvVWyFbjUPe++XLnfOJ60JLg8N30vgbh/uWCl0rwVvEO2CjqTuna71jf/OUC26C3StbC4Jzp3MVc7cTlGu9Q7MzKFPL+2j7eBNK08CbEgOw276znSuTG8+TVnMtK89jgwvXO04joDtI62JbgrsRK1nhQ1tfUt4bclvWkv2DIUs7u7tTzEN9W+Gi5Fu3qr/bimuUQ+XLlpOKI4tD0WNEy/Kb4Ku2o9kbiTNrYyVryvrDc3cTv+KfIxHDknvBI0RDwBMqu1l7gCNfcx0LTFOiO7Sjb0uN2+hLfetwu5T711N5A9/ifluIQ6irlowOg1XbzSMQO0"],
    "Quảng cáo sôi động": ["3SlDO3GzZrShsy+3hLMkPnW4AjfAN4U9G7VQusY3Rb5WPg89BDJkLEa3IrU2t5w5Tr7NvUS6aTh4uck8rrO0vAkxu7xOPQnBOMBDvoS0gD1PPKCunSiku1a9KD4stHy+MbjdPJG6N7lyuQs+7jkLOHA+e7zrvIQ6ZrrFPi0s47vbOJc2HjHZNEK2AD3GuI44gDHxPAC+VroKvdC6EjrBMdk0EidNOk8zCkCRNe80njygvum8TTk5Pcc8ajOCNXW987Z1PHU74zZ/N6K0h7jMOPK2XLTUPaY+4jN8sYS8Ljm1PKM6cL12Ps27ebehvMw9oq+6vJc7Qrmxqto4n7y6Ob67LbzauCw1E7nCOtUpPziXPRHAybyRtPY3JLzyvF8nmjgjtqI6Di1xPZe8gb/YPeg7IjrNOse2fDdwwBI5HrrGup66yTmKvAC8bb2vOmmyzbSEr0219rwOu401fD12MFi4wbZHNPQ6E729OWi4ejZwtZ9BNr2Qs5S6hJNOtpM8", "EjpqL0ut8Lv3OZ+4ujvnNVO4Mz+nNY0pmDQjKwew1r6oPMU9P7lmOCy9LLxTNCW2crKoMGE19TkmOoYiZDj+vYS46LK7s9u/tL3qutA4TjVcvK23kTvuOja9i0A6Kcu8/bwFPSC0DTwlN8A7rj2HLSM9Vzm3s2u6gL2Ctvi3SqoePacvc7WcttG6SjWEvfw4orsrPES8crppwN2zSD7QrYAwFLoswPyyVT6HN7Ssorwyv5Q7wjF1NhyzvjhXuBu6lTi+Mb06vD6hv/854LV1O1S0T7z0t5M1DbCYPSu8VylLOUE97bS4O+W6JDgBuTi3wi/UvmU6k7/ENRQyb7xKPC/AZ74Tu5S117fJPYczmzzGOprAtDJAutWz0b/hvbC5zTwIvLY+qjbXOq+5bMAjQGUwIy8CvVwp5Dpmuvs8rC6quoc0YDz5t927UbRxNCq40rEXOnmzfrnVwFk9m7m8NFE5JsBMLE49dbWQNPi7+zPdtPU6OLbAuPW6jDl8uR45", "ijR3PL+16amqrDspXbxSO3q6JDXpPXI9BrCgtWM7VMDiOuYx3DZQvli7eL+MvUg+T8BYt9+7YTYcvUw2a8AKryuncLp2OszBlb17vZ+4pkDnNAmsZipIuee/bz81Ot++1rZgNy68Ai3+LAk8hLeprvc8Jrl7vLk6oLnFP9o2g7s8OTk4AjvdOeO0zD2vtCA7HTeHNsu+XDxUsyy5tKeBv7S1DbEoNuQvPDmuubyzETYGvKmnSTGEPL4yNzX1MOgyLyuZPYc8Bzc0sDayByLzsGGv8bZysHM9SD5nPTu8Mz7AOwa6uLv/NjG+trcovU0+/LHwuycxn7y1qlMkP7uUq8m/vboxuNE5pbp3qga8WDoWQSm+mLnKtfs2WjlkvIs7nSzMtgg5EjgiPYm2e8ACOlM3GzxWPPyxlLNewBE8mLUKO+wvBKExu5K8txzmNmeq/rtENS+11b1sLeUrcT2at0q9I7jkuBK+67hyNTSpkjsNt1k8m7qGuDG9EbhyNts5"],
    "Loa phường buổi sáng": ["", "JLSLN6kz5i2bvEw6dLjyOpI8fDxcPNebAUArObk2fb7IQKaqxjinNCG9LbxKtmq+hzRRO2WxzjoUOG06ATZZvra+DzVINs+63qRZOlo42LzMsCW9Fj+gPGS72zboNWW5lboVOnS8MLjUPhk5HzyKPbI7xLCAPcA8H8HvJ9c+MrwcOEG4PjYdv5y9+7QMvjO2JjYuJ029erWHuKu+Tz/FuC06TKwIvWQ1kLlEueQ7TDl2uDcy9zhSPGy4nTqoOQm7QLnDui45kz4Qrrc22z3VO+Q7A0BJOq02Ij0nOAu87zRrPI4287ORNqvAHbdBumUy3bAKvTE4BrwHvqMmy7jvrn25aL6hMqIyPrtnPlK/1Dnct4u/Ezwius0xV7qsv1O5yj4stDe5bDV7u0C8I74cOzO2SzpaORy8sKsgPRerZzvTLVe9LEDgvFI0CDQMPuu9FbzJOXsvuLUvtZuyrrlVOlC2xb5StnwwfDWLsuG83za4NTE/V7rDuLe/AjJGPM+p", "qbAGOSKwBTnxOdSzm7h7vuo7gj2XPE85UD0rO7et0cBVQKe4zCvWu0+7P7W5vSm8ILoKOvAhZSihMjo3nLwcsWm+iJ36o3PB8K+LuIK8Dzqru+m04yznNW3ACbW2PIY0NbyFrXsjaK6SOwC4xjqUNGw8Vr3SuwknMbwmOhija7wfvKC3ELJdMqI6sqCqvMQ+3TA0PZG/lrhhPMK9azyWLYg8xzR7u2eukTDDv8I9jT12vgC8hTYAP9k9QjjBuik58bV1OzU5rz0JMEu6lbMrPWc0lTlEPtBANjicO8O+ETgZq5W6aCb0oY68d7qAvWQuNTgut8O1T7/DvBW8mr4RNxa6or08njo8G6wHPxu//z+aNve+5jaTtH87YbqsuMM5XDwvuEI0f6y2t9u+Er59Kf2zwTxkoJenIK4WMBe0H7lNMHe5vzz+vvGyFDjLOK3AsLuTuLcjSTkePDs4CbCkPeuon7ivNWq9s7wvNTo15jqTL1U+cTDwvDS+SrhkPuSn"],
    "Radio đêm khuya": ["DLbRsCO6bD2wOdG8ULN7sqc6Ez3KJcApEj4VOpE9Yb00PGG45zI2vZCzhrxgtsQyM7+tNsOpRDTFOO8j2rsAPaC6HjBpON+86bGZvCK32jj3txq/DsC4rNm9oju0Mswyvb7ptgq8hj4uNq0aM705PM09gq7duP86IbaWPUC047F3NBg0fjz8OrE+TDwKvEc80bChO1DAc7ZOvFfAEDposqk7o7rLq7g5tLzVvJWzDjdQOTG3cDyBPjG2JjwVuzKzZ711Png8HD+wtcOvtTnvMR45KCKnK5w+Xq6AOze9QznTM0+8hje6NkC8BzgZvC6mSz0nOey2C7xStUmyyLmHOBS2OL2EM447PLEMOFMwlj2hPwe/eLQrNX06tbkfu/89CyckuRQ6cTyUs368YL0csQ2trDpZOOqx2DgaOnO4OzxPOR+3372SL/e4FjsJPnG3ars3Kra8dbf6sEmsUTZDtEUxkbiEs8m7zLuds8gxLbDNOtc446yduSi73LoePZ85", "b6jhO0euWzifMtC7lrLKN7SxDz6gsc20UD1EMic/1b0YQEyxOT62OF8vF7xzNis1WbsROMCxzDy/MtY4szk9MTi7nzIiPoK/671Etc+0HjgIOTfBkLm4sqW5rT5SsOY4pbhdOJC6mjhiJnksF71qPk861Di+NBo8+L1Vsqi85Lg5q643Ca+1uCFA3DtpvCw6IjnZMC++RbOuvly/STo/NOY6bbvXuJI9R7WruM20RbeWsvq9ojFZPGO4orltIgvA87ITOLw4Vj5JuR87JDiNPE6pkbE0OvM8kTZBNc2/6zJrML+45S0MOs69ebdSuHw5o7i/MF6ipracuHw0Cb3YNNe5+bsiLLU8MrLwNtE3LDlrO3y/H6RaMOqp47mxv3K8KDx4vB86gTzwsc2+fcBvPF48VDxXOrK9djWhM0A62jxktyS6UTaYuIe4EjsqOzYpZLNgKGe8Cbhpr3o5R7ibJBc2bLlutDI6mK6yvKOwDbdCsI47erQXvqayYLSrOxAo", "XrpAOl23WDoiOcG2Ob1KNmI6SzplJZQ5aj2YtCQ/Nr8AN+24w7hTvTq417pOM9i+z76zO7Q4NTlEPO23TLsnNn+5JawqJee7tzARuQ+f9zQQuDG/ebxrLkO9Cp2xN8CwKsBTuja1QkCuN+c5PLvxPAQ8f7QDKA87e7gEQNm8fLXGOhy4vjxVOu07XjyyvyM8v7tEN1TAfLsmuhC9ATBurFg7VrLpMfyiEbzbuKO25TfLMwq+fDiJPGC8Jjsktw22HLgQtEi21DtBuju13Ti9OZAwebehNKM9q7S6LoC/BD3btoq1yzRouFS4oTR+vpe7Az7Itf83DboKuMSzBbnQuNeysL69t1AeojCePqu1ET9iOTe+jSl9sa88sLpzsnQ7bLmMtWc8mjalOYLAkrxAt7A4FzQbKXA6oLCyPAK8JTqnOCW8Q7cCtrM3AD2BPNQybrjWORS9y67uO8u8vK/lLQQ1vTJ0vTO6MLx9uR+1kicpOrYy87FFvZu6Zr7sp1c5"],
    "Thiếu nữ đôi mươi": ["b7IxPG0ykbafs2CwA7IYPfw04TrUsiA72zqktkc3Kr2HOMw94BlJvMq3gbg5tmK8rrSCuzU6BTWrMkY73Tk+wCe57SaQNmi9pbsGM8m8/jSLsd+2FZkaPOK51zGSsuq4yCV9Pza6eTYINj05/jA4M9s8Grh4uBQ1XLkttB0rtLUJvJQ6d7khvF25La5Hu4S7/yietna9ArwfuSK+Xz0KLfkzPrwdu5E9fTVWLu84J7O7uTYgjDekO/CvLzu8N3m+UzmbJ/41MjRdMLE8w7yssyS4OimfPZI+SLBeNY68wrwDOFIu9TolNqO5Sbelu4UxbjsIvt8rPbZuM8w4R74wtpW4p79tutyx/ropQSa4czLNM4jAgyURvmQ63bwIv2G0FUDdt0O4Vhnurs61Xr9zNOk4GT6fuY24NTlTpQA6p7kEvYaxXzaeu1QvEzl4OQa11LzLOXa28rL/LaM8oLk5LK2yUbuOOGc7W72sKUw7NzgGN4lATr5EteG4UK1Qt+I5", "yDY6Mba0z7gXuLS0kDbtMV6wYDvopmo5dDgmMu2pabyAPbI9Y7wVub+497bnMOW8NLo+OpUqejjkNDU1gTrxvMa61KcQnla/3bGIN7i7TySavQW0cDx9OeG9GTyLNuCr/TFxPuC7TzuqPxM8DD31Ogw8wLkHLFw7u66ht7SxB5w3uu81D7BxvOa3lbO2vqMz/TBcN1W64bmHJSm1yjw1uQw7J7+Aveo8DbTmOac4V7wnvMo7TjkKPUWzXTj3LNS9pK09tek0ojzSslw8FL+eKPQ1uzFjMmg6UDrhOaW73rxKOMy5WDzHtuu71TZqvJ+1wzgVvhM8ZLmKCDalaL6mNLO5FbwduVa0r7sCP7q55TtSNyPBBDt9vJov8r0/wJwssjultye5VDyvODQysL+1PG41YD2nvHQ0NDW9Neg2KLE7unU2ijxZu+CuAz4fruS11LgRPGWvWixAtmY9mK8BPFG0h7sYMvQ8lbn5NdEl1amNODc4CrZZs2yttrtXsK86", "Y7L8PY41/jePteq5h70IOm83BjtPLe8ztzsRti0167uBO7s67y32uZ63rDKPupm4Zb10ttO2CjhMts00V7UyvS+4lbDAtqLA77RTuX+9Az77uwu4LCw4t4G7UrcHN4a9DhxeN5m9HrnZubk88DIAuF08Tr0Gu1w8MbeONHU28bgGrk01a7oEuQCzaDOKvPInXTpMMrq+SLqBtFa6ZzrJITE5JK30L7k2wDR0Nrwp7DctvFy4YzdhPsU6PT4GsPy8tjAjPH06njYUNzI32rSkNqW3EzlyMnE9DzoBNfW78rodOOQ24DnEMPi74biKvrA9zz6TvFI1XrsjMEg7mLomuGi7Mb4ptB+mFLTwP+28HTziPna9RbxUusWgmbgnwBo5DDyptjq4EDeOOP24WbxaPWQ2nkCCr6cxXTgXrPurIbp7K/Y2G7EgvJe4tjoIrRitTb79OB2zi7XfKpQ7VbAFtaG+5C7BO3+wKr4TNoQ41DxtOzxAjryoto66lLIZNbw8"],
    "Chàng trai miền Trung": ["frwVMxe4BLzSuaY16TlBtkm8r6zQvCG8cDc/OkmwmrUqtoutbTYQvDMwUb5FNhq2CLyXObGv4zybLeI2ujtyMlW2hbJwO2Wp1bUKO5ozgDRXvK45KjoIsCY297gpOPO0SKjcPkox17KTOEk63jyMq8Y8Yb2wvQAmn7RUP7S4grRbrEi46j2wuRy7HTvEuRC0ZjV9PKC5njlTNBe8srtMOJexoqAGvJk3L7a2s0e11bXKvZex4zR9Nb+27boGPLe4izDTvHw93zYxvd479rTpOae5bChRsc06VzPmPBC96yX1u82897dZNn+3lyE/u6U3XrmLN205CrRlNV28b7DZsJW8Q7zuu106ubncL+w1/jPwHLm/ObPEvIgsqqg4Iqk6AbRzP206EjwvusGzmbsVuHc6WL/bOLK687i2ukirUT3iNqM517N3vGyu5zw0OYW31Lb0tpK7FL5cOP67CTgQuW69orwHvqi8lLawuWs5GrXttwE31rS1v9Y3WbvHufq6", "HMCnNv63Fbhpu5s86zg8ojq5hDLwMGQ51DZuOOgutLCQMsSwa73cuWq4JMGxti80JbrKM2G6jT43tiQ0SS0yuLO1tho/PB4ner6wtIkysT1OuwcwTTwQu/O8LzjTOXO+zLQPMf44frs/Nik5eTJJuX24F6+IvYY7B6N7P9gzTzrTtLS2GjDbqf64AjckNVc7IzTTNCa6PDEPudqyaTN3ug8zAj0uuKSuRKLouTW0f7mcs6U0YDh0N3cxc7YNOgK5sKH4uMU4SzRpuv+5/Lq+Nr65p7hGupg7JbqKtpq1krRtvE0ui7z3MDQxUrkIvF6wuS2Bu5M4MrsstZW6vbexJNS9mbrGukI87sBsPsw0sjIjNta+aS05uYo5vrIDNMc3PK8mPnk8nzA9sKe567wcNp42W6rTPAm/VLwKv4G4MT7rqT87Gj0AvP86fjy0PLquJrlpMja7p7h/OL64dji3vca4m7kdt+i1pbyTu4oprrCDK3iuQiJ5usU577g5uuKw", "jLjxNsizNLrRNDM2Oj0Oume6zjaMwNe61z0bPH25T6/lsPYxMjaJvPg6+bDENzS4G7qbPC+4hjfJNTk5szEbMDs71LFZNWi7NbmMOL0sLrl+usqtHbc+Oo81m7xcOaU0njRdOso2ATLxPj85sTl0NQJA57w7vpm1Fb2aPMSsmrbjrPq4ATxWqAE2YTwvu0y2JrgDObK8nru2r1y6ybcxPsC09b1ovv02Ibu7tgExqzV2utey8zaJN9C3fbgXN7a4WbnPsFo9GzVDuQc+oDmZOxKv0attNCw9tiSxPR66Ri+VvF6+PDOnqRG7/TgvujOz1KC3MsK1KLerOJ234LYMsxu297lIuH002K9xMaS3DjxfPNzAPbqsvTG5SbZhuVk9oLgeO+IxXDyhpVq6tb2GuFU8xLs7tMC3Dryur5U4sDyqOg0xuTRGvOezijwgNnetFyr6skqw2bsAJoW95TbUN6C5TrjGvEapnL07sgM7MTV1uv82P7mDvSA80bVtt/24"],
    "Ông cụ kể chuyện": ["6jXAsvoxdb3pPAC4QTxZu8muyj3VvNi6ozoHNVm5cq/xvJ4YiDoprrEz9rv1sOy8kbMUOGanK7f1rBa4J7feN90uB7guPFG/szadOe+6zbWsuiMtuCySPqSvtrh+PM42grgtNz+6Nzz3Os411jQ1O9I9Ar16vMW3A79jOeA1dr29tQ299TwTL/m7a7Y9vTW5NL18PAq/KbmHNGS+RzSpPy42sbwQuiKqqrYHwC46bTyWvLY1MDkYPCesP7ytt2q1cLtgvRkuZDl+qFI5STgUQPe3xrlJPHRBQqWFPfu/Gy82ulG4xLExsajBDqyRwZM8Ca25umQ3F78IvIK28LlcNXE5Laoeucc+9ysHudm2tTwGLH69uzghv8EuEr3VvqomoT6gMZmjyzTCuYi8vr0rto099rUyN2Ysir1BNRo02jW/Ncm42jzRuJglJDwJOne22ymrs9gt2TeeN5q4FLIqueS7W7xfuw+7h76XNOg/7DhVLU496rtMwPGzxbmIMei0", "PL1ANl82h7tWPFw5Oa8MPBY9zTxXsl63ebWWOrKz7LYztY64bzbNpKW1lMGFsxi+Q7Uvtvk7vjqOsYYsqzixuAKxM7vNOFGx3LVCMH20iDBFu2Y5Szx5NkK9wrkUNK4fF70KIo249ztBvcwxdjf4NPQ8YrYCveI0Br74PGw7BzGYu3m6qzyNqCm8frZtsh86zLS3PQa/4bZOqDm2cjXMOMYrfrUQscev/awKux+qXj9Ludcu1axNPOC7+b1JJ+4ycjaJwPUyDjcKuE24ArD6Pki+4bryOZk/5TG5O5m+mbSYuI43lbjyuyi9eLiSwoU6FjURvhQ6asALwO24nbsgtPc4ILkLtTtBZrsKuBc37zyZvH6lGjbFvXA6wrobvQC6QD6FunpArzj2vay/hrPYMEY7G7rjOTu3wbsWNNiwCTsdNk+sZD3zuZc0yDuCMKCrDjJtOJO1LCwdOm41gL1kurG1Fb18uwfAdbwMtPY5hzYALc80XL8FwVEyI7d3K0o3", "y7CMMhg3VbxDOkyzMztgvC8xXT4UvZQtTD2AMDymW7kYuE+0xDV1uDMuaLeEpDC9krc/OPW0KLA/uoOxdLkaPLi3ZLw8PPa+CTjOOXy4arx0uX+lxbYMOeG3QrqMO8s5A739KWuzbzjwOgs8rzzkLcA76aaevJyofcAbPCG6TLwctGG70jkIMfqwRjiMvnC8Db7BPLS+qb50uee9+zuCPhokLrtovVq1IrjNwAk5wTmIvIM2EDj1PES2NbpkuqO4GLw0uKgu0Dw/sB89jjI5QPO3CLi/PrBBy7YHO5S+Fjc3uaO4V7XrpsHABDrgvlU4DrUeqdG2PbxJuiq4grCMOnc1uazDvfQ8vzhSOKO8zDuHOQXAFC0CvUWmEL3WviU9lDx8PEe7grO5rNy5B73muV05gi2jNUm2YLt3PA8w3zA4sS2z9DuEvM869j60NcG4PqxeNuY4eDPBLZi8XjFcusy99bzmu7W517yiOL8/DjAVtw5Afrvgvqy1r7w8O40s"],
    "Bà kể cổ tích": ["C8KoPeC3yTRBPBatX7tSMUw3s7iyMmw/6DVrMF82Kb/HOie23bEXuoesIiiLuM+0r6yCt7Y8krcTPcq2x7sPvSOjg60wrX2/jTlOu6+16zpxrqs4DLdyK4G/D77KPsG9eruBpos2VrtpP1Y1izhvNL85HLw3s/SsiLmePXk5i6xsu0u2+KrDuuE2SzuFuVRAwziAOZK/+rQ7uWu6Z7CgOGg65zyzt6swMzb/tKg4hTytueu+LDlcPV49DTxpuUc7i7RCtAQ5GTwGHj2x2jRQPPu5ujvONhk/5zQKt+C4sTNCq2u55TRIOtm8prsXt0E8wz4EvVA6z70kujO8FzOZPT+6Ib4RvVM5a7lrQNW7FT5ELx67Njstt/g8frhOq/Qy/jZZuOg847oMOmy82rvzM625lbaQPcmxV7E3MCO7ELYvOBGfIDzZvv+oLZzeOAy+wLnzs9+1iqzAPZk856qvMJ0xh7LorVG57rtvtSI9k7emOBk2QjV5vbK8q7W9nyo6", "lL85Pk67vLlushO2wjRXON2zQz4LtZmtUDzZsJs9ab33PTUufjSTKDC4y7KGLTGs6i/WNJ+0gz3rM7YtmLxNu1S6CKdsuiO8FbI5tzExxClJtCC6GDjHOIW8SjAKtHa87DFSO4O9w7rvOyCZT7S8NX02R7jEsHc2TL5+O8W5f7VnuI+1HLa3vjU6XbN4vM62z7IfNtC9MjM9u0e/kD6FOTs3cDqjuxs67aXMriowtDugsmy8kDrwPQuqILIItrO6C7VMvXc8IEA5uLkldTiBPYg2IzyNNRFAIj4zPcu7/bJ8syOwDbQ9tUzAWr23sxg8+j8mvjk6JrjLvDgoIbcXPV26DcBdvTm4HbCzQCW7jzxsONu+Bjj0vGCuKDIuv+YkKD0svMY5ky5bNfq97rxHOG0w9zyZN6C+MjlftJsuHrMDvAQ1azxDv3ozwzWvLEi3ii+AN8I577kTrU+8LLu6qm+8HbuRLkw0g7kPNf830zlnOcw+Hbo6uRW8E7L5OD8z", "5r0LNt8yJLfJNA25xL2FuiqxLSyDrLo8b7xRtoa09L2BM3y4XC1mtgO4orAPNhm+SL4gvFOrTT1ZOTg8iThGvU04k7y6u2G6CznzM9Swoze3obU4rbshM2O+Ob+DQCq8VrkYuIYpVZLYPQo1cjr8Mds+Pbpau/cyjLVXPTI4FbgTudC6bDmnsx27hzvavYE9+rDrN+S80i6qtHu8uTTgN6I0YTxyMD2wV7vCt1g9xzLVuIHAbC3BPIs4rz1UvPgxeLWoseE88je/uFS4OD9kP6+7rbquOIpAhjOdvAC61Dn2ubS3kjeVNqC6uLrutas8MDlXvTcyTL3Wu3W+brIzO6Ytnrwitjs0LDFUO464az8JNtm/4TnQuRQ9lDf/sTWsB7ziOU475LIaPPO9jL0+uvQ1grmmPuK43bk5rWa7ljTHs8O4MjuJvQGqej6Xt1G+VLxztPG4BLjGO/i1+ak9uC+6uLbfuNi677j2teE+w6oDuPQ4Cbn0uuW3kbtTtXIw"],
    "Trúc Ly": ["", "Crrxun+wG0BkOtCxkjr+uBY8+zKBN6Y1zjvHPc0wOLxXNrcwgD4Rr/G96b25L9szS77EMVCv6rCeNa24/rt7tv21irKZNhPA+L1TtTiumTSPGpe7oa3rqcU4sTicvAC5iKMaqDK8tDKzOmA0CbivNRWy/zo0sXc3X7uhrGq6XLrXONY6DLanNj03yjrsuPw/RigkPXS8t7eQORcxckAFsSk8zLnBvFI4/Tzfuhy7HbTEsl2xlTQgPj68FTm0MyjANb56vK04JkB7vSU407w+Oz+4VblvuQY9dDphrnY3Qzjothe7gyZuLVu4+LSUOsa1li8svyqwGrwowRE4gMAKPBS+Jb0wu4AxobyYOH28Kz5JPCe5YruKuea0MMHBuQo5FTfuueM8Sz6+PSK60L8+Pwosrj2oNpEyNjWYtXO43D6YvLC09TpowfO75zqEvYI4ajxCPQcpdTh3u8Y4W7ulPqOxmblFMkAu5bROMoC6JijaLbe0CrK6vWa6OTQGP2U1", "U7VeNey7tLumPK634bWFOD22tD0/MYE4ijwMtqw88bnCQA2nVTvCotK1Jr/pON07775FvDc2cLIhtmC6JLtoLKc2Ma0MKoK+eLjoMBu8ajuAs/+5VLTQPXCsmj76O5m1jbaROea1xDkiuRy2trOoMhJBYTWHMPArF77pPlK8q7EYPtCxP68qvfSyXrETuvk4tDXNPJW/UzvVNXe9bSRIsa06s71/OM0NXK5HtjI69zzRsx69SzZUOi69Mz7cvqmwgMB/ODQ6Lz0vtcm7kzolQCC/7rccNKo+QLuHLdy9L0DUMZe2Zbu+vSi8Taz4urQ7gbWOvV2rc64tOX64OzgbNguxOr6cnlk57DbStYW7Zj9xOySh4rz3OZM7JrhsvNIsrS8FswM9VbRYOau7Jja5Op43H7Xjphy9Lj3sNSg6gD7Uu2m6MThktGvAyT1RPcm2lrx6QFU62zWKP8CvXzuFN1u4LzTOuQ+9VbpptMkmIjqcvB4tSLfDuji8b72DPvIt"],
    "Thiện Minh": ["", "KcAzQVy+xr3/NYG7K7wruO07dzxsNWu6qEDvPPU8nL78OggyYDbst1u78DYumpm8IbjBNL64izy6Ogs79bkrvI/AIzsfOxy+aL7+ttK0JTMCsx68ITKQNUm0bLUoudq0GS97sios7bfGtSU9fDS0sg87wL1qupguurhOPbgwHTBrt3+4GbOkOSs7xLOCwKU5n8CXPGrAxr5MMN+/lkDyKwBAO7U9PV8xbrBvv7QxvD0dv3S3GT1LPhi7dbS6LbG5Ejh1vLg0Iz1NLIC2VLR9PbQ0mLDYOWo7JrW2t2LA7boyoJcskLKPPA65t7hBwNOyDjwwvUw2mTJCv002J7lht9okf7oJv8Av1bW/Qcm6jTtBMqK+ajdFwBqo4LzavQi9FzsztYWt3zR9v6DANcHPMMoyJDvFoysxuLqUNnWq2Tceuqi8vzPGwVo5VDcJPvKzDbvfN6e82DKjMeKywbukp7Q7crxguUO5B8AYvoy6xzyuO/M5nb9jwDszoDcqsVc4", "Pb19sJw8mr8MsvghATtnuyI92DXquh6sZTzYNH27xjaRvDC4XTbMvCe8Gb3YOOm+Ebvurx837bmJM+s30bo+OpAuqrzBOiG/bLz5Oje0l7Hsupq4yjmcPpCkVr/fPM81E7g3Oa0xkzVzq8g9FCx8OYw5KbvGvliwFMC1P5Uqxrg6tA25gjwOPhy4fDzdvskujb2+QB/ADLw7PCXAyjiPOFg4eLoDt34iujdDwIg0nTkhwAk8Dj0KPDGq2r7EOWW69L3Otnk7SD46rhI6HTGPPjO1RLj5OgpBPTz8NoG/ADcWuv+8VLV6KKHBILkGvr6yDDqAvnq8pb2/uTc3p76XOLI7QaUKuYI+HLHfN5W2wz0ZPevAJ7nwvvCsFcAHvow6Iz6wLnkvbzZ6sY3Ac8AItNU6PLIQOOo2dbSKNCc0ermstDO7jz0AvDQ34y5qPBU5IDVVOP8wcz3HOxC48rgKsBK8vLyVvZO9ocFRnks8zzsHPgUn578nvsm4DTUlO6S6"],
    "Mai Anh": ["", "JLSLN6kz5i2bvEw6dLjyOpI8fDxcPNebAUArObk2fb7IQKaqxjinNCG9LbxKtmq+hzRRO2WxzjoUOG06ATZZvra+DzVINs+63qRZOlo42LzMsCW9Fj+gPGS72zboNWW5lboVOnS8MLjUPhk5HzyKPbI7xLCAPcA8H8HvJ9c+MrwcOEG4PjYdv5y9+7QMvjO2JjYuJ029erWHuKu+Tz/FuC06TKwIvWQ1kLlEueQ7TDl2uDcy9zhSPGy4nTqoOQm7QLnDui45kz4Qrrc22z3VO+Q7A0BJOq02Ij0nOAu87zRrPI4287ORNqvAHbdBumUy3bAKvTE4BrwHvqMmy7jvrn25aL6hMqIyPrtnPlK/1Dnct4u/Ezwius0xV7qsv1O5yj4stDe5bDV7u0C8I74cOzO2SzpaORy8sKsgPRerZzvTLVe9LEDgvFI0CDQMPuu9FbzJOXsvuLUvtZuyrrlVOlC2xb5StnwwfDWLsuG83za4NTE/V7rDuLe/AjJGPM+p", "qbAGOSKwBTnxOdSzm7h7vuo7gj2XPE85UD0rO7et0cBVQKe4zCvWu0+7P7W5vSm8ILoKOvAhZSihMjo3nLwcsWm+iJ36o3PB8K+LuIK8Dzqru+m04yznNW3ACbW2PIY0NbyFrXsjaK6SOwC4xjqUNGw8Vr3SuwknMbwmOhija7wfvKC3ELJdMqI6sqCqvMQ+3TA0PZG/lrhhPMK9azyWLYg8xzR7u2eukTDDv8I9jT12vgC8hTYAP9k9QjjBuik58bV1OzU5rz0JMEu6lbMrPWc0lTlEPtBANjicO8O+ETgZq5W6aCb0oY68d7qAvWQuNTgut8O1T7/DvBW8mr4RNxa6or08njo8G6wHPxu//z+aNve+5jaTtH87YbqsuMM5XDwvuEI0f6y2t9u+Er59Kf2zwTxkoJenIK4WMBe0H7lNMHe5vzz+vvGyFDjLOK3AsLuTuLcjSTkePDs4CbCkPeuon7ivNWq9s7wvNTo15jqTL1U+cTDwvDS+SrhkPuSn"],
    "Hải Đăng": ["", "rbfiPVu0RTiLudg3Vr0kOdU6dbmRtKE6cTmZOZw4Tr2dPJg2Ijn8tKepv7nNtS+7G70+OTa6VLmsMhC5ubrSvue4L7s1O5e+wLw1OFiqUTTLN8O4Ezc+PGIzjDPHrbmeOKGfOdC4cjymPUK1fDPbpo077720Mt83mrwJp3S4vC5rvSi0VzyntZI5OT7jsNE5zLyvQO++CLasuOi8NT2TOMs3ZygkrbI077R6vMK6cj1+ujw0KbI0NhK4Yr4Lt5GwM7ZcunUwOT3vNNe597jhNek8LrjXNbw4dLbmO6y+17QztBW0ZzXDNyW6MS1Ov1c6xSh7vVG1Uro6vve3+b1BsNgoxLu+uYg8Krr1NwO2gTsass+ytSmAt5y34KUSvOCyBDsLL4k/Jbh+L6u8uLrrPaM84zljNhO1OZpStCe1UppOuTUoIEDtvUa62SWiPBYicLgDMOewWjEePc069rgUPoM4x7wzu3/AWrrJKty0mTP4LN6zHiDkt+i8rq9fPWQ3", "zrv9MV26J7eju820dL6Pu0A02DfmrJQpazl3NKMxCcCntJsgsilUvPW15rv/Ooy+mL4/vEi+1DspvF+w1DahJ+q6X7kGthGu1TMKOuM0Gi78tT2w57j4Kkm40LrVPLm23bbjsvG2gjR1OTkxGDo0ukI/brdYvI24c7gGPJqxR7cstBAwrjxns1+6hKedsn08FLM1PWy99i+huRm8nDt0Pee5UTkEt/esELymv1K057lhvuu7dTZMO7y0zjkeusq4pS6ssX879TlUvMy5vjg9LsK9CruANZxASrSRNsG3nTc9uVW26TYKsKW6bDJgvls0qjLtu4Avw7oavoa+nruUqi83EL17OVU4VzR1NKm7WD53Nwi9AjqBqVk5QrNPu5A517mlOdU35DrOtee+tL3yu6A6yTlMNgK7jLlGMAy3iDwot8o9eTgau2A4Vj5OOP67sbxvonO65TIfPVW6tjhvN7S8I7ysuG++irlksHA2OToFotk7WTfSvPC537m0Ovi4"],
    "Thùy Dung": ["", "7C5VOK0vBLNLNue6tLulMQ41Oz2KpzsiWj3dH0M5db4nQBI2CDwwOOSzVr5AOXO127ggN6iwUjfkOLc4Azg+uay4fDH/PH2/E7wiPDavzDgnNbe/9jO5NfG2kEB3NQ0yJrzyO6mytjkCOVk10ri/Prs80ylHPAE8Tr9KMZ+2+bilss2pTruUvIo0fzQDvU08yjQ5OvK+Orp2vG+7ADyoIvgwMbqjuh49pLMBuzcyYbxEvTO7LznUOES4uTjNuoLAMjjTOBY8zTvvuNE6VS/SPo+7A7l+NFU8QjefMgy+JTxDMjq8lChfNQe/DrBrtmO2NrV1rVQ6lbtMt3e1fb7yPES5Vr09N5A32bepOru1UzrtO0nAozg/tHu3s7xfv9q9Kjx5vO2xPTyyLlq8M758Pb84nzxBOMW72rZYrTw8Mz/Lu6m4BjVkvQuvTD2gOCcwgbhBOLO5drK+tGc4HrrsO+0k9a2GL207f6+CvcSyZjpENA45F7qLvkclMSygPKk0", "jrzfPYu52Ts3NNu58ry9tnE4GTwZMBU1tD1pMkM/tr3HPHsxfDTmu3+8obx2uzWu5r0zMAm2cTTNOPcv9LodNbu5kCKwNsm78jVYuZI07ToGure+I8BttPK8wTW2KOu43r5Zta26fTsqMGmqSrhdNzM+HC6AttA8lr1xP6w4ZDdiOHY4WDorNY09NDgTvkM67Ti+Ox7BnTb/uIW9+T0jLw80X7lvtdWuA70ZvWe3KjzGI+i7ZzmtPqqxOj1juCi7eLyDNz45eDrjLdW0/zhrPZm4IznduAk9QjnfpCi/lTwZNvS7IaSguem+F7iOvqgxHz2LOJQoGbyYvJatA7zHNF+yTrzWODk55jEyO/S27z30PtC7x60At4Q6qLh6vLo7nTm+tzO2TzzvMYzA57vEM5uwQzmbOEYVVzDnOk2wqzU7rVydjbwNJgC2sj4PPQO0cryZsSW6J7HaqqS91TZHpw6iPCdjo/e6NrwDuDIziDluPWo8ZDODuF+8Z7yfPCM3"],
    "Thiền Tâm Đức": ["", "dr2DOnq3KrvpuwMiqTYYPFc5sEAOuXy3yDkNPf4+1LihNgc8Jr7Ls8CyiLgFLs+8C7sqtju/rT+7t9O1n7yqMwa+HbezMcW0uqyqnKQ5gb+mOOa6ZLz1t7m8t7EpOQ2tkrI1OVE42rpZQXi6KDqEscQ47L1Iuys7cbtzPna2mjs2vAQ6ry1cses89TwZtIeshrddrOO+gjuJvHDASj5ePoa5jbvXuJy1NbWVrCU0Ij5hvhi6azUOPVDA3b9RPaTApTYewBkxezsaNBS5aTaMQG+9Grsosrs+VbfdPMW+iywovPa2ArsbP82927i3vgu37T4nuaQ5wjmHvkYyiL9EO02vUr4Gv0esvb2oPirAEzmYuE7A+T2vwsQ+HTxcOCG6SjynNJU6cTlvM4TAfsAAPNM5fqxvO+WtrLq2siE8xbgbNDW03j8lvGc6QzyzPJo6Nj8yp624W7t8sEu8n7MgN4o3tLiavPu7tL47vBE8rx9POqA5Y7x+t9YzCbd9qdU4", "grxcNJA7rr9EPHS5E7c7PWM6tkDOvQE1hCsRPC08tbziP+46wb7DudU6Zbo+uPq83znvu326UDXHuDK3OrzDuMozAjYVvJa40DWKs+UzkK72PES7T7d3Of/Bf74aQFk4N7XRuZs9sr7SPfS4Zzr9NEGu1SFzu687SbqWOPA7jDbXr1u7eLnsOVa4sznXNng65DADPxy9dbfZJizBs7X1O983cCtKueg1mba1t/M+yTSTvf67k7QNPXm3u76nOIW8ZTQywPm6jzgKteusITiWQDvBSbxeOBFAsrTduDG6djk0uM82h6oGLvy5OLkCwYk/sDeou9E6Bb4/vh7AISzPN0E8gLwTti0/ML1QNcu+gTv9rH65j6/BvqI/Ubm5rfK5+jkSOY1ArjNEPhHCK7wbPPU9NjcZr7688Ly4uxk8Ua7KOra28z3usXU4JztNL0o5LjEUOnq0ujuqPhs5d7xhvFW5Aao8vImqMcB6wK4++7LgtgU8h74uwcy1+K5atVA8"],
    "Ngọc Huyền": ["", "HLkLPFi5vbneuz4277j/OmI34zZbNqA3RUDTOLE20b1iPMG4AbISvWGzyroXuMS4rjk/Otw0mjx7PGyz97jHv2K8pjydqlC+sZ9ktJsy8zAXvcK5+jh6POK6BTf8tS+3qyZOPvm2ijOOP9m0ETj3OTY5nz3rPPc1AME+OG0rkrcyuR81wjW8vQs017aIuKy4zS/kLO29xLgjvb29Ez1TrsYt+7lPvUM8aK2xvPyxyCyTudKweT32Mfe6EyyfsVy76rUxv5o9wz0htCM7E7m5O+8RIDtIpcw9RzzcPFe+/LsmN/SyzjPdtoHBabFvtoYyGTkWv6g2A7xRvO648bZsOL+7sbwjt9i6qriTPtG7uzo4NO+9Rzy4vQw4E7v7v4u7bzsavJAzsaWXumazpLxJOzY5UD5RNca9fa7BOpExejJPuIA1Xjwvvcg6UjW9O2CwSLt8Oo4q7bDgLwa1y7s+PJC2aby2K9Mc/p3HsIKwka+vORc8xLm6q62/3rQ6OHI1", "jMAkP9O1UjUVOY6vmbSRtMU6tiy0NmM8gzqeNSw7tbo+PiEsF7VsuX+yui5RuRG4wLdSM8U4lLtfO/c5M7/NqumsQzcJunHBOjjAtfC2qzm+uI00nzF1OHa+e7pKPZe58bbwO7Y4XblpPwE80jl7MOk9G7k3MNq2n76WPHKmX7fVtYWtC68SqHs3Szq0uqA9cS3APFq/rDfcuf64bKwnOC066DlLvJ6nnjTsvVU3Oj/gujy6XDpnOJc8ZjxbsY8xyLrbOkQ7cThZuXs1kzixPO0qvjA2NFQ+hDuPNVrAlLQwN4y9eTjlrpDAzrwwvCo6WT2hvr8z5r7jt/C58TZQO561Hr3fuLW1NzYUPWi9mz1DPPu8KTWdrFY82TAJuMe1ajyYtLc9GTYVtMu8OLrVnrK1tDU7OU0wujQRMuy5qLOfJBw5Zjm2wD81Cjb9tUa/6LwRs6M5AjWlPc82dzQOOhu1frEWLjq87ryBtU88LDl4Onw5EDU+tcG+DrP8PHM4"],
    "Quang Sơn": ["", "kC7CPRKvGxy/tZEs4DoBN6e5Mb7/tWM9KzhAO3g4ILdSPsK0Za7xNY213b2Bqzm3ETgtOT6/tjY2OcS1c74buZ66tSiyOEW5pLszur2sgDwsMk60xjDQJXC7xDsuOOO8KDtXOPs6uKx+PFWyNrdMsiy55bpOvBWw/rtuNgU3+jJpt4WwDKn9sSE3ITleuBM69TK6PrG5YTBxvOO31DiRtVA6mDfmtAY5WjWKti+hi7M0ti0wGa80uDo6+bmqpyW4ozQovmk4FTsOrdq827qCNWM4ATh3vEWwgLvFLvG4Urexvd+32w3sONMxsLgquqk4WTnluVq0QLtMud21YanUt1K8Xr2FwOw4976GQBmqUCB9tIy9gbrbvBcpHTuFN+a1ZrAtPa4+8zlpNEi+OLtqQLs7OTasO+C2VLFgwGkwuLErukw9Aj47vBo1zTi7M1a3ULvyuZu4Yrp0MhQ22TfJtQMtZbcmKyCwQru7sf0syboQpoCxkbEPuu66PSxquo08", "/7jkOve2rbg3uwy3UTkKvIG6PDKMuQKxvDYyOTG21ry+uAGw0DISvNC1R7w+OAm9wLzys6q5fT86q1er2Tm4NoO4BLSHu8ymOLnDMOMpTavvuA2wNjH4Mbe6e7UiPKK6eSSGPOE4pLFbO6s6KjUOuac8PbyVvVKtbLzdPRw1UrS+rvW5dT19KN+8lTyaups6F7CMNHK7ETRqNPCxlLQvOju2oTbXvEE8ubuVu9As8rHfvKq4cjhhPCy8ybAJuGy1Dx2bt1A8jjpXu7OlBDmKOqy51TCKNkI+ITWgMI61IjB7u7K6TrGytfe7XbkJu6YuLLW9tKguU7Mirj28rblltmC8Ib/jrBI2CrUhsie5XT/QO1HAkzjrulk6dLWUunI8Q7pbPc6yqzxOMJq8AL+mtGs7P7UOOEa7fbxQuvC2lj0xuXQ3DqZNvKo52T4MNrq5kbXGt/u5WL26N1K9QTyuuTW+B7w8vA++/7kEs1U4YK06M1s7V6dRvEq3erUBKYu1"],
    "Ngọc Trân": ["", "3Cr7Otu6L62nra22EDR5ONMiVD2OtoM65DdtNvU7zL3aOIo7N7iYvYs4B7g/MUe8xq60OMi2oD3/Of000Lq+v9akSDyZtZO/xruOKqatSrFcL4219K0LPWi/qrTcrrm/hbXgPiM7mDXrPg60Bzrvo4w2ZDdzOME05L7VtEy1pjhFtoCxozjMusW2nTnOuhcy6zuGOhq9izA0wAK7TD54OGu8NbwdwN4+Ajb+vI6sw7oStqq2tivmswO8dLAnLIC7Pjcgr8k8bzrytyU5di12OYM0GazEsXQ2QSyyNqC9QbHVs1O1NzLdLjG+mjQ9vag0ezrovYc2TLxQNOy1d7XOvOq9rcBtvViwVLhRPxG68jteOG7ARD31vJY2KTXAuMK4ya3NM9k8Lq9hPMu9KMB+Oes4ajcAPF66RiEXvVM9iDuLvQo8Rz8jvDc8Nj+4NBq31rQkN4y4N73juj+xnriBPFc4Sr8lshM8bDPrt5qszLckrA47krt+NMe7cjLRuKYz", "abU9PY27g7RqOVq5prR6uuyq5LrZOPY95Dh1OFQ1QL1OK3yj1TBrv4AsFCfmvN65+reoMO2/z7UQOKsoS77kvRo0D7XAMynAELAcs7c0QT5DtbEzUbjFsKrBqLeqO/G8ZrzvNjI6ejaKPTgyhi2PtDw8vrmJtoe3ibtrP8A8JzCRvDi72TvVOsK4ezP9t08/OT2TPbS8mzp9vCCmKJwlsB68dzWvvPo6ULlZvl45VzTMuta/sDCmNfw7gz6KuCU4UTJ2M11A8TbBMus4LC1cOCot2DCxvF46eLXBOZW9FDi+r3m6ajOytQ64PbhEvQIyUzyoubEuWrrRuV2/oDOTucO51L6ZNC873bhBPDyqQjr3Ox61ObeFsIM7JjyNOoA6NbVSPGw8szghsaK57L5uOFwumTnqOQ23gblpvSy1ATu6PXs/UTvevLg4HDoxuKy5yrplKdi0L715QPa0ijfAMla1SLm0rhG6PLcevdc2Kzd5ucs/Q7aWtRO++bliuc84"],
    "Minh Đức": ["", "h74FQmiclTS6uAo4FDxft2SxErm7tGsulTguN904NLySOLyuarTzOb67P74/uWu5WL0tu/a0sDsprLi6QLzQsY29QLcnPQmxbrW2txG94blMMpSs/Sg5Mn+1m7cXOK8vxzEfOOy8HakJNdw0VryCO8E5nroZulI8P7zJP7Q0DbwYtao4qbEcr5w3lTqEu1U3Qr7pOOe/sTXAuCm48zhAtT888DirvJIyuDJkN+w70q6BsKw3lz3UPji717XAPAu4XjmAu1u4sTXYNXW36rszPPs3EbITtUM9TbmSO3e50baUuCu1OSxlOce7DL7HwMStWzjgvAE5b7MGvlK4Kb3dtcI0hbwkvp853r9aP4K42S6uuAu+BTpGvVO0oLwpuh6yXDistMGxFjkaukG/gL4bNr0zdjoLOH89Tjv9ufcsUbn3tPY5Ajy7wFY1Bj+5PqS+4rfcN1u1GblIM5+8tzBsuNivJ7x0s1y8Hbw9PBQ7Mrt2NBE2/yeruJG4Pb3GtNM9", "FL6FOs05yLYZvGc4hjJGvLO2LTfpvHexHDwbN7C0mrUEOxK4ibZdunC0Lb+nOwKzr8ClOY28uT18OaM7tTXwNAsylK2RNiW8XrkjtCO/Obhct6G3qLcJPPOvQb/bPW88F7waPN65PLUQPhA3yzYwOUc7xrv6vRE9p73WO+myLbIdsIu8AjmHsowu9j/Hul64Zr/AMRu92rsVuuO9RbqnNAIvSLZZvWA0K7G2t/Q/fTpEveItEz34PKu6v7nfOiC9SrmAssMN+DgkuDw6MrIUPnS3cLxqONg/yzIrOrm9PrS1vbe28TI2NZ+72zervUy54jB8uc+sFLlIuUUyeLjxouU2JLFdvV89Vr3+Or61iz8zOTvA4zVwvv+5TLq3uk0zfDeuPNc1pzd2rTa737OINpY6k6/gJCG5sLQZvC20VLUgODkl7jPgvCa0JD2dO8W8EbMjteK1nDStOWK9vbhFsAy8Fb2guSiyDcBKqS0+iLgrtbkwE70kudYxvbxtOOg4"],
    "Phạm Tuyên": ["", "XbvZQK80ICuSvvgttz6EN+q3S7j9uLUyJS8TMs84RzWUOjJBjzmNOKM7aLXjKsSzEbonNV+j5TtuN6Wz/baruA+zuay2qaa77bZRuIY2MLzYMEy6Y7k/PNQ2DT1FOaG9/bNmOTc8Erj0PdexuzWMLMi6uryuMzs8Er0yOWgzpLWxtQLAljnovI+48jgRMBqzPbTGP+u7cLtNuHW6uTtVuJUpGa8Pvpk4Mzg5uV25TTlBMv+yszcQvIa2GcBUOGq5M7s0vQE6NjsnulA5bzWtOG8yk7WFOr82J7VQOkS2H70Cu5s0rTZ3Pja7BrxnwKE9wDL5uCo31bnIsW+4Ubzpub2+uL36v+SmZ77sPZC4Az4qPL6+njS0wCI4qDmpsoIyTJ75NkNABjWyOa26UL0tPv9BSKyNtTq3Gy28LAuqmrywM8Wq60C7vVG2ezeIPM8ftjcQNUUpi7truRO3L7SbLM2118DmuV6wIro2PyCt3zLCNkcxwLwlNqm28DqKOhi0", "Er1BQPW45LPEvJ48E6zdvgW2sK7QuK48pjlXOO21erTtOTU5grg5wQ45BDATvFU2+CxIKRm9+D1OvKa/P7WfsjC9ASXxqsm+Qr9WtFe3VzzCNLa4w7h0uim+bbclPU61IzrLtz0+KLjqPEG8/DSiui2437c6u+I0jr6TN6itorvZtk68IDSttnK85jL0Nmw/eTAoP929YbhaIP+yESzNu+K5Uj7lvUo6wqzlMmk2E7iIuLS6Gzw/PCM0WTo+o169TSw+LR81FjaXuRYzIrWnNvG41bDVq4BAgLUPPTMqO7bcvGC3aTn8Oc8pULmOwNU28jf3t5KnCrvwIf29IjBkOGnACL+YuRS6WrzoOy68oD1OPVWx8jwbt4M4P7vPtZU/nrVpN3I9vDVwPFspLL96MyFAU5jpq2cvJ62Nt9WtzqNVO944VTzRvMevoUD1Ocq4CL4rtJq25DZzPaS8tDRotne47byWvFW9c7ihumA3ATAitoM8OLgMuxq0G7obPFQ1"],
    "Thái Sơn": ["", "VCp1Oi40pLmPsDm5KToSt+QzHj+Bsse6ujQvOmM9/blUQIy47ywFN70vtbkIN+e6Hrf/NoSsrz1huQs0LLfWt6e8m7l2PBC9RrpuNZ6uBbsIsh685CltOcS4YzuEtyE4q7o7KpK9VLXsPRC5VDs/M0g8C70IuY48zb4dOnu7ebhTvP0xgjiVvgg9vzoptw21fLFbOxW+7Dj+sai9+UDAP1KokrM2vPM24Ld9NtA5lj3FvHW8gDFyPHcYJL65Nty7TDUCvVA5ZD8arNatMDHWQF06GbpcN+4/qTXSNWW/bLk7sCUyBqV4PUjAlr3cupM6bihUtwQ5vbk2wQQ4u7tIPZ+1HL7SuuG0XLzlPg24dDwusrW9Qay/vbc4eLbtu1SsaDyGvJI3R7IMshe+Yrw4O5o7IbaiN4+7ZzUsNVE16ry4sDQ5JUC0wTC3VDl6OFK8RTlcOR86trB0sAa3n7zmMaA4bLnetkwtEbhHPF8yED2gNixAh7V3uMm7cCyQOAm0", "DrykOPYzf7AwOdi2u7wAvBw7Bj4Qt4+2DzSRLqw46rwYNYmvqzO9q/y716mquVG9eL16uWI33T4zuIU6qLfRvXE1frklOJS6FTjOLXu4Qi/1uSkyjrijM0G/V7mwPBe6eb1au4C81jrENKs83TFePFk81bxXu288ErtlP5A8qLlKtdcw5ThXNV27nTm0vFgo1rkkOt7Ak7mZOHW7yjqbPfmlOYmfOKC5tLSFvvU7hTsOvdy4AzxxPhy2L7QSKuw6DDozuMM14Tm3rpi5ay1DP829073gPWNB3avHMiq+a7gzvVw0UjN5tEq+M7wzwD09pCpdurE5fL8jwNa9mbkVuR468ry6uIs5J7fsOuW4MT9vu1O9yTS6vYw5Ybw8vR63ZDljLBg6aTOEvXW/Kb4auKA7/aR+OqMkOLsJPCKxWLT8sZG2Lj61v5Izdzp3MS65DLVTNdW9mLizPFm64LoQujW0trP6tAu9r726Omk8MTt/rxU4iKkCvouw0L1MsnKs"],
    "Xuân Vĩnh": ["", "NsDNQ427jDyeuww82L2SvQ+wJr6uPng59jyUQN5AbsOGP3A7L7Z4vEDBKLlvweW9vbobvPe9xzRTu0rAhMC/wd/DbKwZP6PCs79zvLq3VzYbPvG8dLhtvbXAeDtQPGSxxEC/Nt25+b1lP+Wo/Dpgvo65VLzMvaG0fcKRraE6dTnRvzy1/TqJtjo9XSiaNOJBK753O0PEszyIvjMuNkGzPGdAXjxVwdU2kjLHvTwoAUBIwKe+6zmPPxq8GLAcsPC0Cz0pwrU6MUCTNtDAyMDTOXa4TL3wu5JBIcK2OwS/AMNPvKS5I0CVuE7BxLclv1099jxcwtRBD8JoxDm8PrnmP624NcAYwCy02MHSP3szbLfhufHA2jjfuOyRQL4/wLi7Ej9HvXw7XcBRtgW/k8KjO/E5AkCTPDC81LswOQqpZibzMmw+OD4MxIW/Ijk8QobAxbBpsF82fzKXPuCwD7D4ttw5KMGJuHC7OcEbtMc0+LClL7A8jrEGwIu/urH9PbxB", "UrqlQe25Zr0NvtY6ObVGwkG65EAmuRO9dz6uNWe19MEHv1KwuT6nvVQ86rZTOuq4LcDEuMa9HD3wvxu7JrZetNuyX7qqvKq/iLnQtcE/FL0VwOG3ZrreP+ws472vP7u6DzmaOTMqzDI2QeA5dzlQuAZCDL+LvQO8yMJ6QVw4Yb06ufm95ESJN2q+fTw4v5I3KMPKP7LDEL5dLifAgj2xQVM80Df3vSG5hLtCwy+6QyqrwXO/JDlKQ4LAGjniuaO9H71btro+MjbSNdU1ljqoQIa1lzZfO75DjDSoMdO6azY0wQXBv7iJvDjBhSX5vcY7zDYcuuY9mb/7vsK+vbx5t9c9RryRr6c8WbhNO+WytztwPWXE+zK/vwG2HDd0w9FAbzkdQGm+lkGVOsrDLMIXwBxCeLFqtAk6RcGrPE80tj3PusM9cr3FxHq2izUtOUu9UL4duhuxVLkoPGLBTDjzumuq4cETvLC/q77QP7Y/rTiTvmhA0beew8e9JrwIOU49"],
    "Thanh Bình": ["", "57jdM7M7fzpavcs1h6w7M1a8GT0gpGU8ELvGMTQ9nazDOAU9gL0WQU6trShiuaa/BjkDvNW4E7AaOUS2T70gvru8KbyvrRa1nqrgNhE12b25PnM9uzrxugK2xrj+uES46T7ZPXC4hS1RoXcm/bgcuXO427fVtJOcNLufPAm3PDXluVq0mrk7tP87EjieMaK4RbzpOgq8DLshwPm+hTinOkM4sTxjt7qwPjEcLHauybRQHWGyWrRBtfoxib2UN626Djx9vLK2tDp+O5kx7TdyPKY5nrUTu7WqE7EyPUu6da1Ctn+raLjYOq6/GL1DuaOzvjzRvO241jRvvKguYrm5OzK9l74dwOe84qw8PXK9xa+arNa+ATWsvAi8Szj2OS+yCjNMNfc9ELJUOd29NLxePpe4jzk/LsAsSTQ6uFagrLcpqsG0NkDBvqy6pT+7N0CxWLVLruk9n7pSvLYsH7CstTM1rSyLteg3VrgHPhu5Sb2DKQs1fLMGu168tJytNVY0", "Z75/NB6xWL5otv+3Jj1UvA67l0BxwO65pTZ7Mvg4BbzOpWE0Ri4XsVO5B7pxOZG3mrV2vEuzHrJLsy07ajSKO6esBTlvOY29fLTWOb4yibwUNnu0HrOoNsK2BDdePhM4bDGwM461RqyoOfWo8zVMru8437wiwFq6wb4MNMk0vLsWuBC8g7gDuKS4GKzmtpi3ZLqVNmO8ibl8uUe9ja9gPvi3mbmYvUG8xbuGvNs5qi13wW20/jAhOUq40LQ5uRe/27LqpBo7czbxLvY4SDrxPiW8l7hpPOI5zqxrPDa9RKsbtXqtCbvpshO8ZS5bvf6zaDfLukM87LyVuMa5UapsLeK4DLdGuukySDaAuLS18jiNLRfA76qrwM02Q7MpujwxQTW4Pp46sj3AuPe/Ab2sN4o4VKfPvW+8t72atio9ZzkAtGc1LjvJunU6XTw1QHa6D7PbtfI2SjfhsQ24NDhZtc+91r6XuOy4arxnubA607T2taWw6DXyvUQqp7qULwG8"],
    "Ngọc Linh": ["", "TDCiucK8CjAAufu0oq2kL7iyNTgBrKK5Ij5KjVwu0zKINMAtdbsdvKk1zLpEuSa+TCN3PEm9gTfoOyQ0ja4wvbG0djh0uKO917gptdqyqqdEuFq7MjifOL25Ir0yNPE0pDsqPZcwNDgfO5EpDj2BtRkzRUCqPtc6C8ANrU2+HrgRuAI4rLKYvtE6ly8Vvji1yLS/O5C5qDTWvCC9rTMxuHK4IL3BvSG4I62hNwq2BrU/tD206TkHMH28sDwjtke9q7U2sAI+XjQjqUU9YbqdO/muaTxDuc08oj4SPJq70Ln1L7G06zNnuYK+orhLKna1EkBbvjU4LjQwODS+WrG9LJe8y8AFuk+00biaQGK9w7HjPGu7cT50vHe8z7qsw0o4yrWdtpI+Ij6cL7y4bL+1PW43vD9ktIQ63qwJsyctiT3Vv92dRUEnvWEy5j83sl668bcWP8o4aKsvMoA4OjG1QFg4Zr56vJ41vaubKKKuZblBvAQ5bLpTNqkw3LupsCs4", "/LidM7u6FjHHtqK9FrIEO7w5HTNas001gzqEsGE1fLoSPDe4cbfuuLO3zaZgvQS8GcAette7gK5HOLwzILqzt2QyFzsKvFvAVb1qNY66KzhrtMq5cLf0M16+LbwIPRW9YD1cOSU4ZblON8Y8lDtHrgc/UznUNFI3aLuMMWG8+rl+u363ZzfLvHY8ergYuZa6ajj1PRi6ZzidNpmoA6+kNBM3MrtSKsAnkbG8uAS7azpCuby+Hz3rsVu52z6luou64agfOwg+7LKpsBM9LDlhP0G7XriUK3w/ej54st28G7p1NSuvLLblN9vBOL9nuDg4Hjl2wJoyAbuttcq+s65ctjawxMBesPw29Z++PGq9WTumQIO6OjNsuEu2ayw+wB6wqrkMtm5AHDyeOB/BeSVfO4isEEDOtCC3BbA1uVS7yDoTuyA11j9SvU84rjwouGW+hLygOv04YLebQAY8MTgmPSO2FbTisJu5372uuEY8lTGxqCc98LqMoPO8XrqGNMY/"],
    "Đoan Trang": ["", "g7UyPUiqirHGpK+2EzyaP5e0wDpnuCG2xDXIupw47LbSO/k3HzcwvKo4H6VEuGw5rLAIP+M4ez6CO7o1qr1SvMYtZ7RwNQy/NcDAOfCwbLrPtRnA+LQeOhK2pTkZOG66kjtINyy6hrlbPEyrVzhHPX06eTkvQSU2s71VNta8wzXktqiwm6ZYvPgxajgBtgY10LUhNUW/fTZWuze3jjkoLR+zJ7p2vOA7xTk8L6IywbKxsQ7B9rMxOdW4sTnZNjW5nrx2ugJAXzv9sY09EptVPCG0dDkeMLY5UTXoN0e+hrLZvQU4CKgUNXq847WHveM6tjnyvy634LzisPW5Ajzut7upZMB/ujc4+7otOI06BTptPJq8nzGhuPCpEbgYvQWumzL5NiM8TbL/OwW8C79KLW47RqnYtxG/OTI0u8w3EDqYvuU0VT7uvWw7fztqOom41jNSO8C2F7YFPZu7RCneNme80L5kMYa4BDzCOPmwTLpTLjksmLqRNAq52rR7MGc1", "yrh8NMM6VzgdNH8jdb1MM36z4yVFMgo+xTauOHE2jr1wPQq1+TKruok0ga6YvLO49rmzO7+8QDxEte6607gSt6+1YThCuYe9dLyXuWm5ETywOQuytr0Xuj3APbGAP1G50DabMeciQre1PNuydDt8NBU+kbaUsCs3KL3RO10uGcBxphq1oTxxvM8yfjyRtyQ6byA/PQu+QDFovKWsXDD5J0U4SjwpvEQ377Yqtks4ZKxXNLC9ty39OTuwwj3atPm5vrQdtCw9YTzus9U8jjDTPYa2rLPvsDNAqCMMPGi7uSmFuVW2sj3ANfC7HryNuIodADhYvQGysLjjuLq9gTUGseq8/8CiuES117rlPBS3oDkhPsG78ij5MDA4YrGJu1o73bnRNRBA0a79MVa73L2PNJUxxTMkMfS3aDibvXe3CrxsNBE8Nj+yvEk5tT84uAq/y7y5tPGlsro5PzUy7DhXuF26QbNavLW4A7S2N3M7FaDtuLY8Arw4OJi94ryCO/A8"],
    "Thục Đoan": ["", "STQ0PZQhAKqvNju4v7eDPdyzEzyzPLk5vLbguv83Yb9sPXQ57DThsTC5j7XcJagqzL8BvZu8dTsbL4A2lC39vTEyFruPPcDAxb8Xuai1QjoHPHqrmShvubG4ezkDL7m+iysIPN+8Q7lAJB4/3TtJLFk8E7txtvk6Zrk1PyG0Yb0TOjc5rLb/uVe5jz0murY6a6zdORbAWbT5vKWsODkcNAuxfi8pLrY4wj51rgupRTRJwAu8HLaFOae0ILJ8MZS+0TjPNZ08ED1GtTA4FbgcNX+6GrgyOeA/fzfkN6m/pTceM8Y3/7hlP5u8HrhEvKM8fDQLvL45RS6CNUk7nbk+PrW+gb1Xuncw5bXxPaO6cTyHPALBq7vIuv45b7rcvR28yTo5t4k77bVZOCu5FsCdPUE49DumOxq6SDjCv748abazvI+21T81vly1SbxlOC65PTFpNPi1/b5VvT06+zkRMiq6h7WCOYI6i7viOyu4ZDfwuFhAS73qJWi0WjMevOw8", "IDjoPXu4PTZ4OU02er/voFK7jKVaOw0y1DVwOkE7sMC0tXa04i+bvoW1I702vmI76r+Suiu6cycwvlylvbvhuwY7rLa2NZ7B3jGbvZW8ET9ZN4c3z7otue/ArjIhPBq+7b2Gswu4hDcLNWoxqLUiMqFA1btzu905VbhMQNM9vrvcrPq2kT5QOw++wD8ZvSU/37Qipfq81jgtJ9Kyr6wvvJSz3Teasra2gbohuTUyybTNu+i8WLP9Phm8VzhbLXK3BT3CrnU7LyLnOic6BzoWO6+4cDg4N6M9+jjxPZa+RT+MuWG8b7xTOY60F7SZvXg7LDVbuZw3ebqtK+28NbKYvai8b7VEueo4sLICtr67LzykPr68TjU/Mvw7rjkdvDA4DT6nNhY5FjikOva7asGoLiW3szrDOBywx7ptvgwvvjOxPN8y5TRpqPa7kLJ8rvWzZrtYupu5ML5tLcI1NzxdJ3iZM7FTt268S7MzMIgukblwujdAnrb6JWO6S7wBuO49"],
    "Minh Triết": ["", "NTeAOJouKLWPsDe3HD34O3u91z7Wt1g4LDVZO+Y/4DFHO6K3ErcmN6i3J8A7tfy8Ra/QLy296jtKtUS0Krq1Lbewpzs3MJy5Br8PtvKrejWaqdCyJzDENAa6Ljurquq7b7sbN58lcjqWM9+9nLUzt281mrQNpac8f7sltHG5MbhHMkwszDZRtjZAtThNuKO1eDJROoi83jfEuye+kzZLtt6znbgRujkzk7jeLTu5mjwrtoy6fbY6Nry60LUpuEm2VTLUIYmh8TbVt0c4abS0OtQtnraUrdc5zLUENQ++RDggNUSpj7mBPCC8Xbmutgm3Dj1OuMcobLUjsdU+uLjJLKi59LmFvro3tbzgOYC4Jzx3N7u+KjMCvrc5tjoTukWvLbQTNDtAvjAENHe/tLSCMzc91TQGr0S5ArhpvPI84iUtuLqrKDxbvHayBzgUPWW075SbOQ81N7zYtgY6nLVGOKCzrLvvnYy60r1mPD66lbanr/gzwr8SuUK4cjdnN2U4", "U7A5O8u3SrnZL823xKAhMlW+OD5+t4k8mDxAODE+cTTbNsC2GbjWtc8w+LwZsWCwC7vNqFe4EzvBvFi6CDApOVc4Rjk/sNC20LzDOh8x9DiZNJKwTzf2vAS9gTpoN/q3VLxNsZw2ESQ7uLguU7l9M/E5UbnNutg0kjyBOqe1JbiUMQyygbHkNjc2JLUnvFI53DKPPY29ajLfN663HLO3tIc3hzXuM3Y1W71KtD21CTZRtye98LEuNvG21zhtup0tZzyGPDs8PjmAuy4yhLMAORO7NrpJoyQ9obpeO76+VzhMu8SxFSgpPSC7w7gRuWi9Zz1xtXG4zrbvt0I6E6UgM7m8TLwowEGy4bh1NSW8nDvpPoC5A7gxq7s7ZbVCsVc13bysMwpAOLjEuES97bmZrF467rXMuG26crnYu2A0ujymuKM4Nz2CvYIxoz1rNoK4sblQPF6t6rngOnk2wzCGt2S8+jXnoGgW2r1UOv+40ChuNmUfK762v501n7aYJ2S0"],
    "Mỹ Duyên": ["", "869IuVQ3jLgqtiW6qTYYNJozwjz6LpE7WqwHMJA0xb8fMuI7CbyZvRC8XLrEtS+/A7zuNVY0djzvOHotAzs9uuC9gqzBMWS396opnIW7VjA0vHO+3zm9O8W8Njg1pHy3KbBOMe27/jgOO/E3CTzDMw81lLrVtH43L7W2uJO9vTqrujg26a2mvLS4ojY5vDq3wzkKOMK2Kbhut8+6hECEvDYzPMAmuZY84ypTOD84/L5cubQ7QDiPN565iDzwsm++tjR4Mz44dz6GNsI9sbtdJLK3YCpbtms5Izq/OOW6krjdOHW3oTidtAqslTUGs5a5CDm7vqMp4riLIho8eMCfuUe46L0/L2y5GbYAO4O4yj/JOwTBlj5BvOo22bmUvEYpgj1/tge3yj3OMqO4rcCQPxC0vjlYutcw4rTnry445TQksNiq8DqUuX6t6T23uGc317fTskonpbyPuHU6sLorOMu0QL1dsmE6QrhCNZWzHzxJLvUxKDAOr/C4jrrtpWA5", "U6/bOpUyMbZZLwnAWLfTse4y2j1ZIHI48DYtpY87Wbx+N448ZatIu+M345axtsmv4rxqtyuztycms7A5BLUzNLizzLHcuD7BQ7jOu+i9aUC5vCS797dYLbS+gDpSOTC9ULdvOey1LLeIOG06VDQCt1w8iL7du3g4RTjBsAWa9bkGujw84bn1tLi5wTZ7vDg8mzQvNJu6sbiOpUszra3Mt9E04izmNlM7datxtXs1bTibu0i4H60TOxc7oztINZ++oTpHPl08gqoFOxsuWimBOGi0vzyfOtM9JbA4rsC5GRjLIUYtOTgnOEk6nrjSuSY8fz3luPA5kbeUOo08U7hzusW8tL1cLagxJ7woPBC9wTzAPT21gLwavpU5bLfSwL020DxJM1m8FDtKOfO5yb50qpI7qj0QuTYwMTCgLkI8lrjoLxw1DLrLvWmuJTdGqCG3lbsequ63UTEkOHs+sbFeNOWsCrYJO0q6+r8rtLk4xT78OhdADbyxs1+5k7wnrYM1"],
    "Quỳnh Anh": ["", "BzWHua+5wbfMLNm2XbVJtIC8pTyFuai7ID28tZUz87hIO2s8brimvG84j7OOMrm1X7TgNOO6ZDmLO6C2Pzs0wRicWTjtuCK8XrMJqQE5eblbuLCxNDMxOT64NjZ9qyC51LRJPVw5C7hqOLi1XTtQu/A4uz7YPy+yV787QN0rXjcdOuk1Rbg0vtY8aLSdNDYwQTyqMoWwsrS8v2q8xzQrsOUxwTAov001VDXluA88qDRcusa8dzZTNlW7az2BvEa9Da6at0A8XbmAr061xy5pPdy5+zxlviY8WrhSOii7Zjl+NXu15Lf2tLC5Vbz0MBM7XTwiuLi1ELk0OPi8ZLStPVbAWr/ns/69ELGVPF+7Ljc1PLq8Zz/AuKk0ybhewJ66cDN4JVA+Kj11M7C8Rr+kPyc6yTmcNQO9fLWvK4I8ijkrwM2s1T+ALro0szxDP8q66byZPasxNzqWuI0q0biyOlk9k7wSpmooPThZOMO+jra9usqwAzA+MVG5SSyZPSMy", "YzsttrAsDzQDMH+6WLyLtpWpW51Lnj06i7cas/0zaaPgOhk71LTxvqopNjp+o3+7+LqAOhW/N76ytbm0tLtIv0O+dLTouL67OrWZKrc46DOdOTI0TqzLOgC1pLzFNCu5KTi9OBG2IbkTPOA71DhZvgIy8rkdsdS867vYPf68sbBLN7Ix5rcOMfo9O7fsOxm7qTbAPuG7S64PuEu/X7HoNFc8YD8xOxawcrR1vqs9uTqcuky0yzEvpzW9sz3mt825DbcfPbk1iThMNZI2y6zjOMGrkjwGvpef3TzDOP65UjpIsWy+8xvOthG/W7/Jvcw1xLVOtO+fGLzitAQsnrt6OcS9xrwsOvS+1TmDO92xij1MPbg1CLw4vHM2szyPthUwe7BJNyg/9T71Nvi997l3Pni3PD1mNmM5Gi6It2C1yrrdvSMurD0OuTi3iTz6mFm5Hb7NMJM6ZqVIPqEzGjPpOAc4BrzzMFq7KL8fMIW69jY2u/azkj7xNcjCB7kOPTk6"],
    "Đức Trí": ["", "Wrk1QHa7SrmoOA6zwCrPvSs3Zqy7OWG8kDZhPke2R8CDOB84b7UHvcE5MDmVugC6R7gtq2U5lTJzrAq1/rouvBm+H7h6OEfAiL54vBK9Lbmmteq8yTqdNhO8V7qfOzA8HzBzvFik/rvMOFypepgptgwwEbfQvfI3FbyuN1G4tzlGvDy2B7aZPD86Y7oFuwlBSr03OhC9zLv0OPm7nz4bu306PDoTr7c6izUsvPsy8DpYvxq73DLuO8s4zbr8s1G8qaqvuHY9YD9uMCoumryhPBwtDC/UueY9rLcdM0jACLsTugmrLjOGNpG0Nrq8v+c7dTssvWI8PLeXvVi8tLl3NPu57bhdvaExybxuPa06pzixsIm49jXqvlGwuLvMttW3mjhPurU7ZSuivCk0k77dPG0z8DnDNpO0ZLCwuGi5IDP0JaWrQjybvxUxX7goPOGtv7IYrPq86jiVqBM5qbFxLO87U7ntuA66QS81ttoxTLVYNjw4cbp0vYezdbOiM4s5", "bLVYNPQ3qMAhte6vUrbfvWWutym+vAGzsSgPMZe5gLrosW21sjxfvBs5jTMiOzK6PbziuZ2tGDcxMncn3bRiqmc14bpiN+O/ejaIOKadprlJvAy6wrQ9PHA2EcAnP+U5Pbw5ti21pzNOQCs8mzFtNLc6L7ppvFOoab9fPMs30beJuCK5+TwQOPK4qjyYqWi5uL5rPMa+OL+ntm7Aujg9OSS1ji4dstK0ZZp4wYw8p67pv4KvwDrwNNe6OLngNEq5h7xOuiI5lTxAKBw5DjqUPfO0ea41Oo89SbX+rYW9KzAdvU2wGK9OM47ALTDDvx8917KuuSE59LwquRS2Kju2sBY7TqVturA42q4VN+sy1zjjK0a9ri1iwE25ILYyvAA9rDh5PDW42jReON++5bwKtlo02TQMNWcz271JNeol2THFLgc25zqtvKUy5DU/N5QvzrWjMpe6VjiIO965yTBDtGm0fL77udu7crlcMKM88aystCQ6Q7yYvZS7erkaL/6x"],
    "Kim Thanh": ["", "YTssOg2vbLu9J420NjWlMvmwbzz7NzY4ALCtpB01YMAKPbw6ySBAwF+8QDLpN1u89bbEr5w5ni1tsxW1MTyPvtw3/yylrV/BkTXGOg617Tg3vBO+EECZPnXAUzyLKq23j7x6OB8wlTqqPLIxTz5RNkA8/K9xr+4paL17vLC2KzFsOmi6Wbv+vLi+Py7xvpItmjENPizAELlzvfgs/TxBNRw7XbyMwOg3HzUjrGm7vbZhv6wwhjRCNXMwobaQs0m7qbiftHk9hz0bvJc8wri8PLy4W7AZusM8x7SWPcu+hzwDPDY647RrNArApTIivfm4CDaxv2k8b79Nsuww0773Odm0ib/etje7IawmPFuzjT99O5m/pTA9vmA2n76Ps529CjzDt285tTMaPY637L8QPwasMTg1N1A49TW7NzA15DgStwe0rUDsvZWssDn3Npu2Ejj+Pj+qo7afv004UbplPF01/r5hMsg9frkFN/W5w7bRNA47q7YKtUi9PrqhuUo8", "GTxVQWI0zq6bs98yPbmAvAI2kzgwPTI7xLKHuKMtCr+EPd+0AjaQvDS4qrpSvXM9gsBNuDO90rV4tzCte7q4u5E6Q7hJNRfEH7hZuI69okAKuNO07bS9uXe9Hz5LPM+8qDTROeO4IrWoOWo8eS25unI7Mb0xsj45p7tZOe48EDbwPJGuDadMvG+0vC6VuLM80DhGPCHBTjR0O/SzKDXutnYwr6ZFM725erfxJuK3KT1pwLW+tivTNB4xRrVCsxixr7hQOQw++jc8uG8mvrQFPcO9uS3ktQ8+6TQVPOa/7z3GsQgzWrxnN6m+OrTIv1E/UTlquc07tb6ruuq3Rrp1tUGvr74kOs24cDggNbS3sz2HPRa8qr1yvsezprJiud+mcLYBLhSorTOaPuAtV8AmP9A2kj2iOsk2VTiFKn81gjJbObq3cz6UvEW/WTyNPBOgmrSqPEq2Y7bTrGa35jq5Nfu5tbtNOPG5iL+wMe60cjhgMwA9pLZ7tAfATLnpNTo+"],
    "Quốc Tuấn": ["", "576AQDMxRT3CK1W0SzizM2q1mzbdt50xVizIOJ455ryfPYc53rv0PcedmK3rsZ+10L29Ola+1jPeHfW5uro5vP2/L73MNI7BLb4KvP84VrrOO5U0Gj4xuGG7pLx5NE267zlgtKm93LWTPpC0G7Zwrfg+ErwStli2M7tjPC4z4LxYLbYvnLq0vY04ITJovpY78r5tPkW9Sr2msFC9pDiBLuBAYzyBvZirgDZmrcOxIDYuvsG5sS24NWo+fLgcODMWPjYzvc4tmD+DMikpDDngPuk+ha6ptBNAKD3QPk3A57NQvZi89a6DPybAur4svuk7C0Drvoa7G7yVuoC6177ANjzAs8BWwqi6DrlTQPm7EDyNORq9Qb3Zvz61kDluNwmwwx7ls0FCq7jlOsu8Fr5KPic1T68lPI00aUDRv4+0eL37uzk2uEEPwgSuajq2taK8cr6Ftu63ZryeKco9Qzl3NsK3W71fudG8FL8TPm27prqEtXQ4ka5Tu+K+0znnPA05", "+rpCuP832720sMy7r7ifv14xmzUHvGu3zblEPNe6bL7ZN0G4Cr19vgG8BLVXOHe/ysHTvk+/6j4QvJU1sjuYtye/6zTiuO2+RjQnLiC5pbfIMTgoZb0dtQa/jcBoP8KjDDICsmA4Yi0KOACwZDvOsz894LMSvns4QL0/QsC6h736vmCuLDuEO1G3EjrIuEc9Vzi+rXi5+LwOt56+Qa6UOXi+WjwjuV87v6JRu7s2rq2wwYq/ejXKPDKwpzD0OSe+/jWvrbe0jThbu9Y0ajrXPtO8oriVPFND5rsqP7y8cD2ivW25KrihuD68brqbv/8yzipfvzCwhL83tCO+yb3ptiE0J8C/O/YthzqqOBG/60FbOC3CJTxCvbc+yLr5vKc3k75QOMk+wz0tNvm8UMBut+U8wzFuPTIs1LXIs0g3tzU7tQm8HrTYwCg+Jz3rOeG1K7oYuMQ4lbX8PVC52zLAt03A77W5tOq9VbwIMFA/qLl9vaI9i7MdwLy+57e1K7K5"],
}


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
