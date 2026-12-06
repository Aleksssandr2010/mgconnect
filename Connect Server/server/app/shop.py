"""«Искры» and «Лавка» (1.4): an earn-only currency and cosmetic items (avatar decorations, name plates, profile
effects, bundles). The server is the only source of truth: balances come from the ledger (spark_ledger), rewards
are checked against data the server already has (no message contents — they are end-to-end encrypted), and only
owned items can be equipped. Item art is drawn by the apps; unknown ids are ignored by older clients.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .events import emit
from .models import Chat, Device, Invite, Message, SparkTx, User, UserItem
from .util import ApiError, iso, is_plus, now

# id, kind (deco | plate | fx), title, price in sparks
_ITEMS = [
    ("d_flame", "deco", "Огонёк", 450), ("d_angel", "deco", "Ангел", 500), ("d_cat", "deco", "Кошачьи ушки", 350),
    ("d_butterfly", "deco", "Бабочки", 450), ("d_moon", "deco", "Месяц", 500), ("d_snow", "deco", "Снегопад", 400),
    ("d_neon", "deco", "Неон", 400), ("d_glitch", "deco", "Глитч", 550), ("d_sakura", "deco", "Сакура", 450),
    ("d_orbit", "deco", "Орбита", 500), ("d_crown", "deco", "Корона", 600), ("d_headphones", "deco", "Наушники", 350),
    ("d_hearts", "deco", "Сердечки", 350), ("d_sparkle", "deco", "Искорки", 300),
    ("p_aurora", "plate", "Северное сияние", 350), ("p_sunset", "plate", "Закат", 300),
    ("p_night", "plate", "Звёздная ночь", 350), ("p_sakura", "plate", "Сакура", 300), ("p_waves", "plate", "Волны", 250),
    ("p_circuit", "plate", "Схема", 350), ("p_fire", "plate", "Пламя", 350), ("p_frost", "plate", "Иней", 300),
    ("p_leopard", "plate", "Пятна барса", 300), ("p_notebook", "plate", "Тетрадь", 200), ("p_candy", "plate", "Карамель", 250),
    ("f_confetti", "fx", "Конфетти", 400), ("f_snow", "fx", "Снегопад", 400), ("f_hearts", "fx", "Сердечки", 400),
    ("f_stars", "fx", "Звездопад", 450), ("f_sparks", "fx", "Искры", 450), ("f_petals", "fx", "Лепестки", 400),
    ("f_bubbles", "fx", "Пузыри", 350), ("f_pixels", "fx", "Пиксели", 400),
]
ITEMS = {i: {"id": i, "kind": k, "title": t, "price": p} for i, k, t, p in _ITEMS}
NEW_ITEMS = {"d_glitch", "d_headphones", "p_circuit", "f_pixels"}
# bundles: 20 % off the items the buyer does not own yet
BUNDLES = {
    "b_night": ("Ночь", ["d_moon", "p_night", "f_stars"]),
    "b_fire": ("Пламя", ["d_flame", "p_fire", "f_sparks"]),
    "b_winter": ("Зима", ["d_snow", "p_frost", "f_snow"]),
    "b_sakura": ("Сакура", ["d_sakura", "p_sakura", "f_petals"]),
    "b_cyber": ("Кибер", ["d_glitch", "p_circuit", "f_pixels"]),
    "b_love": ("Любовь", ["d_hearts", "p_candy", "f_hearts"]),
    "b_sky": ("Небо", ["d_angel", "p_aurora", "f_bubbles"]),
}
BUNDLE_DISCOUNT = 20
PLUS_DISCOUNT = 20
SLOTS = {"deco": "deco", "nameplate": "plate", "profile_fx": "fx"}  # user column -> item kind

# quests: id, period (once | daily | weekly | monthly), title, hint, reward
QUESTS = [
    ("welcome", "once", "Добро пожаловать в Лавку", "Первые Искры — в подарок", 100),
    ("daily", "daily", "Загляни сегодня", "Каждый день; каждый 7-й день подряд — ещё +50", 10),
    ("profile", "once", "Заполни визитку", "Фото профиля и пара слов «о себе»", 50),
    ("color", "once", "Выбери цвет профиля", "Профиль → Изменить → Визитка", 20),
    ("first_msg", "once", "Напиши первое сообщение", "Кому угодно — хоть себе в Блокнот", 20),
    ("group", "once", "Создай группу", "Для класса, кружка или друзей", 40),
    ("device2", "once", "Подключи второе устройство", "Например, Connect на компьютере", 40),
    ("invite", "once", "Позови друга", "Кто-то вступил в группу по твоей ссылке-приглашению", 50),
    ("w_chats", "weekly", "Общайся в 3 чатах", "Напиши в 3 разных чата за неделю", 30),
    ("w_days", "weekly", "5 дней на связи", "Забирай ежедневную награду 5 дней за неделю", 40),
    ("plus", "monthly", "Бонус Connect Plus", "Каждый месяц, пока активен Plus", 150),
]
STREAK_BONUS = 50
DAILY_REF = "daily:"


# ---------- helpers ----------
def _tz(u: User):
    try:
        return ZoneInfo(u.focus_tz or "Europe/Moscow")
    except Exception:
        return ZoneInfo("UTC")


def _today(u: User) -> date:
    return datetime.now(_tz(u)).date()


def _week_start(u: User) -> date:
    d = _today(u)
    return d - timedelta(days=d.weekday())


def _week_id(u: User) -> str:
    y, w, _ = _today(u).isocalendar()
    return f"{y}-W{w:02d}"


def _week_start_utc(u: User) -> datetime:
    # UTC: SQLite keeps timestamps as UTC wall-clock strings, so the comparison must be in UTC too
    return datetime.combine(_week_start(u), datetime.min.time(), tzinfo=_tz(u)).astimezone(timezone.utc)


def locked_user(db, uid: str) -> User:
    return db.execute(select(User).where(User.id == uid).with_for_update()
                      .execution_options(populate_existing=True)).scalar_one()


def owned_ids(db, uid: str) -> set[str]:
    return set(db.execute(select(UserItem.item_id).where(UserItem.user_id == uid)).scalars())


def apply(db, uid: str, delta: int, reason: str, ref: str, note: str = "") -> bool:
    """Credits/debits sparks once per (user, reason, ref). False when that operation was already applied."""
    from .routes.messages import insert_ignore
    u = locked_user(db, uid)
    if delta < 0 and (u.sparks or 0) + delta < 0:
        raise ApiError(402, "not_enough_sparks", "Не хватает Искр")
    if not insert_ignore(db, SparkTx, user_id=uid, delta=delta, reason=reason, ref=ref[:80], note=(note or "")[:100],
                         created_at=now()):
        return False
    u.sparks = (u.sparks or 0) + delta
    db.flush()  # the next locked_user() refreshes the row (populate_existing) and must not drop this change
    return True


def grant_item(db, uid: str, item_id: str, source: str, from_user: str | None = None) -> bool:
    from .routes.messages import insert_ignore
    if item_id not in ITEMS:
        raise ApiError(404, "not_found", "Такого предмета нет")
    return insert_ignore(db, UserItem, user_id=uid, item_id=item_id, source=source, from_user_id=from_user,
                         acquired_at=now())


def price_of(user: User, product: str, owned: set[str]) -> tuple[int, int, list[str]]:
    """(price for this user, price without discounts, items that would be added)."""
    if product in ITEMS:
        items = [product] if product not in owned else []
        base = ITEMS[product]["price"]
        price = base
    elif product in BUNDLES:
        items = [i for i in BUNDLES[product][1] if i not in owned]
        base = sum(ITEMS[i]["price"] for i in BUNDLES[product][1])
        price = round(sum(ITEMS[i]["price"] for i in items) * (100 - BUNDLE_DISCOUNT) / 100)
    else:
        raise ApiError(404, "not_found", "Такого предмета нет")
    if is_plus(user):
        price = round(price * (100 - PLUS_DISCOUNT) / 100)
    return int(price), int(base), items


# ---------- quests ----------
def _progress(db, u: User, qid: str) -> tuple[int, int]:
    """(done, goal) from data the server already has."""
    if qid in ("welcome", "daily"):
        return 1, 1
    if qid == "profile":
        return int(bool(u.avatar)) + int(bool((u.bio or "").strip())), 2
    if qid == "color":
        return int(bool(u.profile_color)), 1
    if qid == "first_msg":
        return int(db.execute(select(Message.id).where(Message.sender_id == u.id, Message.kind == "message").limit(1))
                   .first() is not None), 1
    if qid == "group":
        return int(db.execute(select(Chat.id).where(Chat.created_by == u.id, Chat.type == "group").limit(1))
                   .first() is not None), 1
    if qid == "device2":
        return min(2, db.execute(select(func.count()).select_from(Device).where(Device.user_id == u.id)).scalar_one()), 2
    if qid == "invite":
        return min(1, db.execute(select(func.coalesce(func.sum(Invite.uses), 0)).where(Invite.created_by == u.id))
                   .scalar_one() or 0), 1
    if qid == "w_chats":
        n = db.execute(select(func.count(func.distinct(Message.chat_id))).where(
            Message.sender_id == u.id, Message.kind == "message", Message.created_at >= _week_start_utc(u))).scalar_one()
        return min(3, n), 3
    if qid == "w_days":
        start = _week_start(u)
        refs = [DAILY_REF + (start + timedelta(days=i)).isoformat() for i in range(7)]
        n = db.execute(select(func.count()).select_from(SparkTx).where(
            SparkTx.user_id == u.id, SparkTx.reason == "quest", SparkTx.ref.in_(refs))).scalar_one()
        return min(5, n), 5
    if qid == "plus":
        return int(is_plus(u)), 1
    return 0, 1


def _ref(u: User, qid: str, period: str) -> str:
    if period == "once":
        return "q:" + qid
    if period == "daily":
        return DAILY_REF + _today(u).isoformat()
    if period == "weekly":
        return f"{qid}:{_week_id(u)}"
    return f"{qid}:{_today(u).strftime('%Y-%m')}"


def quests(db, u: User) -> list[dict]:
    done_refs = set(db.execute(select(SparkTx.ref).where(SparkTx.user_id == u.id, SparkTx.reason == "quest")).scalars())
    out = []
    for qid, period, title, hint, reward in QUESTS:
        if qid == "plus" and not is_plus(u):
            continue
        claimed = _ref(u, qid, period) in done_refs
        if claimed and period == "once":
            continue  # finished one-time quests leave the list
        done, goal = _progress(db, u, qid)
        out.append({"id": qid, "period": period, "title": title, "hint": hint, "reward": reward, "progress": done,
                    "goal": goal, "claimed": claimed, "claimable": not claimed and done >= goal})
    return out


def claim(db, u: User, qid: str) -> dict:
    q = next((q for q in QUESTS if q[0] == qid), None)
    if not q:
        raise ApiError(404, "not_found", "Задание не найдено")
    _, period, title, _, reward = q
    done, goal = _progress(db, u, qid)
    if done < goal:
        raise ApiError(409, "quest_not_done", "Задание ещё не выполнено")
    bonus = 0
    if not apply(db, u.id, reward, "quest", _ref(u, qid, period), title):
        raise ApiError(409, "quest_claimed", "Награда уже получена")
    if period == "daily":
        u = locked_user(db, u.id)
        today = _today(u)
        u.streak = (u.streak or 0) + 1 if u.streak_day == (today - timedelta(days=1)).isoformat() else 1
        u.streak_day = today.isoformat()
        if u.streak % 7 == 0 and apply(db, u.id, STREAK_BONUS, "streak", today.isoformat(), f"Серия {u.streak} дней"):
            bonus = STREAK_BONUS
    _changed(db, u)
    return {"reward": reward, "bonus": bonus}


# ---------- purchases ----------
def buy(db, buyer: User, product: str, recipient: User | None = None) -> dict:
    target = recipient or buyer
    owned = owned_ids(db, target.id)
    price, _, items = price_of(buyer, product, owned)
    if not items:
        raise ApiError(409, "already_owned", "Это уже есть у получателя" if recipient else "Это уже есть у тебя")
    title = ITEMS[product]["title"] if product in ITEMS else "Набор «" + BUNDLES[product][0] + "»"
    if recipient:
        ok = apply(db, buyer.id, -price, "gift", f"{product}:{target.id}", f"Подарок: {title}")
    else:
        ok = apply(db, buyer.id, -price, "buy", product, title)
    if not ok:
        raise ApiError(409, "already_owned", "Покупка уже совершена")
    for i in items:
        grant_item(db, target.id, i, "gift" if recipient else "buy", buyer.id if recipient else None)
    _changed(db, buyer)
    if recipient:
        emit(db, [recipient.id], "shop.gift", {"from": buyer.id, "from_name": buyer.display_name or ("@" + (buyer.tag or "")),
                                               "product": product, "items": items, "title": title})
        _changed(db, recipient)
    return {"price": price, "added": items}


def equip(db, u: User, slot: str, item: str | None) -> None:
    if slot not in SLOTS:
        raise ApiError(400, "bad_slot", "Неизвестный слот")
    if item is not None:
        meta = ITEMS.get(item)
        if not meta or meta["kind"] != SLOTS[slot]:
            raise ApiError(400, "bad_item", "Этот предмет сюда не подходит")
        if item not in owned_ids(db, u.id):
            raise ApiError(402, "not_owned", "Сначала получи этот предмет в Лавке")
    setattr(u, slot, item)
    from .logic import broadcast_profile
    broadcast_profile(db, u)


def _changed(db, u: User) -> None:
    emit(db, [u.id], "shop.updated", {"sparks": u.sparks or 0})


# ---------- serialisation ----------
def catalog(db, u: User) -> dict:
    owned = owned_ids(db, u.id)
    items = []
    for i, meta in ITEMS.items():
        price, base, _ = price_of(u, i, owned)
        items.append({**meta, "price": price, "base_price": base, "owned": i in owned, "new": i in NEW_ITEMS})
    bundles = []
    for b, (title, ids) in BUNDLES.items():
        price, base, missing = price_of(u, b, owned)
        bundles.append({"id": b, "title": title, "items": ids, "price": price, "base_price": base,
                        "owned": not missing, "discount": round(100 - price * 100 / base) if base else 0})
    return {"sparks": u.sparks or 0, "plus": is_plus(u), "plus_discount": PLUS_DISCOUNT, "bundle_discount": BUNDLE_DISCOUNT,
            "items": items, "bundles": bundles, "streak": u.streak or 0, "quests": quests(db, u),
            "equipped": {"deco": u.deco, "nameplate": u.nameplate, "profile_fx": u.profile_fx}}


def history(db, u: User, limit: int = 50) -> list[dict]:
    rows = db.execute(select(SparkTx).where(SparkTx.user_id == u.id).order_by(SparkTx.id.desc()).limit(limit)).scalars()
    return [{"delta": r.delta, "reason": r.reason, "note": r.note, "at": iso(r.created_at)} for r in rows]
