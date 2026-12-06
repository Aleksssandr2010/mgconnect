"""Connect Server — your own computer as the server for the Connect apps («Свой сервер», 1.4).

    python connect_home.py [--port 8000] [--name "Сервер класса"] [--data DIR] [--no-browser] [--new-admin-key]

What it does: keeps everything in one data folder (SQLite database, files, settings), applies database migrations,
creates the administrator account with a key file (sign-in without SMS) on the first start, shows the address and a QR
code for phones, opens the local control panel in the browser and runs the server on all network interfaces.
This server sends no SMS: sign-in codes appear in this window and on the panel.
"""
import argparse
import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent          # .../server
ROOT = HERE.parent if (HERE.parent / "python").is_dir() else HERE  # Windows package: <root>/server + <root>/python
VERSION = "1.4.0"
KEY_FILE_NAME = "Ключ администратора.connectkey"


def color(code: str, text: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if sys.stdout.isatty() or os.name == "nt" else text


def lan_ips() -> list[str]:
    """Private IPv4 addresses of this computer, the one of the default route first."""
    found: list[str] = []

    def add(ip: str):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return
        if a.version == 4 and not a.is_loopback and not a.is_link_local and (a.is_private or a in ipaddress.ip_network("100.64.0.0/10")):
            if ip not in found:
                found.append(ip)
    for probe in ("8.8.8.8", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 80))  # UDP connect sends nothing; it only picks the outgoing interface
                add(s.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    # virtual adapters (VirtualBox, Hyper-V/WSL) last
    return sorted(found, key=lambda ip: (found.index(ip) > 0 and (ip.startswith("192.168.56.") or ip.startswith("172.")), found.index(ip)))


def free_port(preferred: int) -> int:
    for port in [preferred] + list(range(8000, 8011)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    sys.exit("Не удалось найти свободный порт 8000–8010. Закройте другие программы-серверы или укажите --port.")


def terminal_qr(text: str) -> str:
    """QR code for the console: dark modules on a light background (half blocks, 2 rows per line)."""
    try:
        import segno
    except ImportError:
        return ""
    m = [list(r) for r in segno.make(text, error="m").matrix]
    n, q = len(m), 2
    size = n + 2 * q
    grid = [[0] * size for _ in range(size)]
    for y in range(n):
        for x in range(n):
            grid[y + q][x + q] = 1 if m[y][x] else 0
    if size % 2:
        grid.append([0] * size)
    lines = []
    for y in range(0, len(grid), 2):
        row = ""
        for x in range(size):
            top, bottom = grid[y][x], grid[y + 1][x]
            row += "█" if top and bottom else "▀" if top else "▄" if bottom else " "
        lines.append("   \x1b[30;107m" + row + "\x1b[0m")
    return "\n".join(lines)


def load_conf(data: Path) -> dict:
    p = data / "home.json"
    conf = {}
    if p.exists():
        try:
            conf = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            conf = {}
    changed = False
    for k, v in (("secret_key", lambda: secrets.token_urlsafe(48)), ("panel_token", lambda: secrets.token_urlsafe(18))):
        if not conf.get(k):
            conf[k] = v()
            changed = True
    if changed:
        p.write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")
    return conf


def enable_ansi_windows() -> None:
    """Colors and the QR code use ANSI sequences: switch them on in the classic Windows console (conhost)."""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        for std in (-11, -12):  # stdout, stderr
            h = k.GetStdHandle(std)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        os.system("")  # the old trick: cmd.exe leaves the mode switched on


def main():
    if os.name == "nt":
        enable_ansi_windows()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Connect Server — свой сервер Connect на этом компьютере")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--name", default=None, help="название сервера (видно на странице подключения)")
    ap.add_argument("--data", default=None, help="папка данных (по умолчанию data рядом с программой)")
    ap.add_argument("--no-browser", action="store_true", help="не открывать панель в браузере")
    ap.add_argument("--new-admin-key", action="store_true", help="создать новый файл ключа администратора (старые ключи отзываются)")
    a = ap.parse_args()

    data = Path(a.data or os.environ.get("CONNECT_DATA") or ROOT / "data").resolve()
    (data / "blobs").mkdir(parents=True, exist_ok=True)
    apps = ROOT / "apps"
    apps.mkdir(exist_ok=True)
    conf = load_conf(data)
    port = free_port(a.port or int(conf.get("port") or 8000))
    name = (a.name or conf.get("server_name") or f"Connect · {socket.gethostname()}")[:60]
    ips = lan_ips()
    urls = [f"http://{ip}:{port}" for ip in ips] or [f"http://127.0.0.1:{port}"]
    os.environ.update({
        "CONNECT_ENV": "development", "CONNECT_HOME": "1", "SMS_PROVIDER": "console",
        "DATABASE_URL": "sqlite:///" + (data / "connect.db").as_posix(), "BLOB_BACKEND": "local",
        "BLOB_DIR": str(data / "blobs"), "SECRET_KEY": conf["secret_key"], "CONNECT_HOME_TOKEN": conf["panel_token"],
        "SERVER_NAME": name, "APPS_DIR": str(apps), "PUBLIC_URL": urls[0], "PAYMENTS_PROVIDER": "demo",
        "OTP_RESEND_SECONDS": os.environ.get("OTP_RESEND_SECONDS", "30"),
        "OTP_SHOW_IN_APP": "1" if conf.get("show_code_in_app") else "0",
    })
    sys.path.insert(0, str(HERE))
    os.chdir(HERE)

    print(color("1;33", "\n  Connect Server ") + VERSION + " — запускаю…", flush=True)
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(HERE / "alembic.ini"))
    cfg.set_main_option("script_location", str(HERE / "alembic"))
    command.upgrade(cfg, "head")

    from app import db as dbmod, home, loginkeys
    from app.models import LoginKey, User
    from app.util import now
    home.STATE.update({"urls": urls, "data_dir": str(data), "version": VERSION})
    key_path = (ROOT if ROOT != HERE else data) / KEY_FILE_NAME  # package: next to «Connect Server.exe»
    with dbmod.SessionLocal() as db:
        if a.new_admin_key:
            for k in db.query(LoginKey).join(User, User.id == LoginKey.user_id).filter(
                    User.role == "admin", LoginKey.revoked_at.is_(None), LoginKey.one_time.is_(False)):
                k.revoked_at = now()
            db.flush()
        admin, text = loginkeys.ensure_admin(db, urls + [f"http://127.0.0.1:{port}"])
        db.commit()
    if text:
        key_path.write_text(text, encoding="utf-8")
    home.STATE["key_file"] = str(key_path)

    panel = f"http://127.0.0.1:{port}/home?t={conf['panel_token']}"
    line = "  " + "─" * 66
    print(line)
    print(color("1", f"  «{name}» работает") + "  (это окно не закрывайте — иначе сервер остановится)")
    print(line)
    print("  Адрес для приложений:  " + color("1;32", urls[0]))
    for u in urls[1:]:
        print("  Другие адреса:         " + u)
    print("\n  Подключить телефон (та же Wi-Fi сеть): наведите камеру на QR-код и нажмите «Открыть в Connect»,")
    print("  или в приложении: «Подключиться к серверу» → введите адрес.\n")
    qr = terminal_qr(urls[0] + "/c")
    if qr:
        print(qr)
    print("\n  Панель управления (только на этом компьютере):\n  " + color("36", panel))
    print("\n  Вход администратора без SMS: в приложении «Войти по ключу» → файл")
    print("  " + color("36", str(key_path)) + ("  (создан сейчас)" if text else ""))
    print("\n  SMS этот сервер не отправляет: коды входа появятся здесь и в панели.")
    if os.name == "nt":
        print("  Windows спросит про брандмауэр — разрешите доступ (или запустите «Разрешить доступ в сети.bat»).")
    else:
        print(f"  Если телефоны не подключаются — откройте порт {port}/tcp в брандмауэре этого компьютера.")
    print("  Остановить: закройте окно или нажмите Ctrl+C.")
    print(line, flush=True)

    if not a.no_browser:
        def open_panel():
            for _ in range(60):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.5)
            try:
                webbrowser.open(panel)
            except Exception:
                pass
        threading.Thread(target=open_panel, daemon=True).start()

    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, log_level="warning", access_log=False,
                proxy_headers=False, ws_ping_interval=20, ws_ping_timeout=20)
    print("\n  Connect Server остановлен.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n  Connect Server остановлен.")
