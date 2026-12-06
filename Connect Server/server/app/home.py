"""«Свой сервер» (1.4): pages of a home / school server started by connect_home.py.

* /c — public connection page (the QR code points here): «Открыть в Connect» hands the server address to the app
  (connect://server?url=…), installers from APPS_DIR can be downloaded.
* /home — local control panel: only from this computer (loopback, no proxy headers) and with the panel token
  printed in the server window. Shows the QR code, sign-in codes (no SMS on such a server), the administrator key.
"""
import glob
import hmac
import html
import json
import os
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from sqlalchemy import func, select

from . import sms
from .config import settings
from .util import pretty_phone

router = APIRouter(include_in_schema=False)
# filled by connect_home.py: addresses of this computer, data folder, administrator key file
STATE: dict = {"urls": [], "data_dir": None, "key_file": None, "version": ""}
APPS = {"android": ("*.apk", "application/vnd.android.package-archive", "Android"),
        "windows": ("*windows*.zip", "application/zip", "Windows"),
        "linux": ("*linux*.tar.gz", "application/gzip", "Linux")}


def _qr_svg(text: str, scale: int = 6) -> str:
    try:
        import segno
    except ImportError:  # QR codes are optional
        return ""
    return segno.make(text, error="m").svg_inline(scale=scale, dark="#1d1b1a", light="#ffffff", border=2, omitsize=True)


def runtime_file() -> str | None:
    return os.path.join(STATE["data_dir"], "home.json") if STATE.get("data_dir") else None


def load_runtime() -> dict:
    p = runtime_file()
    if p and os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    return {}


def save_runtime_settings() -> None:
    p = runtime_file()
    if not p:
        return
    data = load_runtime()
    data["show_code_in_app"] = settings.otp_show_in_app
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def app_file(kind: str) -> str | None:
    if not settings.apps_dir or kind not in APPS:
        return None
    files = sorted(glob.glob(os.path.join(settings.apps_dir, APPS[kind][0])), key=os.path.getmtime, reverse=True)
    return files[0] if files else None


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1"):
        return False
    # a tunnel or proxy on this computer also connects from loopback: never trust such requests
    return not any(h in request.headers for h in ("x-forwarded-for", "cf-connecting-ip", "x-real-ip", "forwarded",
                                                  "true-client-ip", "x-forwarded-host", "cf-ray"))


def _panel_ok(request: Request, t: str | None = None) -> bool:
    token = settings.home_panel_token
    given = t or request.cookies.get("connect_panel") or request.headers.get("x-connect-panel") or ""
    return bool(settings.home_mode and token and _local(request) and hmac.compare_digest(given, token))


STYLE = """
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:#f6f4f1;color:#1d1b1a}
.wrap{max-width:980px;margin:0 auto;padding:24px 16px 48px}
.top{display:flex;align-items:center;gap:14px;margin-bottom:18px}
.logo{width:48px;height:48px;border-radius:14px;background:linear-gradient(135deg,#ffc800,#d60303);flex:none}
h1{font-size:24px;margin:0}h2{font-size:18px;margin:0 0 10px}
.pill{display:inline-block;padding:4px 10px;border-radius:999px;background:#e7f6ea;color:#1b7a34;font-size:13px;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
.card{background:#fff;border-radius:18px;box-shadow:0 4px 24px rgba(0,0,0,.06);padding:20px}
.muted{color:#6b6460;font-size:14px;line-height:1.45}
.addr{font-size:22px;font-weight:700;letter-spacing:.3px;word-break:break-all;margin:8px 0}
.qr svg{width:100%;max-width:260px;height:auto;display:block;margin:6px auto}
button,a.btn{display:inline-block;border:0;border-radius:12px;padding:11px 16px;font-size:15px;font-weight:600;cursor:pointer;
 text-decoration:none;color:#1d1b1a;background:linear-gradient(90deg,#ffc800,#ff7a00,#d60303);margin:6px 6px 0 0}
button.sec,a.sec{background:#f1eeea}
table{width:100%;border-collapse:collapse;font-size:15px}td{padding:8px 4px;border-top:1px solid #f1eeea}
.code{font-size:22px;font-weight:800;letter-spacing:3px;font-variant-numeric:tabular-nums}
ol{padding-left:20px;margin:8px 0}li{margin:4px 0}
.warn{background:#fff4e5;border-radius:12px;padding:10px 12px;font-size:13px;color:#7a4b00;margin-top:10px}
.stat{display:flex;gap:18px;flex-wrap:wrap}.stat div{min-width:90px}.stat b{display:block;font-size:24px}
label.sw{display:flex;gap:10px;align-items:flex-start;margin-top:12px;font-size:14px}
code{background:#f1eeea;border-radius:8px;padding:2px 6px;font-size:13px;word-break:break-all}
"""


