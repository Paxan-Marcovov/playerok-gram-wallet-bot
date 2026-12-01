"""GRAM-бот: Telegram-аккаунт с кошельком отправляет 0,10 GRAM на кошелёк Telegram покупателя.
Два режима работы одновременно:
  1) автомат Playerok (playerok_auto.py) — заказ → юзернейм из чата → перевод → «подтвердите заказ»;
  2) ручной — владелец пишет боту в ЛС @username → бот переводит и отвечает.
Защита: команды только от владельца (OWNER_USERNAME), один юзернейм = одна отправка (повтор: «@user повтор»),
лимит отправок в сутки (DAILY), проверка баланса перед переводом."""
import asyncio, json, re, time
from datetime import datetime
from pathlib import Path
from telethon import TelegramClient, events, functions
import tonutils.contracts as C
from tonutils.clients import ToncenterClient
from ton_core import NetworkGlobalID, Address

H = Path(__file__).parent
K = dict(l.strip().split("=", 1) for l in (H / "keys.env").read_text().splitlines() if "=" in l)
OWNER = K.get("OWNER_USERNAME", "").lower()  # юзернейм владельца без @ (в keys.env)
AMOUNT = 100_000_000          # 0,10 GRAM (9 знаков)
DAILY = int(K.get("DAILY_LIMIT", 20))   # не больше N отправок в сутки
MEMO = K.get("MEMO", "Wallet activation")  # комментарий к переводу
SENT = H / "sent.json"         # {username: {"t":..., "addr":...}}
LOG = H / "journal.txt"
PHRASE = (H / "phrase.txt").read_text().split()


def log(s):
    line = f"{datetime.now():%d.%m.%Y %H:%M:%S} [gram] {s}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def sent_db():
    return json.loads(SENT.read_text(encoding="utf-8")) if SENT.exists() else {}


def today_count(db):
    d = datetime.now().strftime("%Y-%m-%d")
    return sum(1 for v in db.values() if v.get("day") == d)


async def balance(addr):
    import urllib.request
    def get():
        for i in range(4):
            try:
                rq = urllib.request.Request(f"https://toncenter.com/api/v3/wallet?address={addr}",
                                            headers={"User-Agent": "Mozilla/5.0 gram-bot"})
                return urllib.request.urlopen(rq, timeout=15).read()
            except Exception:
                if i == 3:
                    raise
                time.sleep(2)
    return int(json.loads(await asyncio.to_thread(get))["balance"])


