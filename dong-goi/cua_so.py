"""Cửa sổ của bản .exe. Phần chương trình nằm ở thư mục app nên vẫn tự cập nhật được."""
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(sys.executable).resolve().parent
DATA = Path(os.environ["LOCALAPPDATA"]) / "DocVanBan"
DATA.mkdir(parents=True, exist_ok=True)
if sys.stdout is None or sys.stderr is None:
    sys.stdout = sys.stderr = open(DATA / "nhat-ky-cua-so.txt", "w", encoding="utf-8", errors="replace", buffering=1)
    os.environ["DVB_LOG"] = "1"
LOADING = """<!DOCTYPE html><html lang="vi"><meta charset="utf-8"><style>
body{margin:0;height:100vh;display:grid;place-content:center;justify-items:center;gap:22px;background:#14203a;color:#f3f6fb;font:600 20px "Segoe UI",sans-serif}
svg{width:88px}p{margin:0}i{display:block;width:180px;height:6px;border-radius:3px;background:linear-gradient(90deg,#22335a 30%,#ffb938 50%,#22335a 70%) 0/300% 100%;animation:r 1.6s linear infinite}
@keyframes r{from{background-position:100% 0}to{background-position:-50% 0}}@media(prefers-reduced-motion:reduce){i{animation:none}}</style>
<svg viewBox="0 0 40 36"><rect width="40" height="36" rx="9" fill="#ffb938"/><g fill="#1b2130"><rect x="8" y="14" width="3" height="8" rx="1.5"/><rect x="13.25" y="9" width="3" height="18" rx="1.5"/><rect x="18.5" y="12" width="3" height="12" rx="1.5"/><rect x="23.75" y="7" width="3" height="22" rx="1.5"/><rect x="29" y="15" width="3" height="6" rx="1.5"/></g></svg>
<p>Đang mở Đọc Văn Bản</p><i></i></html>"""


def output_folder():
    """Dùng tiếp thư mục KetQua của bản CHAY.bat nếu có, không thì tạo trong thư mục Nhạc."""
    try:
        old = Path((DATA / "noi-luu.txt").read_text(encoding="utf-8").strip())
        if old.is_dir():
            return old
    except (OSError, ValueError):
        pass
    return Path.home() / "Music" / "DocVanBan" / "KetQua"


def has_webview2():
    import winreg
    key = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, base in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
                       (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(root, base + "\\" + key) as k:
                if winreg.QueryValueEx(k, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


def run_app(ready, show):
    try:
        import app
        app.main(ready, show)
    except BaseException:
        sys.excepthook(*sys.exc_info())
        os._exit(1)


def main():
    os.environ["DVB_EXE"] = sys.executable
    os.environ["DVB_OUT"] = str(output_folder())
    os.environ["HF_HOME"] = str(ROOT / "models")
    os.environ["HF_HUB_OFFLINE"] = "1"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT / "app"))

    if not has_webview2():
        # Máy thiếu thành phần cửa sổ của Microsoft: dùng trình duyệt thay thế.
        run_app(lambda url: webbrowser.open(url or "http://127.0.0.1:8790"), None)
        return

    import webview
    webview.settings["ALLOW_DOWNLOADS"] = True
    screen = webview.screens[0]
    small = screen.width < 1400 or screen.height < 860
    window = webview.create_window("Đọc Văn Bản", html=LOADING, width=min(1320, screen.width - 40),
                                   height=min(840, screen.height - 80), min_size=(760, 560), maximized=small,
                                   background_color="#14203a", text_select=True)
    hidden = threading.Event()

    def ready(url):
        if url is None:
            os._exit(0)
        window.load_url(url)

    def show():
        hidden.clear()
        window.show()
        window.restore()

    def wait_for_book():
        import app
        while hidden.is_set():
            if not app.running_book():
                os._exit(0)
            time.sleep(2)

    def closing():
        app = sys.modules.get("app")
        if app and hasattr(app, "running_book") and app.running_book():
            # Đang đọc sách thì chỉ ẩn cửa sổ, đọc xong tự thoát.
            hidden.set()
            window.hide()
            threading.Thread(target=wait_for_book, daemon=True).start()
            return False
        return True

    window.events.closing += closing
    webview.start(lambda: threading.Thread(target=run_app, args=(ready, show), daemon=True).start(),
                  gui="edgechromium", private_mode=False, storage_path=str(DATA / "webview"))
    os._exit(0)


if __name__ == "__main__":
    main()