def _page(title: str, body: str, nonce: str = "", status: int = 200) -> HTMLResponse:
    csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; connect-src 'self'"
    if nonce:
        csp += f"; script-src 'nonce-{nonce}'"
    doc = (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
           f'initial-scale=1"><meta name="robots" content="noindex"><title>{html.escape(title)}</title><style>{STYLE}</style>'
           f'</head><body><div class="wrap">{body}</div></body></html>')
    return HTMLResponse(doc, status_code=status, headers={"Content-Security-Policy": csp, "Cache-Control": "no-store"})


# ---------- public connection page ----------
@router.get("/c", response_class=HTMLResponse)
def connect_page(request: Request):
    base = _base(request)
    link = "connect://server?url=" + quote(base, safe="")
    name = html.escape(settings.server_name or "Connect")
    apps = "".join(f'<a class="btn sec" href="/download/{k}">Скачать Connect для {APPS[k][2]}</a>'
                   for k in APPS if app_file(k))
    nonce = secrets.token_urlsafe(12)
    body = f"""<div class="top"><div class="logo"></div><div><h1>Подключение к Connect</h1>
<div class="muted">Сервер «{name}»</div></div></div>
<div class="card"><div class="muted">Адрес сервера</div><div class="addr">{html.escape(base)}</div>
<p class="muted" id="hint">Нажмите кнопку — Connect откроется и подключится к этому серверу. Дальше: «Начать общение» и вход по номеру телефона.</p>
<a class="btn" id="open" href="{html.escape(link)}">Открыть в Connect</a>{apps}
<p class="muted" style="margin-top:16px">Не открывается? Запустите Connect, на первом экране нажмите «Подключиться к серверу» и введите адрес выше.
{'' if apps else 'Приложение можно получить у администратора сервера.'}</p></div>
<script nonce="{nonce}">
const k=new URLSearchParams(location.hash.slice(1)).get('key');
if(k&&/^ck1\\.k[0-9a-f]{{16}}\\.[A-Za-z0-9_-]{{32,64}}$/.test(k)){{
 const a=document.getElementById('open');a.href=a.getAttribute('href')+'&key='+encodeURIComponent(k);a.textContent='Войти как администратор';
 document.getElementById('hint').textContent='Одноразовый вход администратора (без SMS): нажмите кнопку, Connect подключится к серверу и войдёт. Ссылка действует 10 минут и срабатывает один раз.';
 history.replaceState(null,'',location.pathname);
}}
</script>"""
    return _page("Подключение к Connect", body, nonce)


@router.get("/download/{kind}")
def download(kind: str):
    path = app_file(kind)
    if not path:
        return JSONResponse({"error": {"code": "not_found", "message": "Файл не найден"}}, status_code=404)
    return FileResponse(path, media_type=APPS[kind][1], filename=os.path.basename(path),
                        headers={"Cache-Control": "no-store"})


