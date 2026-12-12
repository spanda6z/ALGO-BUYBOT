#!/usr/bin/env python3
"""
Algorand Community Bot  =  BUY ALERTS  +  GROUP MODERATION
One bot, any Algorand project, any number of Telegram groups.  Stdlib only.

SETUP
  1. @BotFather -> /newbot -> copy token.   (also /setprivacy -> Disable)
  2. Add the bot to your group and make it ADMIN (delete messages, ban/restrict users).
  3. export TELEGRAM_BOT_TOKEN="..."  &&  python3 algo_modbot.py
     (keep it running 24/7: VPS, Railway, Fly, Pi...)

MODERATION (all on by default except antiforward)
  - Captcha: new members are muted until they press a button (kicked after 120s)
  - Anti-scam: seed-phrase requests, "DM me / connect wallet / airdrop" patterns,
    and anyone posting a 25-word Algorand recovery phrase (deleted instantly)
  - Anti-link: deletes links from non-admins (allow-list per group)
  - Anti-flood, bad words, anti-forward, join/leave message clean-up
  - Warn system: 3 warnings -> mute 24h (or ban)

ADMIN COMMANDS (reply to a user, or give a user id)
  /warn [reason]   /unwarn   /warns   /mute [minutes]   /unmute
  /ban   /unban   /kick   /del (reply to a message)
  /settings   /toggle <captcha|antilink|antiscam|antiflood|antiforward|delete_service>
  /warnlimit <n>   /warnaction <mute|ban>   /allow <domain>   /unallow <domain>
  /badword <word>   /unbadword <word>   /setwelcome <text>   /setrules <text>
  Welcome text placeholders: {name} {chat}
ANYONE:  /rules  /help

BUY ALERTS (any Algorand ASA, pools auto-detected)
  /add <asset_id>   /remove <asset_id>   /list
  /setchart <url>   /setwebsite <url>   /setmin <usd>   /setemoji <emoji>

  python3 algo_modbot.py --selftest      offline logic test
Alerts/moderation only; the bot never trades.  ALGO pairs only for buy alerts.
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

IDX = os.getenv("INDEXER_URL", "https://mainnet-idx.4160.nodely.dev")
STATE_FILE = os.getenv("STATE_FILE", "modbot_state.json")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

# ====================================================================== plumbing
def now():
    return time.time()


def _http(method, **params):
    data = {}
    for k, v in params.items():
        data[k] = json.dumps(v) if isinstance(v, (dict, list, bool)) else v
    body = urllib.parse.urlencode(data).encode()
    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{TOKEN}/{method}", data=body, timeout=35
    ) as r:
        return json.load(r).get("result")


_API = _http


def tg(method, **params):
    return _API(method, **params)


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "algo-modbot/3.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def say(chat_id, text, **kw):
    try:
        return tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True, **kw)
    except Exception as e:
        print(f"[send {chat_id}] {e}", file=sys.stderr)


def mention(u):
    return f'<a href="tg://user?id={u["id"]}">{html.escape(u.get("first_name") or "user")}</a>'


# ====================================================================== state
DEFAULT_MOD = {
    "captcha": True, "antilink": True, "antiscam": True, "antiflood": True,
    "antiforward": False, "delete_service": True,
    "warn_limit": 3, "warn_action": "mute", "mute_hours": 24,
    "flood_msgs": 6, "flood_secs": 10, "captcha_secs": 120,
    "allow": [], "badwords": [],
    "welcome": "👋 Welcome {name} to {chat}! Please read /rules.", "rules": "",
}
TOGGLES = ["captcha", "antilink", "antiscam", "antiflood", "antiforward", "delete_service"]


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"offset": 0, "chats": {}, "assets": {}}


def save(s):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)


def get_chat(state, cid):
    c = state["chats"].setdefault(str(cid), {})
    c.setdefault("assets", {})
    c.setdefault("mod", {})
    c.setdefault("warns", {})
    c.setdefault("pending", {})
    return c


def cfg_of(chat):
    return {**DEFAULT_MOD, **chat["mod"]}


# ====================================================================== permissions
PERMS_ALL = {k: True for k in (
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews", "can_invite_users")}
PERMS_NONE = {k: False for k in PERMS_ALL}

_admin_cache = {}


def is_admin(chat_id, user_id):
    k = (chat_id, user_id)
    v = _admin_cache.get(k)
    if v and now() - v[0] < 60:
        return v[1]
    try:
        m = tg("getChatMember", chat_id=chat_id, user_id=user_id)
        r = m["status"] in ("creator", "administrator")
    except Exception:
        r = False
    _admin_cache[k] = (now(), r)
    return r


def sender_is_admin(msg):
    if msg.get("sender_chat", {}).get("id") == msg["chat"]["id"]:  # anonymous admin
        return True
    return is_admin(msg["chat"]["id"], msg["from"]["id"])


def mute(chat_id, uid, seconds=None):
    p = dict(chat_id=chat_id, user_id=uid, permissions=PERMS_NONE)
    if seconds:
        p["until_date"] = int(now() + seconds)
    tg("restrictChatMember", **p)


def unmute(chat_id, uid):
    tg("restrictChatMember", chat_id=chat_id, user_id=uid, permissions=PERMS_ALL)


# ====================================================================== detection helpers
TLDS = set("""com io net org xyz app me gg co ly link site online top fun club info finance cc to vip
live click tk ml ga cf gq biz us uk ru cn dev page store shop pro life world one cloud network
crypto exchange money cash claims support help""".split())


def hosts_in(text):
    out = set()
    for m in re.finditer(r"(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?::\d+)?(?:[/?#]\S*)?",
                         text or "", re.I):
        h = m.group(1).lower()
        if h.startswith("www."):
            h = h[4:]
        if m.group(0).lower().startswith("http") or h.rsplit(".", 1)[1] in TLDS:
            out.add(h)
    return out


def msg_hosts(msg):
    text = msg.get("text") or msg.get("caption") or ""
    hosts = hosts_in(text)
    for e in (msg.get("entities") or []) + (msg.get("caption_entities") or []):
        if e.get("type") == "text_link":
            hosts |= hosts_in(e.get("url", ""))
    return hosts


def host_allowed(h, allow):
    return any(h == a or h.endswith("." + a) for a in allow)


SCAM_PATTERNS = [
    (r"seed phrase|recovery phrase|secret phrase|private key|mnemonic|25[- ]word", 3),
    (r"connect (your )?wallet|validate (your )?wallet|wallet (sync|validation|issue|error)", 3),
    (r"(double|10x|100x) your|guaranteed (profit|return)s?", 3),
    (r"\b(dm|pm|message|text|contact)\s+(me|admin|support|mod)", 2),
    (r"\bi am (an? )?(admin|moderator|support|dev)", 2),
    (r"@\w*(support|admin|helpdesk)\w*", 2),
    (r"airdrop|giveaway|claim (your|now)", 1),
    (r"t\.me/\+|joinchat", 1),
]


def scam_score(text):
    t = (text or "").lower()
    return sum(w for p, w in SCAM_PATTERNS if re.search(p, t))


def is_mnemonic(text):
    """Algorand recovery phrase = 25 lowercase words (also catches 24)."""
    return bool(re.fullmatch(r"(?:[a-z]{3,8}\s+){23,24}[a-z]{3,8}", (text or "").strip().lower()))


_flood = {}


def flooding(chat_id, uid, cfg):
    k = (chat_id, uid)
    t = now()
    q = [x for x in _flood.get(k, []) if t - x < cfg["flood_secs"]] + [t]
    _flood[k] = q
    if len(q) > cfg["flood_msgs"]:
        _flood[k] = []
        return True
    return False


# ====================================================================== punishments
def punish(chat_id, chat, cfg, u, reason):
    w, k = chat["warns"], str(u["id"])
    w[k] = w.get(k, 0) + 1
    if w[k] >= cfg["warn_limit"]:
        w[k] = 0
        if cfg["warn_action"] == "ban":
            tg("banChatMember", chat_id=chat_id, user_id=u["id"])
            act = "banned"
        else:
            mute(chat_id, u["id"], cfg["mute_hours"] * 3600)
            act = f"muted for {cfg['mute_hours']}h"
        say(chat_id, f"🚫 {mention(u)} {act} after {cfg['warn_limit']} warnings. Last: {html.escape(reason)}")
    else:
        say(chat_id, f"⚠️ {mention(u)} warned ({w[k]}/{cfg['warn_limit']}): {html.escape(reason)}")


def moderate(msg, chat, cfg):
    cid, u = msg["chat"]["id"], msg["from"]
    text = msg.get("text") or msg.get("caption") or ""

    def kill(reason=None):
        try:
            tg("deleteMessage", chat_id=cid, message_id=msg["message_id"])
        except Exception:
            pass
        if reason:
            punish(cid, chat, cfg, u, reason)

    if cfg["antiscam"]:
        if is_mnemonic(text):
            kill()
            say(cid, f"🔐 {mention(u)} posted what looks like a wallet recovery phrase and it was "
                     "deleted. <b>Never share your 25 words with anyone</b> — if it's real, move your funds now.")
            return True
        if scam_score(text) >= 3:
            kill("scam / phishing pattern")
            return True
    if cfg["antilink"]:
        bad = [h for h in msg_hosts(msg) if not host_allowed(h, cfg["allow"])]
        if bad:
            kill("links are not allowed here")
            return True
    if cfg["antiforward"] and (msg.get("forward_origin") or msg.get("forward_date")):
        kill("forwarded messages are not allowed")
        return True
    if cfg["badwords"]:
        words = set(re.findall(r"\w+", text.lower()))
        if any(b.lower() in words for b in cfg["badwords"]):
            kill("banned word")
            return True
    if cfg["antiflood"] and flooding(cid, u["id"], cfg):
        kill("flooding")
        return True
    return False


# ====================================================================== join / captcha
def on_join(msg, chat, cfg):
    cid = msg["chat"]["id"]
    for u in msg.get("new_chat_members", []):
        if u.get("is_bot"):
            continue
        if cfg["captcha"]:
            try:
                mute(cid, u["id"])
            except Exception as e:
                print(f"[mute] {e}", file=sys.stderr)
                continue
            m = say(cid, f"👋 {mention(u)}, press the button within {cfg['captcha_secs']}s to prove "
                         "you're human and unlock the chat.",
                    reply_markup={"inline_keyboard": [[
                        {"text": "✅ I'm human", "callback_data": f"cap:{u['id']}"}]]})
            chat["pending"][str(u["id"])] = {"t": now(), "mid": (m or {}).get("message_id")}
        else:
            welcome(cid, chat, cfg, u)


def welcome(cid, chat, cfg, u):
    title = html.escape(chat.get("title") or "the group")
    say(cid, cfg["welcome"].replace("{name}", mention(u)).replace("{chat}", title))


def on_callback(state, cq):
    data = cq.get("data", "")
    if not data.startswith("cap:"):
        return
    uid = int(data[4:])
    cid = cq["message"]["chat"]["id"]
    if cq["from"]["id"] != uid:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="This button isn't for you.", show_alert=True)
        return
    chat = get_chat(state, cid)
    p = chat["pending"].pop(str(uid), None)
    unmute(cid, uid)
    tg("answerCallbackQuery", callback_query_id=cq["id"], text="Verified ✅")
    mid = (p or {}).get("mid") or cq["message"]["message_id"]
    try:
        tg("deleteMessage", chat_id=cid, message_id=mid)
    except Exception:
        pass
    welcome(cid, chat, cfg_of(chat), cq["from"])


def sweep_captcha(state):
    for cid, chat in state["chats"].items():
        cfg = cfg_of(chat)
        for uid, p in list(chat["pending"].items()):
            if now() - p["t"] > cfg["captcha_secs"]:
                chat["pending"].pop(uid)
                try:
                    tg("banChatMember", chat_id=int(cid), user_id=int(uid), until_date=int(now() + 60))
                    if p.get("mid"):
                        tg("deleteMessage", chat_id=int(cid), message_id=p["mid"])
                except Exception as e:
                    print(f"[captcha kick] {e}", file=sys.stderr)


# ====================================================================== commands
HELP = ("🤖 <b>Algorand Community Bot</b>\n"
        "<b>Mod:</b> /warn /unwarn /warns /mute /unmute /ban /unban /kick /del\n"
        "/settings /toggle /warnlimit /warnaction /allow /unallow /badword /setwelcome /setrules\n"
        "<b>Buys:</b> /add &lt;asset_id&gt; /remove /list /setchart /setwebsite /setmin /setemoji\n"
        "Anyone: /rules")
ADMIN_CMDS = {"/warn", "/unwarn", "/warns", "/mute", "/unmute", "/ban", "/unban", "/kick", "/del",
              "/settings", "/toggle", "/warnlimit", "/warnaction", "/allow", "/unallow", "/badword",
              "/unbadword", "/setwelcome", "/setrules", "/add", "/remove", "/setchart",
              "/setwebsite", "/setmin", "/setemoji"}


def target_of(msg, arg):
    r = msg.get("reply_to_message")
    if r and r.get("from"):
        return r["from"]
    if arg and arg.lstrip("-").isdigit():
        return {"id": int(arg), "first_name": arg}
    return None


def toggle_name(s):
    return s.strip().lower()


def handle_command(state, msg):
    text = (msg.get("text") or "").strip()
    parts = text.split(None, 2)
    cmd = parts[0].split("@")[0].lower()
    rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    arg = rest.split()[0] if rest else ""
    cid = msg["chat"]["id"]
    chat = get_chat(state, cid)
    chat["title"] = msg["chat"].get("title", "")
    cfg = cfg_of(chat)

    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/rules":
        return cfg["rules"] or "No rules set yet. Admins: /setrules <text>"
    if cmd == "/list":
        if not chat["assets"]:
            return "No tokens tracked. Admins: /add &lt;asset_id&gt;"
        return "\n".join(f"• {html.escape(v['name'])} (<code>{k}</code>) min ${v.get('min_usd', 0)}"
                         for k, v in chat["assets"].items())
    if cmd not in ADMIN_CMDS:
        return None
    if msg["chat"]["type"] != "private" and not sender_is_admin(msg):
        return "Only group admins can use that."
    mset = chat["mod"]

    # ---- moderation actions on a user
    if cmd in ("/warn", "/unwarn", "/warns", "/mute", "/unmute", "/ban", "/unban", "/kick"):
        u = target_of(msg, arg)
        if not u:
            return "Reply to a user's message (or give a user id)."
        if is_admin(cid, u["id"]):
            return "I can't do that to an admin."
        k = str(u["id"])
        if cmd == "/warn":
            reason = rest if (msg.get("reply_to_message") and rest) else "rule violation"
            punish(cid, chat, cfg, u, reason)
            return None
        if cmd == "/unwarn":
            chat["warns"][k] = max(0, chat["warns"].get(k, 0) - 1)
            return f"Warnings for {mention(u)}: {chat['warns'][k]}"
        if cmd == "/warns":
            return f"{mention(u)} has {chat['warns'].get(k, 0)}/{cfg['warn_limit']} warnings."
        if cmd == "/mute":
            mins = None
            for token in rest.split():
                if token.isdigit() and int(token) != u["id"]:
                    mins = int(token)
            mute(cid, u["id"], mins * 60 if mins else None)
            return f"🔇 {mention(u)} muted" + (f" for {mins} min." if mins else ".")
        if cmd == "/unmute":
            unmute(cid, u["id"])
            return f"🔊 {mention(u)} unmuted."
        if cmd == "/ban":
            tg("banChatMember", chat_id=cid, user_id=u["id"])
            return f"🔨 {mention(u)} banned."
        if cmd == "/unban":
            tg("unbanChatMember", chat_id=cid, user_id=u["id"], only_if_banned=True)
            return f"{mention(u)} unbanned."
        if cmd == "/kick":
            tg("banChatMember", chat_id=cid, user_id=u["id"], until_date=int(now() + 60))
            return f"👢 {mention(u)} kicked."
    if cmd == "/del":
        r = msg.get("reply_to_message")
        if r:
            tg("deleteMessage", chat_id=cid, message_id=r["message_id"])
            tg("deleteMessage", chat_id=cid, message_id=msg["message_id"])
        return None

    # ---- settings
    if cmd == "/settings":
        on = lambda b: "✅" if b else "❌"
        return ("⚙️ <b>Settings</b>\n" + "\n".join(f"{on(cfg[t])} {t}" for t in TOGGLES) +
                f"\nWarn limit: {cfg['warn_limit']} → {cfg['warn_action']}"
                f"\nAllowed domains: {', '.join(cfg['allow']) or 'none'}"
                f"\nBad words: {len(cfg['badwords'])}")
    if cmd == "/toggle":
        t = toggle_name(arg)
        if t not in TOGGLES:
            return "Usage: /toggle " + "|".join(TOGGLES)
        mset[t] = not cfg[t]
        return f"{t}: {'ON ✅' if mset[t] else 'OFF ❌'}"
    if cmd == "/warnlimit":
        if not arg.isdigit() or not 1 <= int(arg) <= 20:
            return "Usage: /warnlimit 3"
        mset["warn_limit"] = int(arg)
        return f"Warn limit = {arg}"
    if cmd == "/warnaction":
        if arg not in ("mute", "ban"):
            return "Usage: /warnaction mute|ban"
        mset["warn_action"] = arg
        return f"After {cfg['warn_limit']} warnings: {arg}"
    if cmd in ("/allow", "/unallow"):
        d = arg.lower().replace("https://", "").replace("http://", "").strip("/")
        if not d:
            return f"Usage: {cmd} example.com"
        lst = list(cfg["allow"])
        if cmd == "/allow" and d not in lst:
            lst.append(d)
        if cmd == "/unallow" and d in lst:
            lst.remove(d)
        mset["allow"] = lst
        return "Allowed domains: " + (", ".join(lst) or "none")
    if cmd in ("/badword", "/unbadword"):
        if not arg:
            return f"Usage: {cmd} word"
        lst = list(cfg["badwords"])
        if cmd == "/badword" and arg.lower() not in lst:
            lst.append(arg.lower())
        if cmd == "/unbadword" and arg.lower() in lst:
            lst.remove(arg.lower())
        mset["badwords"] = lst
        return f"Bad words: {len(lst)}"
    if cmd == "/setwelcome":
        if not rest:
            return "Usage: /setwelcome Welcome {name} to {chat}!"
        mset["welcome"] = rest
        return "Welcome message saved ✔️"
    if cmd == "/setrules":
        if not rest:
            return "Usage: /setrules <text>"
        mset["rules"] = html.escape(rest)
        return "Rules saved ✔️"

    # ---- buy alert settings
    if cmd == "/add":
        if not arg.isdigit():
            return "Usage: /add &lt;asset_id&gt;  (e.g. /add 31566704)"
        try:
            meta = asset_meta(int(arg))
        except Exception:
            return "Couldn't find that asset on Algorand mainnet."
        chat["assets"][arg] = {"name": meta["name"], "min_usd": 0, "chart": "", "site": "", "emoji": "🟢"}
        if arg not in state["assets"]:
            state["assets"][arg] = {"round": get_json(f"{IDX}/health")["round"], "seen": []}
        return f"✅ Tracking <b>{html.escape(meta['name'])}</b> ({arg}). Buys will post here."
    if cmd == "/remove":
        chat["assets"].pop(arg, None)
        return f"Removed {html.escape(arg)}."
    if not chat["assets"]:
        return "Add a token first with /add."
    if cmd == "/setmin":
        try:
            v = float(arg)
        except ValueError:
            return "Usage: /setmin 25"
        for a in chat["assets"].values():
            a["min_usd"] = v
        return f"Minimum buy = ${v}"
    field = {"/setchart": "chart", "/setwebsite": "site", "/setemoji": "emoji"}[cmd]
    if not arg:
        return f"Usage: {cmd} <value>"
    for a in chat["assets"].values():
        a[field] = arg
    return "Saved ✔️"


# ====================================================================== update dispatch
def handle_update(state, u):
    if "callback_query" in u:
        on_callback(state, u["callback_query"])
        return
    msg = u.get("message") or u.get("edited_message")
    if not msg or "chat" not in msg:
        return
    edited = "edited_message" in u
    if msg["chat"]["type"] == "private":
        if (msg.get("text") or "").startswith("/") and not edited:
            r = handle_command(state, msg)
            if r:
                say(msg["chat"]["id"], r)
        return
    cid = msg["chat"]["id"]
    chat = get_chat(state, cid)
    chat["title"] = msg["chat"].get("title", "")
    cfg = cfg_of(chat)

    if msg.get("new_chat_members"):
        on_join(msg, chat, cfg)
    if (msg.get("new_chat_members") or msg.get("left_chat_member")) and cfg["delete_service"]:
        try:
            tg("deleteMessage", chat_id=cid, message_id=msg["message_id"])
        except Exception:
            pass
        return
    if "from" not in msg:
        return
    text = msg.get("text") or ""
    if text.startswith("/") and not edited:
        r = handle_command(state, msg)
        if r:
            say(cid, r)
        return
    if sender_is_admin(msg) or str(msg["from"]["id"]) in chat["pending"]:
        return
    moderate(msg, chat, cfg)


# ====================================================================== buy alerts
_cache = {}


def cached(key, ttl, fn):
    v = _cache.get(key)
    if v and now() - v[0] < ttl:
        return v[1]
    val = fn()
    _cache[key] = (now(), val)
    return val


def idx_all(path, key, **params):
    out, nxt = [], None
    while True:
        q = dict(params, limit=1000)
        if nxt:
            q["next"] = nxt
        d = get_json(f"{IDX}{path}?{urllib.parse.urlencode(q)}")
        out += d.get(key, [])
        nxt = d.get("next-token")
        if not nxt or not d.get(key):
            return out


def flatten(tx):
    yield tx
    for i in tx.get("inner-txns", []) or []:
        j = dict(i)
        j["_inner"] = True
        yield from flatten(j)


def from_pool(x):
    """Pools send via inner txns (Tinyman v2 / Pact) or a logic-sig (Tinyman v1);
    a wallet that is selling is neither, which stops sells looking like buys."""
    return bool(x.get("_inner") or "logicsig" in (x.get("signature") or {}))


def pool_candidates(txns, asset_id):
    c = set()
    for t in txns:
        for x in flatten(t):
            a = x.get("asset-transfer-transaction") or {}
            if (x.get("tx-type") == "axfer" and a.get("asset-id") == asset_id and from_pool(x)
                    and a.get("amount", 0) > 0 and x.get("sender") != a.get("receiver")):
                c.add((x["sender"], t.get("confirmed-round", 0)))
    return c


def find_buys(txns, asset_id, pool):
    groups = {}
    for t in txns:
        groups.setdefault(t.get("group") or t["id"], []).append(t)
    buys = []
    for members in groups.values():
        flat = [x for t in members for x in flatten(t)]
        outs = [x for x in flat if x.get("tx-type") == "axfer"
                and x["asset-transfer-transaction"].get("asset-id") == asset_id
                and x.get("sender") == pool and from_pool(x)
                and x["asset-transfer-transaction"].get("amount", 0) > 0]
        if not outs:
            continue
        buyer = outs[0]["asset-transfer-transaction"]["receiver"]
        raw = sum(x["asset-transfer-transaction"]["amount"] for x in outs
                  if x["asset-transfer-transaction"]["receiver"] == buyer)
        algo = sum(x["payment-transaction"]["amount"] for x in flat
                   if x.get("tx-type") == "pay" and x.get("sender") == buyer
                   and x["payment-transaction"].get("receiver") == pool)
        if algo > 0:
            buys.append({"txid": members[0]["id"], "buyer": buyer, "token_raw": raw,
                         "algo_micro": algo, "round": members[0].get("confirmed-round", 0)})
    return buys


def algo_usd():
    return cached("algo", 60, lambda: float(get_json(
        "https://api.coingecko.com/api/v3/simple/price?ids=algorand&vs_currencies=usd")["algorand"]["usd"]))


def asset_balance(addr, asset_id):
    try:
        a = get_json(f"{IDX}/v2/accounts/{addr}/assets?asset-id={asset_id}").get("assets") or []
        return a[0]["amount"] if a else 0
    except Exception:
        return 0


def asset_meta(asset_id):
    p = get_json(f"{IDX}/v2/assets/{asset_id}")["asset"]["params"]
    return {"name": p.get("unit-name") or p.get("name") or f"ASA{asset_id}",
            "decimals": p.get("decimals", 0), "total": p.get("total", 0), "reserve": p.get("reserve")}


def circulating(asset_id, meta):
    def f():
        res = asset_balance(meta["reserve"], asset_id) if meta.get("reserve") else 0
        return max(meta["total"] - res, 1)
    return cached(f"circ{asset_id}", 600, f)


def format_alert(b, meta, cfg, price_usd, holder_bal):
    d = 10 ** meta["decimals"]
    tokens, algo = b["token_raw"] / d, b["algo_micro"] / 1e6
    usd = algo * price_usd
    mcap = (usd / tokens if tokens else 0) * circulating(b["asset_id"], meta) / d
    existing = holder_bal > b["token_raw"] * 1.001
    n = max(1, min(12, int(usd // 25) + 1))
    e = html.escape
    lines = [(cfg.get("emoji") or "🟢") * n,
             "⬆️ Existing holder!" if existing else "🆕 New holder!",
             f'<a href="https://allo.info/account/{b["buyer"]}">Buyer</a> / '
             f'<a href="https://allo.info/tx/{b["txid"]}">Tx</a>',
             f"Amount: {tokens:,.2f} {e(meta['name'])}",
             f"💸 Value: {algo:,.2f} ALGO", f"💸 Value: ${usd:,.2f} USD",
             f"💎 Market Cap: ${mcap:,.0f}"]
    links = []
    if cfg.get("chart"):
        links.append(f'📊 <a href="{e(cfg["chart"])}">Chart</a>')
    if cfg.get("site"):
        links.append(f'💻 <a href="{e(cfg["site"])}">Website</a>')
    if links:
        lines.append("  ".join(links))
    return "\n".join(lines), usd


def scan_asset(state, aid):
    st, asset_id = state["assets"][aid], int(aid)
    txns = idx_all(f"/v2/assets/{aid}/transactions", "transactions", **{"min-round": st["round"] + 1})
    if not txns:
        return
    meta, price = asset_meta(asset_id), algo_usd()
    pool_txns, new = {}, []
    for pool, rnd in pool_candidates(txns, asset_id):
        if (pool, rnd) not in pool_txns:
            pool_txns[(pool, rnd)] = idx_all(f"/v2/accounts/{pool}/transactions", "transactions",
                                             **{"min-round": rnd, "max-round": rnd})
        for b in find_buys(pool_txns[(pool, rnd)], asset_id, pool):
            if b["txid"] not in st["seen"] and all(b["txid"] != n["txid"] for n in new):
                b["asset_id"] = asset_id
                new.append(b)
    for b in sorted(new, key=lambda x: x["round"]):
        st["seen"] = (st["seen"] + [b["txid"]])[-300:]
        bal = asset_balance(b["buyer"], asset_id)
        for cid, chat in state["chats"].items():
            c = chat["assets"].get(aid)
            if not c:
                continue
            text, usd = format_alert(b, meta, c, price, bal)
            if usd >= float(c.get("min_usd", 0)):
                say(cid, text)
    st["round"] = max(t.get("confirmed-round", 0) for t in txns)


# ====================================================================== main loop
def run():
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN")
    state = load()
    me = tg("getMe")
    print(f"@{me['username']} running | {len(state['chats'])} chats | {len(state['assets'])} tokens")
    while True:
        try:
            ups = tg("getUpdates", offset=state["offset"], timeout=3,
                     allowed_updates=["message", "edited_message", "callback_query"]) or []
            for u in ups:
                state["offset"] = u["update_id"] + 1
                try:
                    handle_update(state, u)
                except Exception as e:
                    print(f"[update error] {e}", file=sys.stderr)
        except Exception as e:
            print(f"[poll error] {e}", file=sys.stderr)
            time.sleep(3)
        sweep_captcha(state)
        live = {a for c in state["chats"].values() for a in c["assets"]}
        for aid in [a for a in state["assets"] if a not in live]:
            del state["assets"][aid]
        for aid in list(state["assets"]):
            try:
                scan_asset(state, aid)
            except Exception as e:
                print(f"[scan {aid}] {e}", file=sys.stderr)
        save(state)


# ====================================================================== selftest
def selftest():
    global _API, now
    clock = [1000.0]
    now = lambda: clock[0]
    calls, ADMINS, msg_id = [], {99}, [100]

    def fake(method, **p):
        calls.append((method, p))
        if method == "getChatMember":
            return {"status": "administrator" if p["user_id"] in ADMINS else "member"}
        if method == "sendMessage":
            msg_id[0] += 1
            return {"message_id": msg_id[0]}
        return True
    _API = fake

    def names():
        return [c[0] for c in calls]

    def reset():
        calls.clear()

    state = {"offset": 0, "chats": {}, "assets": {}}
    G = {"id": -1, "type": "supergroup", "title": "Monko"}
    n = [0]

    def M(uid, text, **kw):
        n[0] += 1
        d = {"message_id": n[0], "chat": G, "from": {"id": uid, "first_name": f"u{uid}"}, "text": text}
        d.update(kw)
        return {"update_id": n[0], "message": d}

    # 1. captcha: join -> muted + button
    handle_update(state, {"update_id": 1, "message": {
        "message_id": 1, "chat": G, "new_chat_members": [{"id": 5, "first_name": "Eve"}]}})
    assert "restrictChatMember" in names() and "sendMessage" in names()
    assert next(p for m, p in calls if m == "restrictChatMember")["permissions"]["can_send_messages"] is False
    assert "5" in state["chats"]["-1"]["pending"]
    # 2. wrong user presses -> rejected; right user -> unmuted
    reset()
    handle_update(state, {"callback_query": {"id": "c", "data": "cap:5", "from": {"id": 6, "first_name": "x"},
                                             "message": {"chat": G, "message_id": 2}}})
    assert calls[0][0] == "answerCallbackQuery" and "5" in state["chats"]["-1"]["pending"]
    reset()
    handle_update(state, {"callback_query": {"id": "c", "data": "cap:5", "from": {"id": 5, "first_name": "Eve"},
                                             "message": {"chat": G, "message_id": 2}}})
    assert next(p for m, p in calls if m == "restrictChatMember")["permissions"]["can_send_messages"] is True
    assert not state["chats"]["-1"]["pending"]
    # 3. link from member deleted + warned; admin link not deleted
    reset(); handle_update(state, M(5, "buy now https://scam.xyz/win"))
    assert "deleteMessage" in names() and state["chats"]["-1"]["warns"]["5"] == 1
    reset(); handle_update(state, M(99, "check https://scam.xyz"))
    assert "deleteMessage" not in names()
    # 4. allow-list works
    handle_update(state, M(99, "/allow tinyman.org"))
    reset(); handle_update(state, M(5, "swap at app.tinyman.org/swap"))
    assert "deleteMessage" not in names()
    # 5. scam text + seed phrase
    reset(); handle_update(state, M(7, "I am admin, DM me for support to connect wallet"))
    assert "deleteMessage" in names()
    reset(); handle_update(state, M(7, " ".join(["abandon"] * 24 + ["about"])))
    assert "deleteMessage" in names() and "warns" in state["chats"]["-1"]
    # 6. warn limit -> mute
    state["chats"]["-1"]["warns"]["5"] = 2
    reset(); handle_update(state, M(5, "go https://spam.top"))
    mutes = [p for m, p in calls if m == "restrictChatMember"]
    assert mutes and mutes[0]["permissions"]["can_send_messages"] is False and mutes[0].get("until_date")
    assert state["chats"]["-1"]["warns"]["5"] == 0
    # 7. flood
    reset()
    for _ in range(8):
        handle_update(state, M(8, "hi"))
    assert "deleteMessage" in names()
    # 8. admin commands: non-admin refused, admin ban by reply, can't ban admin
    reset(); handle_update(state, M(5, "/ban", reply_to_message={"from": {"id": 8, "first_name": "x"}, "message_id": 1}))
    assert "banChatMember" not in names()
    reset(); handle_update(state, M(99, "/ban", reply_to_message={"from": {"id": 8, "first_name": "x"}, "message_id": 1}))
    assert "banChatMember" in names()
    reset(); handle_update(state, M(99, "/ban", reply_to_message={"from": {"id": 99, "first_name": "a"}, "message_id": 1}))
    assert "banChatMember" not in names()
    # 9. toggles + settings
    handle_update(state, M(99, "/toggle antilink"))
    assert state["chats"]["-1"]["mod"]["antilink"] is False
    reset(); handle_update(state, M(5, "https://scam.xyz"))
    assert "deleteMessage" not in names()
    # 10. captcha timeout kicks
    handle_update(state, {"update_id": 2, "message": {
        "message_id": 3, "chat": G, "new_chat_members": [{"id": 11, "first_name": "Bot?"}]}})
    reset(); clock[0] += 500; sweep_captcha(state)
    assert "banChatMember" in names() and not state["chats"]["-1"]["pending"]
    # 11. buy detection still works; sells rejected
    pool, buyer, aid = "POOL", "BUYER", 42
    buy = [{"id": "T1", "group": "G", "confirmed-round": 1, "tx-type": "pay", "sender": buyer,
            "payment-transaction": {"amount": 69_000_000, "receiver": pool}},
           {"id": "T2", "group": "G", "confirmed-round": 1, "tx-type": "appl", "sender": buyer,
            "inner-txns": [{"id": "i", "tx-type": "axfer", "sender": pool,
                            "asset-transfer-transaction": {"asset-id": aid, "amount": 5000, "receiver": buyer}}]}]
    sell = [{"id": "S1", "group": "H", "confirmed-round": 2, "tx-type": "axfer", "sender": buyer,
             "asset-transfer-transaction": {"asset-id": aid, "amount": 5, "receiver": pool}},
            {"id": "S2", "group": "H", "confirmed-round": 2, "tx-type": "pay", "sender": pool,
             "payment-transaction": {"amount": 10, "receiver": buyer}}]
    assert len(find_buys(buy, aid, pool)) == 1 and pool_candidates(sell, aid) == set()
    assert hosts_in("see e.g. this, and hello.zzzz") == set()
    print("selftest OK")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else run()
