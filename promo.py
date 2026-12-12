#!/usr/bin/env python3
"""
Paid token promotion for Algo Scope. Run this INSTEAD of algo_modbot.py:
    python3 promo.py

ENV
  PROMO_WALLET   Algorand address that receives payments (required to sell promos)
  PROMO_PRICES   hours:ALGO pairs, default "24:500,72:1200,168:2400"
  PROMO_SLOTS    max live promotions, default 3
  OWNER_ID       your Telegram user id, enables /unpromote <asset_id> in DM

The bot only reads the chain to confirm payments. It never holds keys.
"""
import base64
import html
import os
import secrets
import sys
import threading
import time
import urllib.parse

import algo_modbot as bot

WALLET = os.getenv("PROMO_WALLET", "").strip()
PRICES = {int(h): float(a) for h, a in
          (p.split(":") for p in os.getenv("PROMO_PRICES", "24:500,72:1200,168:2400").split(","))}
SLOTS = int(os.getenv("PROMO_SLOTS", "3"))
OWNER = os.getenv("OWNER_ID", "")
ORDER_TTL = 24 * 3600

STATE = {}  # the bot's live state dict, captured when it loads

_load = bot.load
_alert_kb = bot.alert_kb
_group_buttons = bot.group_buttons
_on_member = bot.on_my_chat_member
_handle_dm = bot.handle_dm
_on_callback = bot.on_callback


def data():
    p = STATE.setdefault("promo", {})
    p.setdefault("orders", {})
    p.setdefault("active", {})
    return p


def live():
    return {a: v for a, v in list(data()["active"].items()) if v["until"] > bot.now()}


def promote_button():
    return {"text": "📣 Promote token", "url": f"https://t.me/{bot.BOT_USERNAME[0]}?start=promote"}


# ---------------------------------------------------------------- buttons
def alert_kb(c, aid, txid=None):
    kbd = _alert_kb(c, aid, txid)
    for pid, v in live().items():
        kbd["inline_keyboard"].append([{
            "text": f"⭐ Promoted: {v['name']}",
            "url": f"https://app.tinyman.org/swap?asset_in=0&asset_out={pid}"}])
    kbd["inline_keyboard"].append([promote_button()])
    return kbd


def group_buttons(cid):
    kbd = _group_buttons(cid)
    kbd["inline_keyboard"].append([promote_button()])
    return kbd


def on_my_chat_member(state, m):
    chat = m["chat"]
    if chat["type"] == "private" or m["new_chat_member"]["status"] != "member":
        _on_member(state, m)
        return
    bot.get_chat(state, chat["id"])["title"] = chat.get("title", "")
    bot.say(chat["id"], f"🔭 <b>{html.escape(bot.BRAND)}</b> has been added.\n\n"
                        "To activate it, promote the bot to <b>admin</b> with permission to delete messages "
                        "and restrict users.",
            reply_markup={"inline_keyboard": [[promote_button()]]})


# ---------------------------------------------------------------- order flow
def start_promo(state, uid):
    if not WALLET:
        bot.say(uid, "📣 Token promotion isn't open yet.")
        return
    if len(live()) >= SLOTS:
        bot.say(uid, "📣 All promotion slots are taken. Please try again later.")
        return
    state.setdefault("inputs", {})[str(uid)] = {"a": "promo", "cid": 0}
    bot.say(uid, "📣 <b>Promote your token</b>\n\nYour token gets a button under every buy alert "
                 "in every group using this bot.\n\nSend the token's <b>Asset ID</b>.")


def offer_prices(uid, text):
    try:
        if not text.isdigit():
            raise ValueError
        name = bot.asset_meta(int(text))["name"]
    except Exception:
        bot.say(uid, "⚠️ Couldn't find that asset. Tap a Promote button to try again.")
        return
    rows = [[{"text": f"{h}h · {a:g} ALGO", "callback_data": f"pr|{text}|{h}"}]
            for h, a in sorted(PRICES.items())]
    bot.say(uid, f"Promote <b>{html.escape(name)}</b> for how long?",
            reply_markup={"inline_keyboard": rows})


def create_order(cq):
    uid = cq["from"]["id"]
    _, aid, hours = cq["data"].split("|")
    hours = int(hours)
    bot.tg("answerCallbackQuery", callback_query_id=cq["id"])
    if not WALLET or hours not in PRICES:
        return
    if len(live()) >= SLOTS:
        bot.say(uid, "All promotion slots are taken. Please don't send payment.")
        return
    orders = data()["orders"]
    if sum(o["uid"] == uid for o in orders.values()) >= 5:
        bot.say(uid, "You already have 5 unpaid orders. Use one of those.")
        return
    note = "AS-" + secrets.token_hex(4)
    micro = int(round(PRICES[hours] * 1_000_000))
    orders[note] = {"uid": uid, "aid": aid, "name": bot.asset_meta(int(aid))["name"],
                    "hours": hours, "micro": micro, "created": bot.now(),
                    "round": bot.get_json(f"{bot.IDX}/health")["round"]}
    bot.say(uid, f"Send exactly <b>{PRICES[hours]:g} ALGO</b> to:\n<code>{html.escape(WALLET)}</code>\n\n"
                 f"With this note:\n<code>{note}</code>\n\n"
                 "⚠️ The note is required. Your promotion starts automatically once the payment "
                 "confirms. This order expires in 24 hours.")


