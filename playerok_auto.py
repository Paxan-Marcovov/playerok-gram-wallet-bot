"""Автомат Playerok -> GRAM (встраивается в gram_bot.py).
Каждые 20 с: новые оплаченные продажи (PAID) -> пишем покупателю в чат заказа просьбу прислать юзернейм ->
ждём юзернейм в чате -> отправляем 0,10 GRAM -> пишем «готово, подтвердите заказ» -> отмечаем сделку выполненной.
Обо всём сообщаем владельцу в Telegram и пишем в журнал. Одна сделка = одна отправка."""
import asyncio, json, re
from datetime import datetime, timezone
from pathlib import Path
from PlayerokAPI import Account

H = Path(__file__).parent
DEALS = H / "deals.json"
POLL = 20
ASK = ("Здравствуйте! Спасибо за покупку 🙌\n"
       "Напишите, пожалуйста, сюда ваш юзернейм в Telegram (например @username) — "
       "на ваш Telegram-кошелёк придёт 0,10 GRAM для активации.")
DONE = ("Готово ✅ На кошелёк @{u} отправлено 0,10 GRAM — кошелёк активирован.\n"
        "Пожалуйста, подтвердите заказ 🙏 Спасибо!")
NO_USER = "Не нашёл в Telegram пользователя @{u}. Проверьте, пожалуйста, юзернейм и напишите ещё раз."
UN_RE = re.compile(r"(?:@|t\.me/)([A-Za-z][A-Za-z0-9_]{3,31})|^\s*([A-Za-z][A-Za-z0-9_]{4,31})\s*$")


def load():
    return json.loads(DEALS.read_text(encoding="utf-8")) if DEALS.exists() else {}


def save(d):
    DEALS.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


async def run(send_gram, notify, log):
    """send_gram(username) -> (code, text); code in ok|dup|nouser|nowallet|limit|lowbal|error"""
    acc = Account((H / "playerok_token.txt").read_text().strip())
    me = await acc.get_me()
    log(f"🛒 Playerok: вошёл как {me.username}, слежу за продажами каждые {POLL} с")
    db = load()
    first = not DEALS.exists()
    while True:
        try:
            page = await acc.deals.search(filter={"userId": me.id, "direction": "OUT"}, first=20)
            for d in page.items:
                st = str(d.status.value if hasattr(d.status, "value") else d.status)
                rec = db.get(d.id)
                if rec is None:
                    if first or st != "PAID":   # старые сделки при первом запуске не трогаем
                        db[d.id] = {"state": "skip", "status": st}; continue
                    buyer = getattr(d.user, "username", "?")
                    item = getattr(d.item, "name", "") or ""
                    log(f"🛒 новый заказ {d.id} от {buyer}: «{item}» — прошу юзернейм")
                    rec = db[d.id] = {"state": "wait", "chat": d.chat_id, "buyer": buyer,
                                      "since": datetime.now(timezone.utc).isoformat(), "tries": 0}
                    # вдруг юзернейм уже в комментарии к заказу
                    pre = (d.comment_from_buyer or "") + " " + " ".join(str(getattr(f, "value", "")) for f in d.obtaining_fields)
                    m = UN_RE.search(pre)
                    if m:
                        rec["pre"] = m.group(1) or m.group(2)
                    else:
                        await acc.chats.send(d.chat_id, ASK)
                    await notify(f"🛒 Новый заказ на Playerok от {buyer}\n«{item}»\nЖду юзернейм от покупателя…")
                elif rec["state"] == "wait" and st in ("ROLLED_BACK", "FAILED"):
                    rec["state"] = "cancel"; log(f"🛒 заказ {d.id} отменён ({st})")
                    await notify(f"↩️ Заказ от {rec['buyer']} отменён — ничего не отправлял")
                if rec.get("state") == "wait":
                    await handle_wait(acc, me, d, rec, send_gram, notify, log)
            first = False
            save(db)
        except Exception as e:
            log(f"⚠️ Playerok: {type(e).__name__}: {str(e)[:200]}")
            if "401" in str(e) or "Unauthorized" in type(e).__name__ or "Token" in type(e).__name__:
                await notify("⚠️ Playerok: вход слетел (токен устарел) — нужно обновить токен")
                await asyncio.sleep(1800)
        await asyncio.sleep(POLL)


async def handle_wait(acc, me, d, rec, send_gram, notify, log):
    cand = rec.pop("pre", None)
    if not cand:
        page = await acc.chats.messages(rec["chat"], limit=20)
        seen = set(rec.get("seen", []))
        for msg in sorted(page.items, key=lambda x: x.created_at or datetime.min.replace(tzinfo=timezone.utc)):
            if msg.id in seen or not msg.text or (msg.user and msg.user.id == me.id):
                continue
            if msg.created_at and msg.created_at.isoformat() < rec["since"][:19]:
                continue
            seen.add(msg.id)
            mm = UN_RE.search(msg.text.strip())
            if mm:
                cand = mm.group(1) or mm.group(2)
        rec["seen"] = list(seen)[-50:]
    if not cand:
        return
    log(f"🛒 заказ {d.id}: покупатель прислал @{cand}")
    code, text = await send_gram(cand)
    await notify(f"🛒 Заказ от {rec['buyer']} → @{cand}\n{text}")
    if code == "ok":
        await acc.chats.send(rec["chat"], DONE.format(u=cand))
        try:
            await acc.deals.update(d.id, {"status": "SENT"})
            log(f"🛒 заказ {d.id}: отмечен выполненным")
        except Exception as e:
            log(f"⚠️ заказ {d.id}: не смог отметить выполненным ({type(e).__name__}) — отметьте вручную")
            await notify("⚠️ Не смог сам нажать «выполнено» в сделке — нажмите вручную")
        rec.update(state="done", user=cand)
    elif code == "nouser":
        await acc.chats.send(rec["chat"], NO_USER.format(u=cand))
    else:  # nowallet/dup/limit/lowbal/error — решает владелец
        rec["state"] = "owner"
        await notify(f"✋ Заказ от {rec['buyer']} ждёт вас: {text}\nПокупателю ничего не писал.")
