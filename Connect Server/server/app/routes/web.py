"""Small public HTML pages (no account data): invite landing page that hands the token to the installed app."""
import html
import re

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(include_in_schema=False)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Приглашение в Connect</title>
<style>
body{{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:#f6f4f1;color:#1d1b1a;display:flex;min-height:100vh;align-items:center;justify-content:center}}
.card{{background:#fff;border-radius:20px;box-shadow:0 6px 30px rgba(0,0,0,.08);padding:32px 28px;max-width:420px;margin:16px;text-align:center}}
.logo{{width:72px;height:72px;border-radius:20px;margin:0 auto 16px;background:linear-gradient(90deg,#ffc400,#e65100,#d50000)}}
h1{{font-size:22px;margin:0 0 8px}} p{{color:#6b6460;line-height:1.45;margin:8px 0}}
a.btn{{display:block;margin:20px 0 12px;padding:14px;border-radius:14px;color:#1d1b1a;font-weight:600;text-decoration:none;background:linear-gradient(90deg,#ffc400,#e65100,#d50000)}}
code{{display:block;word-break:break-all;background:#f1eeea;border-radius:10px;padding:10px;font-size:13px;color:#3b3633;user-select:all}}
</style></head><body><div class="card"><div class="logo"></div>
<h1>{title}</h1><p>{text}</p>{body}</div></body></html>"""


@router.get("/join/{token}", response_class=HTMLResponse)
def join_page(token: str):
    headers = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
               "Cache-Control": "no-store"}
    if not TOKEN_RE.match(token):
        return HTMLResponse(PAGE.format(title="Ссылка недействительна", text="Проверьте ссылку-приглашение.", body=""),
                            status_code=404, headers=headers)
    t = html.escape(token)
    body = (f'<a class="btn" href="connect://join/{t}">Открыть в Connect</a>'
            '<p>Если приложение не открылось, установите Connect, войдите и выберите «Вступить по ссылке», '
            'затем вставьте ссылку из адресной строки или этот код:</p>'
            f'<code>{t}</code>')
    return HTMLResponse(PAGE.format(title="Приглашение в чат Connect",
                                    text="Вас пригласили в групповой чат. Сообщения в Connect защищены сквозным шифрованием.",
                                    body=body), headers=headers)