def send_trending(uid, state):
    promoted = live()
    volume = state.get("buy_volume_24h", {})
    rows = []
    lines = ["🔥 <b>Algo Scope Trending</b>", "", "<b>⭐ Promoted tokens</b>"]
    for aid, item in sorted(promoted.items(), key=lambda pair: pair[1]["until"], reverse=True):
        name = html.escape(item.get("name") or f"ASA {aid}")
        lines.append(f"⭐ <b>{name}</b> · <a href=\"https://app.tinyman.org/swap?asset_in=0&amp;asset_out={aid}\">Buy</a>")
    if not promoted:
        lines.append("No active promotions right now.")
    ranked = []
    cutoff = bot.now() - 86400
    for aid, entries in volume.items():
        total = sum(float(item[1]) for item in entries if item[0] >= cutoff)
        if total > 0 and aid not in promoted:
            ranked.append((total, aid))
    ranked.sort(reverse=True)
    lines.extend(["", "<b>📈 Top buys · last 24h</b>"])
    for total, aid in ranked[:10]:
        try:
            name = html.escape(bot.asset_meta(int(aid))["name"])
        except Exception:
            name = f"ASA {html.escape(str(aid))}"
        lines.append(f"• <b>{name}</b> · ${total:,.2f} · "
                     f"<a href=\"https://app.tinyman.org/swap?asset_in=0&amp;asset_out={aid}\">Buy</a>")
    if not ranked:
        lines.append("No tracked-token buys recorded in the last 24 hours yet.")
    bot.say(uid, "\n".join(lines))

 
def handle_dm(state, msg):
    uid = msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    parts = text.split()
    cmd = parts[0].split("@")[0].lower() if parts else ""
    inputs = state.setdefault("inputs", {})
    if cmd == "/start" and parts[1:] == ["trending"]:
        send_trending(uid, state)
    elif cmd == "/promote" or (cmd == "/start" and parts[1:] == ["promote"]):
        start_promo(state, uid)
    elif cmd == "/unpromote" and OWNER and str(uid) == OWNER and len(parts) == 2:
        removed = data()["active"].pop(parts[1], None)
        bot.say(uid, "Removed." if removed else "That token isn't promoted.")
    elif not text.startswith("/") and inputs.get(str(uid), {}).get("a") == "promo":
        inputs.pop(str(uid))
        offer_prices(uid, text)
    else:
        _handle_dm(state, msg)


def on_callback(state, cq):
    if not cq.get("data", "").startswith("pr|"):
        _on_callback(state, cq)
    elif cq["message"]["chat"]["type"] == "private":
        create_order(cq)


# ---------------------------------------------------------------- payment check
def find_payment(note, order):
    q = urllib.parse.urlencode({"note-prefix": base64.b64encode(note.encode()).decode(),
                                "tx-type": "pay", "min-round": order["round"]})
    res = bot.get_json(f"{bot.IDX}/v2/accounts/{WALLET}/transactions?{q}")
    for t in res.get("transactions", []):
        pay = t.get("payment-transaction") or {}
        if (pay.get("receiver") == WALLET and pay.get("amount", 0) >= order["micro"]
                and base64.b64decode(t.get("note", "")) == note.encode()):
            return t
    return None


def activate(note):
    with bot.LOCK:
        o = data()["orders"].pop(note, None)
        if not o:
            return
        active = data()["active"]
        base = max(bot.now(), active.get(o["aid"], {}).get("until", 0))
        active[o["aid"]] = {"name": o["name"], "until": base + o["hours"] * 3600}
    bot.say(o["uid"], f"✅ Payment received. <b>{html.escape(o['name'])}</b> is now promoted "
                      f"for {o['hours']} hours.")


def check_loop():
    while True:
        with bot.LOCK:
            pending = list(data()["orders"].items())
            active = data()["active"]
            for aid in [a for a, v in active.items() if v["until"] <= bot.now()]:
                del active[aid]
        for note, o in pending:
            try:
                if find_payment(note, o):
                    activate(note)
                elif bot.now() - o["created"] > ORDER_TTL:
                    with bot.LOCK:
                        data()["orders"].pop(note, None)
            except Exception as e:
                print(f"[promo {note}] {e}", file=sys.stderr)
        time.sleep(15)


def load():
    global STATE
    STATE = _load()
    data()
    threading.Thread(target=check_loop, daemon=True).start()
    return STATE


bot.load = load
bot.alert_kb = alert_kb
bot.group_buttons = group_buttons
bot.on_my_chat_member = on_my_chat_member
bot.handle_dm = handle_dm
bot.on_callback = on_callback

if __name__ == "__main__":
    bot.run()
