"""Đổi cao độ kiểu PSOLA: giữ nguyên chất giọng, có thể nhấn thêm lên xuống."""
import numpy as np


def track(x, sr):
    """Độ cao theo từng 10 ms (0 là chỗ không có thanh)."""
    import soxr
    y = soxr.resample(x, sr, 8000).astype(np.float32)
    n, hop, low, high = 400, 80, 16, 133
    if len(y) < n * 2:
        return np.zeros(len(x) * 100 // sr + 1)
    y = np.pad(y, n // 2)
    count = (len(y) - n) // hop + 1
    f0 = np.zeros(count)
    floor = 0.12 * np.sqrt(np.percentile(np.convolve(y ** 2, np.ones(n) / n, "same")[::hop], 90))
    scale = 1 - np.arange(high + 2) / n
    for s in range(0, count, 4000):
        idx = np.arange(s, min(count, s + 4000))
        fr = y[idx[:, None] * hop + np.arange(n)]
        loud = np.sqrt((fr ** 2).mean(1)) > floor
        fr = fr - fr.mean(1, keepdims=True)
        ac = np.fft.irfft(np.abs(np.fft.rfft(fr, 1024)) ** 2)[:, : high + 2]
        ac = ac / (ac[:, :1] + 1e-9) / scale
        mid = ac[:, 1:-1]
        peak = (mid >= ac[:, :-2]) & (mid >= ac[:, 2:])
        val = np.where(peak, mid, 0)[:, low - 1:]
        top = val.max(1)
        k = np.argmax(val >= 0.88 * top[:, None], 1) + low
        r = np.arange(len(k))
        a, b, c = ac[r, k - 1], ac[r, k], ac[r, k + 1]
        d = (a - c) / (2 * (a - 2 * b + c) - 1e-9)
        f0[idx] = np.where(loud & (top > 0.55), 8000 / (k + np.clip(d, -0.5, 0.5)), 0)
    # Bỏ các điểm nhảy quãng tám và các đoạn quá ngắn.
    v = f0 > 0
    if v.sum() > 10:
        med = np.median(f0[v])
        near = np.array([np.median(w[w > 0]) if (w > 0).any() else med
                         for w in np.lib.stride_tricks.sliding_window_view(np.pad(f0, 7), 15)])
        f0[v & (np.abs(np.log2(np.maximum(f0, 1) / near)) > 0.45)] = 0
        v = (f0 > 0).astype(int)
        edge = np.diff(np.pad(v, 1))
        for a, b in zip(np.where(edge == 1)[0], np.where(edge == -1)[0]):
            if b - a < 4:
                f0[a:b] = 0
    return f0


def bend(x, sr, semitones=0.0, expand=1.0, speed=1.0, contour=None):
    """semitones: nâng hạ; expand: nhân độ lên xuống; speed: tốc độ; contour(t): nửa cung cộng thêm theo thời gian."""
    f0 = track(x, sr)
    voiced = f0 > 0
    if voiced.sum() < 10:
        return x
    med = np.median(f0[voiced])
    ratio = np.ones(len(f0))
    st = 12 * np.log2(np.maximum(f0, 1) / med)
    move = semitones + (expand - 1) * np.clip(st, -9, 9)
    if contour is not None:
        move = move + contour(np.arange(len(f0)) / 100)
    ratio[voiced] = 2 ** (move[voiced] / 12)
    smooth = np.convolve(np.pad(ratio, 2, "edge"), np.ones(5) / 5, "valid")
    ratio = np.where(voiced, smooth, 1.0)
    at = lambda arr, i: arr[min(int(i * 100 / sr + 0.5), len(arr) - 1)]
    import soxr
    soft = soxr.resample(soxr.resample(x, sr, 1600), 1600, sr)
    soft = np.pad(soft, (0, max(0, len(x) - len(soft))))[: len(x)]
    # Các mốc phân tích, mỗi chu kỳ một mốc tại đỉnh sóng.
    marks, periods, i, was = [], [], 0, False
    sign = 1 if np.percentile(soft, 99.5) > -np.percentile(soft, 0.5) else -1
    while i < len(x):
        f = at(f0, i)
        if f > 0:
            p = sr / f
            r = int(p * (0.25 if was else 0.6))
            a, b = max(0, i - r), min(len(x), i + r + 1)
            i = a + int(np.argmax(sign * soft[a:b]))
            if marks and i <= marks[-1]:
                i = marks[-1] + int(p)
            was = True
        else:
            p, was = sr * 0.005, False
        marks.append(i)
        periods.append(p)
        i += int(p)
    marks = np.array(marks)
    gap = np.diff(marks)
    total = int(len(x) / speed)
    pad = sr // 15
    src = np.pad(x, pad)
    out = np.zeros(total + 2 * pad, np.float32)
    weight = np.zeros_like(out)
    t, m = float(marks[0]) / speed, 0
    while t < total:
        s = t * speed
        while m + 1 < len(marks) and abs(marks[m + 1] - s) <= abs(marks[m] - s):
            m += 1
        left = int(min(gap[m - 1] if m else gap[0], pad - 1))
        right = int(min(gap[m] if m < len(gap) else gap[-1], pad - 1))
        w = np.concatenate([0.5 - 0.5 * np.cos(np.pi * np.arange(left) / left),
                            0.5 + 0.5 * np.cos(np.pi * np.arange(right) / right)]).astype(np.float32)
        c, d = marks[m] + pad, int(round(t)) + pad
        out[d - left: d + right] += src[c - left: c + right] * w
        weight[d - left: d + right] += w
        t += right / at(ratio, marks[m])
    return (out / np.maximum(weight, 0.5))[pad: pad + total].astype(np.float32)