# ---------- local control panel ----------
@router.get("/home", response_class=HTMLResponse)
def panel(request: Request, t: str | None = None):
    if not _panel_ok(request, t):
        return _page("Connect Server", '<div class="card"><h2>Панель доступна только на компьютере с сервером</h2>'
                     '<p class="muted">Откройте ссылку из окна Connect Server.</p></div>', status=403)
    urls = STATE.get("urls") or [_base(request)]
    main = urls[0]
    nonce = secrets.token_urlsafe(12)
    other = "".join(f"<li><code>{html.escape(u)}</code></li>" for u in urls[1:])
    apps = "".join(f'<li>{APPS[k][2]}: <code>{html.escape(os.path.basename(app_file(k)))}</code></li>' for k in APPS if app_file(k))
    apps_dir = html.escape(settings.apps_dir or "apps")
    key_file = html.escape(STATE.get("key_file") or "")
    data_dir = html.escape(STATE.get("data_dir") or "")
    body = f"""<div class="top"><div class="logo"></div><div><h1>Connect Server <span class="pill">Работает</span></h1>
<div class="muted">«{html.escape(settings.server_name or 'Connect')}» · версия {html.escape(STATE.get('version') or '')}</div></div></div>
<div class="grid">
<div class="card"><h2>Подключить телефон</h2>
<div class="qr">{_qr_svg(main + '/c')}</div><div class="addr" style="text-align:center">{html.escape(main)}</div>
<ol class="muted"><li>Телефон — в той же Wi-Fi сети, что и этот компьютер.</li>
<li>Наведите камеру телефона на QR-код и откройте ссылку.</li>
<li>Нажмите «Открыть в Connect». Или в приложении: «Подключиться к серверу» → введите адрес.</li></ol>
<button class="sec" id="copy">Скопировать адрес</button>
{f'<p class="muted">Другие адреса этого компьютера (если основной не открывается):</p><ul>{other}</ul>' if other else ''}
<div class="warn">Не подключается? Разрешите Connect Server в брандмауэре Windows (запустите «Разрешить доступ в сети.bat») и проверьте, что сеть Wi-Fi в Windows — «Частная».</div></div>
<div class="card"><h2>Коды входа</h2><p class="muted">Этот сервер не отправляет SMS: код для входа по номеру появляется здесь и в окне сервера. Сообщите его человеку, который входит.</p>
<table id="codes"><tr><td class="muted">Пока никто не запрашивал код.</td></tr></table>
<label class="sw"><input type="checkbox" id="showcode"> <span>Показывать код сразу в приложении (для тестов). Любой, кто подключится к серверу, сможет войти по любому номеру — включайте только в своей сети.</span></label></div>
<div class="card"><h2>Вход администратора</h2><p class="muted">Аккаунт администратора входит без номера телефона — по файлу ключа (как SSH-ключ).
В приложении: «Войти по ключу» → выберите файл.</p>
<a class="btn" href="/home/key">Скачать файл ключа</a><button class="sec" id="pair">QR для входа с телефона</button>
<div id="pairbox" style="display:none"><div class="qr" id="pairqr"></div><p class="muted">Отсканируйте камерой телефона и нажмите «Войти как администратор». Код одноразовый, действует 10 минут. Не показывайте его другим.</p></div>
<p class="muted">Файл ключа: <code>{key_file}</code></p>
<p class="muted">В приложении у администратора есть раздел Профиль → «Администрирование»: Искры, Plus, ключи для тестовых аккаунтов, коды входа.</p></div>
<div class="card"><h2>Сервер</h2><div class="stat" id="stats"></div>
<p class="muted">Данные (база и файлы): <code>{data_dir}</code>. Резервная копия — скопируйте эту папку, когда сервер остановлен.</p>
<p class="muted">Приложения для друзей: положите установщики в папку <code>{apps_dir}</code> — они появятся на странице подключения.</p>{f'<ul class="muted">{apps}</ul>' if apps else ''}
<p class="muted">Остановить сервер: закройте окно Connect Server (или Ctrl+C в нём).</p></div>
</div>
<script nonce="{nonce}">
const H={{'X-Connect-Panel':'1'}};
document.getElementById('copy').onclick=()=>navigator.clipboard&&navigator.clipboard.writeText({json.dumps(main)});
const sc=document.getElementById('showcode');
sc.onchange=async()=>{{await fetch('/home/settings',{{method:'POST',headers:{{...H,'Content-Type':'application/json'}},body:JSON.stringify({{show_code_in_app:sc.checked}})}});}};
document.getElementById('pair').onclick=async()=>{{const r=await fetch('/home/pair',{{method:'POST',headers:H}});if(!r.ok)return;const j=await r.json();
 document.getElementById('pairqr').innerHTML=j.qr;document.getElementById('pairbox').style.display='block';}};
function esc(s){{return String(s).replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));}}
async function tick(){{try{{const r=await fetch('/home/state',{{headers:H}});if(!r.ok)return;const j=await r.json();
 sc.checked=j.show_code_in_app;
 const t=document.getElementById('codes');
 t.innerHTML=j.codes.length?j.codes.map(c=>`<tr><td>${{esc(c.phone)}}</td><td class="code">${{esc(c.code)}}</td><td class="muted">${{Math.ceil(c.expires_in/60)}} мин</td></tr>`).join(''):'<tr><td class="muted">Пока никто не запрашивал код.</td></tr>';
 document.getElementById('stats').innerHTML=`<div><b>${{j.users}}</b><span class="muted">пользователей</span></div><div><b>${{j.online}}</b><span class="muted">в сети</span></div><div><b>${{j.messages}}</b><span class="muted">сообщений</span></div>`;
}}catch(e){{}}}}
tick();setInterval(tick,3000);
</script>"""
    resp = _page("Connect Server", body, nonce)
    resp.set_cookie("connect_panel", settings.home_panel_token, httponly=True, samesite="strict", path="/home")
    return resp


