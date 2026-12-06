"""Operator CLI: python -m app.cli <command>."""
import argparse
import sys

from sqlalchemy import select

from . import db as dbmod
from .models import User
from .routes.misc import audit, grant_plus
from .util import iso, new_id, normalize_phone


def find(db, who: str) -> User:
    u = db.execute(select(User).where(User.tag_lower == who.lstrip("@").lower())).scalar_one_or_none()
    if not u and (who.startswith("+") or who.isdigit()):
        u = db.execute(select(User).where(User.phone == normalize_phone(who))).scalar_one_or_none()
    if not u:
        sys.exit(f"user not found: {who}")
    return u


def main():
    p = argparse.ArgumentParser(prog="connect-cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grant-plus"); g.add_argument("user"); g.add_argument("--days", type=int, default=30)
    r = sub.add_parser("set-role"); r.add_argument("user"); r.add_argument("role", choices=["user", "moderator", "admin"])
    sub.add_parser("cleanup")
    pc = sub.add_parser("promo-create", help="new Connect Plus promo code")
    pc.add_argument("--days", type=int, default=30); pc.add_argument("--uses", type=int, default=None)
    pc.add_argument("--expires-days", type=int, default=None); pc.add_argument("--code", default=None)
    pc.add_argument("--note", default=""); pc.add_argument("--sparks", type=int, default=0)
    gs = sub.add_parser("grant-sparks", help="add (or take with a negative number) «Искры»")
    gs.add_argument("user"); gs.add_argument("amount", type=int); gs.add_argument("--note", default="")
    kc = sub.add_parser("key-create", help="key file for signing in without SMS (existing user or a new account)")
    kc.add_argument("user", nargs="?", help="@tag or +phone of an existing account")
    kc.add_argument("--new", metavar="NAME", help="create a new account without a phone number")
    kc.add_argument("--role", choices=["user", "moderator", "admin"], default="user")
    kc.add_argument("--server", action="append", default=[], help="server address written into the file (repeatable)")
    kc.add_argument("--out", help="file name (default: Connect-<tag>.connectkey)")
    kr = sub.add_parser("key-revoke"); kr.add_argument("key_id")
    sub.add_parser("keys", help="active sign-in keys")
    sub.add_parser("payments", help="last 50 payments")
    rf = sub.add_parser("refund", help="refund a payment and revoke its Plus period"); rf.add_argument("payment_id")
    a = p.parse_args()
    with dbmod.SessionLocal() as db:
        if a.cmd == "grant-plus":
            u = find(db, a.user)
            grant_plus(db, u, a.days, "admin", "cli-" + new_id())
            audit(db, None, "plus.grant.cli", f"{u.id}:{a.days}")
            db.commit()
            print("plus_until", iso(u.plus_until))
        elif a.cmd == "set-role":
            u = find(db, a.user)
            u.role = a.role
            audit(db, None, "role.set.cli", f"{u.id}:{a.role}")
            db.commit()
            print("ok")
        elif a.cmd == "promo-create":
            from datetime import timedelta
            from .plus import create_promo
            from .util import now
            exp = now() + timedelta(days=a.expires_days) if a.expires_days else None
            code = create_promo(db, a.days, a.uses, exp, a.note, a.code, None, sparks=a.sparks)
            audit(db, None, "promo.create.cli", f"{code.id}:{code.days}:{code.sparks}")
            db.commit()
            print(code.code, f"days={code.days}", f"sparks={code.sparks}", f"uses={code.max_uses or 'unlimited'}",
                  f"expires={iso(code.expires_at)}")
        elif a.cmd == "grant-sparks":
            from . import shop
            u = find(db, a.user)
            shop.apply(db, u.id, a.amount, "admin", "cli-" + new_id(), a.note or "От администратора")
            shop._changed(db, u)
            audit(db, None, "sparks.grant.cli", f"{u.id}:{a.amount}")
            db.commit()
            print("sparks", u.sparks)
        elif a.cmd == "key-create":
            import os
            import re
            import secrets as _s
            from .loginkeys import create_key, key_file_text
            from .util import now
            if bool(a.user) == bool(a.new):
                sys.exit("give @tag of an existing account or --new NAME")
            if a.new:
                u = User(id=new_id(), phone="key:" + _s.token_hex(8), display_name=a.new[:64], bio="", role=a.role,
                         created_at=now(), event_seq=0)
                db.add(u)
                db.flush()
            else:
                u = find(db, a.user)
            key, token = create_key(db, u, "Ключ из консоли")
            audit(db, None, "key.create.cli", f"{u.id}:{key.id}")
            servers = a.server or ["http://127.0.0.1:8000"]
            name = a.out or "Connect-" + (re.sub(r"[^\w\-]+", "_", u.tag or u.display_name or "account").strip("_")[:40] or "account") + ".connectkey"
            with open(name, "w", encoding="utf-8") as f:
                f.write(key_file_text(token, servers, u))
            db.commit()
            print("key", key.id, "->", os.path.abspath(name))
        elif a.cmd == "key-revoke":
            from .models import LoginKey
            from .util import now
            k = db.get(LoginKey, a.key_id)
            if not k:
                sys.exit("key not found")
            k.revoked_at = k.revoked_at or now()
            audit(db, None, "key.revoke.cli", k.id)
            db.commit()
            print("revoked", k.id)
        elif a.cmd == "keys":
            from .models import LoginKey
            for k, u in db.execute(select(LoginKey, User).join(User, User.id == LoginKey.user_id)
                                   .where(LoginKey.revoked_at.is_(None))):
                print(k.id, u.tag or u.display_name, k.name, "created", iso(k.created_at), "used", iso(k.last_used_at))
        elif a.cmd == "payments":
            from .models import Payment
            for pay in db.execute(select(Payment).order_by(Payment.created_at.desc()).limit(50)).scalars():
                print(pay.id, pay.status, pay.provider, pay.plan, pay.amount / 100, "RUB", iso(pay.created_at),
                      "gift" if pay.recipient_id != pay.user_id else "")
        elif a.cmd == "refund":
            from .plus import locked_payment, refund
            pay = locked_payment(db, id=a.payment_id)
            if not pay:
                sys.exit("payment not found")
            print("refund:", refund(db, pay))
            audit(db, None, "payment.refund.cli", pay.id)
            db.commit()
        elif a.cmd == "cleanup":
            from .tasks import cleanup_once
            print("removed uploads:", cleanup_once())


if __name__ == "__main__":
    main()