async def send_gram(tg, username, force=False):
    """Возвращает текст ответа владельцу."""
    u = username.lstrip("@").lower()
    db = sent_db()
    if u in db and not force:
        return "dup", f"⚠️ @{u} уже получал {db[u]['t']}. Повторно: «@{u} повтор»"
    if today_count(db) >= DAILY:
        return "limit", f"⛔ Дневной лимит {DAILY} отправок исчерпан"
    try:
        ent = await tg.get_input_entity(u)
    except Exception as e:
        log(f"❌ @{u}: юзернейм не найден ({type(e).__name__})")
        return "nouser", f"❌ @{u}: такого юзернейма нет в Telegram"
    try:
        r = await tg(functions.wallet.GetUserAddressesRequest(id=[ent], addresses=[]))
        addr = r.addresses[0].address if r.addresses else None
        if not addr:  # кошелька нет — Telegram создаёт его получателю (как кнопка «Отправить деньги» в приложении)
            r = await tg(functions.wallet.GetUserAddressesRequest(id=[ent], addresses=[], force=True))
            addr = r.addresses[0].address if r.addresses else None
            if addr:
                log(f"🆕 @{u}: кошелька не было — Telegram создал {addr}")
    except Exception as e:
        addr = None; log(f"⚠️ @{u}: ошибка поиска кошелька {type(e).__name__}: {e}")
    if not addr:
        log(f"❌ @{u}: у пользователя нет кошелька Telegram")
        return "nowallet", f"❌ @{u}: Telegram не дал адрес кошелька даже с созданием — нужно разбираться"
    log(f"🔎 @{u}: кошелёк {addr}")
    w, *_ = C.WalletTg.from_mnemonic(cl, PHRASE)
    my = w.address.to_str(is_user_friendly=True, is_bounceable=False)
    bal = await balance(my)
    if bal < AMOUNT + 5_000_000:
        log(f"⛔ мало GRAM: {bal/1e9:.4f}")
        return "lowbal", f"⛔ На кошельке бота {bal/1e9:.4f} GRAM — пополните кошелёк бота"
    for i in range(6):  # toncenter без ключа: 1 запрос/с, на 429 ждём и повторяем (перевод при этом не уходил)
        try:
            await asyncio.sleep(1.5)
            await w.transfer(destination=Address(addr), amount=AMOUNT, body=MEMO, bounce=False)
            break
        except Exception as e:
            if "429" not in str(e) or i == 5:
                raise
            log(f"⏳ @{u}: сеть просит подождать (429), попытка {i + 2}")
            await asyncio.sleep(3 + i * 2)
    log(f"📤 @{u}: отправка 0,10 GRAM, ждём подтверждения сети")
    for _ in range(12):
        await asyncio.sleep(5)
        nb = await balance(my)
        if nb < bal:
            db[u] = {"t": datetime.now().strftime("%d.%m %H:%M"), "day": datetime.now().strftime("%Y-%m-%d"), "addr": addr}
            SENT.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
            log(f"✅ @{u}: 0,10 GRAM доставлено, баланс бота {nb/1e9:.4f}")
            return "ok", f"✅ @{u} — отправлено 0,10 GRAM\nОстаток: {nb/1e9:.4f} GRAM"
    log(f"⚠️ @{u}: сеть не подтвердила за минуту — проверьте вручную")
    return "error", f"⚠️ @{u}: перевод ушёл, но подтверждения за минуту нет — проверю/проверьте вручную"


cl = None


async def main():
    global cl
    cl = ToncenterClient(NetworkGlobalID.MAINNET, rps_limit=1, rps_period=1.5)
    if hasattr(cl, "connect"):
        await cl.connect()
    tg = TelegramClient(str(H / "wallet"), int(K["TELEGRAM_API_ID"]), K["TELEGRAM_API_HASH"],
                        device_model="PC helper", system_version="Windows")
    await tg.start()
    busy = asyncio.Lock()

    @tg.on(events.NewMessage(incoming=True))
    async def on_msg(ev):
        s = await ev.get_sender()
        un = (getattr(s, "username", "") or "").lower()
        txt = ev.raw_text or ""
        if un == "playerok_bot":
            log("🛒 Playerok: " + txt.replace("\n", " | ")[:500])
            return
        if not ev.is_private or un != OWNER:
            return
        m = re.match(r"^\s*@?([A-Za-z][A-Za-z0-9_]{3,31})\s*(повтор)?\s*$", txt)
        if not m:
            await ev.reply("Пришлите юзернейм покупателя, например @username")
            return
        log(f"📩 команда от владельца: {txt.strip()}")
        async with busy:
            try:
                ans = (await send_gram(tg, m.group(1), force=bool(m.group(2))))[1]
            except Exception as e:
                log(f"💥 @{m.group(1)}: {type(e).__name__}: {e}")
                ans = f"💥 Ошибка: {type(e).__name__}. Перевод мог не уйти — посмотрю журнал"
        await ev.reply(ans)

    async def gram_for_order(u):
        async with busy:
            try:
                return await send_gram(tg, u)
            except Exception as e:
                log(f"💥 @{u}: {type(e).__name__}: {e}")
                return "error", f"💥 Ошибка перевода: {type(e).__name__}"

    async def notify(text):
        try:
            await tg.send_message(OWNER, text)
        except Exception as e:
            log(f"⚠️ не смог написать владельцу: {e}")

    import playerok_auto
    async def pk_loop():
        while True:
            try:
                await playerok_auto.run(gram_for_order, notify, log)
            except Exception as e:
                log(f"💥 Playerok-автомат упал: {type(e).__name__}: {e} — перезапуск через 60 с")
            await asyncio.sleep(60)
    asyncio.create_task(pk_loop())

    log("▶ бот запущен")
    await tg.run_until_disconnected()


asyncio.run(main())