def _panel_api_ok(request: Request) -> bool:
    # the custom header cannot be sent by other sites without a CORS preflight, the cookie is SameSite=Strict
    return request.headers.get("x-connect-panel") == "1" and _panel_ok(request, request.cookies.get("connect_panel"))


@router.get("/home/state")
def panel_state(request: Request):
    if not _panel_api_ok(request):
        return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
    from . import db as dbmod
    from .hub import hub
    from .models import Message, User
    with dbmod.SessionLocal() as db:
        users = db.execute(select(func.count()).select_from(User).where(User.deleted_at.is_(None))).scalar_one()
        messages = db.execute(select(func.count()).select_from(Message).where(Message.kind == "message")).scalar_one()
    return {"codes": [{"phone": pretty_phone(c["phone"]), "code": c["code"], "expires_in": c["expires_in"]}
                      for c in sms.recent_codes()],
            "show_code_in_app": settings.otp_show_in_app, "users": users, "messages": messages,
            "online": sum(1 for uid in list(hub.conns.keys()) if hub.online(uid))}


@router.post("/home/settings")
async def panel_settings(request: Request):
    if not _panel_api_ok(request):
        return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
    body = await request.json()
    if isinstance(body.get("show_code_in_app"), bool):
        settings.otp_show_in_app = body["show_code_in_app"]
        save_runtime_settings()
    return {"show_code_in_app": settings.otp_show_in_app}


@router.post("/home/pair")
def panel_pair(request: Request):
    """One-time administrator sign-in from a phone: QR → /c#key=… → «Войти как администратор»."""
    if not _panel_api_ok(request):
        return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
    from . import db as dbmod, loginkeys
    from .models import User
    with dbmod.SessionLocal() as db:
        admin = db.execute(select(User).where(User.role == "admin", User.deleted_at.is_(None))
                           .order_by(User.created_at)).scalars().first()
        if not admin:
            return JSONResponse({"error": {"code": "no_admin"}}, status_code=409)
        _, token = loginkeys.create_key(db, admin, "QR с панели сервера", ttl_minutes=10, one_time=True)
        db.commit()
    url = (STATE.get("urls") or [_base(request)])[0] + "/c#key=" + token
    return {"qr": _qr_svg(url), "expires_in": 600}


@router.get("/home/key")
def panel_key(request: Request):
    if not _panel_ok(request):
        return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
    path = STATE.get("key_file")
    if not path or not os.path.exists(path):
        return _page("Файл ключа", '<div class="card"><h2>Файл ключа не найден</h2><p class="muted">Перезапустите Connect Server '
                     'с параметром <code>--new-admin-key</code>, чтобы создать новый ключ (старые перестанут работать).</p></div>',
                     status=404)
    return FileResponse(path, media_type="application/octet-stream", filename=os.path.basename(path),
                        headers={"Cache-Control": "no-store"})


def favicon() -> Response:
    return Response(status_code=204)
