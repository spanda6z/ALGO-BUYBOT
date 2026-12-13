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
import threading
import urllib.error
import urllib.parse
import urllib.request

IDX = os.getenv("INDEXER_URL", "https://mainnet-idx.4160.nodely.dev")
STATE_FILE = os.getenv("STATE_FILE", "modbot_state.json")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
BUY_CHANNEL = os.getenv("BUY_CHANNEL", "@AlgoScopeAlerts").strip()
CHANNEL_MIN_USD = float(os.getenv("CHANNEL_MIN_USD", "50"))
LOCK = threading.RLock()
BRAND = os.getenv("BRAND_NAME", "Algo Scope")
BRAND_IMAGE = os.getenv("BRAND_IMAGE", "")  # optional logo for the intro: image URL or Telegram file_id
BOT_USERNAME = ["bot"]  # filled in at startup from getMe

# ====================================================================== plumbing
def now():
    return time.time()


def _http(method, **params):
    data = {}
    for k, v in params.items():
        data[k] = json.dumps(v) if isinstance(v, (dict, list, bool)) else v
    body = urllib.parse.urlencode(data).encode()
    try:
        with urllib.request.urlopen(
            f"https://api.telegram.org/bot{TOKEN}/{method}", data=body, timeout=35
        ) as r:
            return json.load(r).get("result")
    except urllib.error.HTTPError as e:
        try:
            desc = json.load(e).get("description", "")
        except Exception:
            desc = ""
        raise RuntimeError(f"{e.code} {desc}") from None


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


_save_warned = [False]


def save(s):
    """Never crash the bot if storage is missing/read-only; just warn once."""
    try:
        d = os.path.dirname(STATE_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        if not _save_warned[0]:
            _save_warned[0] = True
            print(f"[WARNING] can't save to {STATE_FILE}: {e}. Settings will be lost on restart. "
                  "Add a persistent volume or unset STATE_FILE.", file=sys.stderr)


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
    p = chat["pending"].get(str(uid))
    if not p or now() - p.get("t", 0) > cfg_of(chat)["captcha_secs"]:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="This verification has expired. Please rejoin and try again.", show_alert=True)
        return
    chat["pending"].pop(str(uid), None)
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
HELP = (f"<b>{BRAND}</b>\nBuy alerts and community protection for Algorand projects.\n\n"
        "Admins manage everything from the settings panel. Members: /rules shows the group rules.")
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


# ====================================================================== button UI (dashboard)
LABELS = {"captcha": "Captcha for new members", "antilink": "Block links", "antiscam": "Anti-scam",
          "antiflood": "Anti-flood", "antiforward": "Block forwards", "delete_service": "Clean join/leave msgs"}
PRESET_MIN = [0, 10, 50, 100, 250, 500]
PROMPTS = {
    "dom_add": "Send the domain to allow, e.g. <code>tinyman.org</code>",
    "bw_add": "Send the word you want blocked.",
    "welcome": "Send the new welcome message. Use <code>{name}</code> for the member and "
               "<code>{chat}</code> for the group name.",
    "rules": "Send the group rules text.",
    "addtoken": "Send the token's <b>Asset ID</b> (a number, e.g. <code>31566704</code>).",
    "chart": "Send the chart link (starting with https://).",
    "site": "Send the website link (starting with https://).",
    "twitter": "Send the Twitter/X link (starting with https://).",
    "telegram": "Send the Telegram link (starting with https://).",
    "img": "Send a <b>photo</b> or an image link to show on buy alerts.\nSend <code>remove</code> to clear it.",
    "emoji": "Send the emoji you want to use for this token. Any emoji is accepted.",
}


def B(text, data):
    return {"text": text, "callback_data": data}


def U(text, url):
    return {"text": text, "url": url}


def kb(*rows):
    return {"inline_keyboard": [list(r) for r in rows if r]}


def add_url():
    return (f"https://t.me/{BOT_USERNAME[0]}?startgroup=true"
            "&admin=delete_messages+restrict_members+invite_users+pin_messages")


def deep_url(cid):
    return f"https://t.me/{BOT_USERNAME[0]}?start=cfg_{cid}"


def group_buttons(cid):
    """Buttons shown in the group itself. Each one deep-links to the private setup chat."""
    return kb([U("📈 Track a token", f"https://t.me/{BOT_USERNAME[0]}?start=add_{cid}"),
               U("⚙️ Bot settings", deep_url(cid))],
              [U("📖 How it works", f"https://t.me/{BOT_USERNAME[0]}?start=help")])


def home_screen():
    text = (f"🔭 <b>{html.escape(BRAND)}</b>\n"
            "<i>Buy alerts and community protection for Algorand projects.</i>\n\n"
            "<b>Buy alerts</b>\n"
            "Real-time posts for every purchase of your token — amount, value, market cap "
            "and new or existing holder.\n\n"
            "<b>Group protection</b>\n"
            "Captcha verification, anti-scam and anti-spam filters, link control and warnings.\n\n"
            "<b>Simple setup</b>\n"
            "Everything is controlled with buttons. No commands required.\n\n"
            "Add me to your group to begin.")
    return text, kb([U("➕ Add to group", add_url())],
                    [B("⚙️ My groups", "h|groups")],
                    [B("📈 Buy alerts", "h|buyinfo"), B("🛡 Moderation", "h|modinfo")],
                    [B("❓ Help", "h|help")])


def info_screen(name):
    texts = {
        "buyinfo": "📈 <b>Buy alerts</b>\n\nEvery purchase of your token is posted to your group with the amount, "
                   "ALGO and USD value, market cap and holder status, plus Chart and Buy buttons and an "
                   "optional image.\n\n<b>Setup</b>\nAdd the bot to your group → My groups → your group → "
                   "Buy alerts → Add token.",
        "modinfo": "🛡 <b>Group protection</b>\n\n"
                   "• Captcha verification for new members\n"
                   "• Anti-scam: seed-phrase requests, fake support, wallet-connect traps\n"
                   "• Link blocking with an allow-list\n"
                   "• Anti-flood, bad-word filter and forward blocking\n"
                   "• Warnings that lead to a mute or ban\n\n"
                   "<b>Setup</b>\nMy groups → your group → Moderation.",
        "help": "📖 <b>Help &amp; setup</b>\n\n"
                "<b>Getting started</b>\n"
                "1. Tap <b>Add to group</b> and promote the bot to admin\n"
                "2. Open <b>My groups</b> and choose your group\n"
                "3. Set up buy alerts and protection with the buttons\n\n"
                "<b>Buy alerts</b>\n"
                "Add your token's Asset ID and pools are detected automatically. "
                "Customise the chart link, website, minimum buy, emoji and image.\n\n"
                "<b>Protection</b>\n"
                "New members verify with a button. Scams, unwanted links and spam are removed "
                "automatically, and repeat offenders are muted or banned.\n\n"
                "<b>Moderator shortcuts</b>\n"
                "Reply to a message with /warn, /mute, /ban, /kick or /del. "
                "Reverse with /unwarn, /unmute or /unban.\n\n"
                "<i>The bot needs permission to delete messages and restrict members.</i>",
    }
    return texts[name], kb([B("⬅️ Back", "h|home")])


def groups_screen(state, uid):
    rows = []
    for cid, c in state["chats"].items():
        if len(rows) >= 20:
            break
        try:
            if is_admin(int(cid), uid):
                rows.append([B("⚙️ " + (c.get("title") or cid)[:30], f"p|{cid}|g")])
        except ValueError:
            continue
    if not rows:
        return ("You don't manage any groups with me yet.\nAdd me to a group as admin, then come back here.",
                kb([U("➕ Add to group", add_url())], [B("⬅️ Back", "h|home")]))
    return "⚙️ <b>Your groups</b>\nPick one to configure:", kb(*rows, [B("⬅️ Back", "h|home")])


def screen(state, cid, name, arg=""):
    """Returns (text, keyboard) for a group settings screen."""
    chat = get_chat(state, cid)
    cfg = cfg_of(chat)
    title = html.escape(chat.get("title") or str(cid))
    P = lambda s, a="": f"p|{cid}|{s}|{a}" if a else f"p|{cid}|{s}"
    back = lambda s="g", a="": [B("⬅️ Back", P(s, a))]

    if name == "mod":
        rows = [[B(("✅ " if cfg[t] else "❌ ") + LABELS[t], P("tg", t))] for t in TOGGLES]
        rows.append([B("➖", P("wl", "-1")), B(f"⚠️ Warn limit: {cfg['warn_limit']}", P("noop")),
                     B("➕", P("wl", "1"))])
        rows.append([B(f"🔨 At limit: {cfg['warn_action'].upper()}", P("wa"))])
        rows.append([B("🌐 Allowed domains", P("dom")), B("🚫 Bad words", P("bw"))])
        rows.append(back())
        return f"🛡 <b>Moderation</b> · {title}\nTap a feature to switch it on or off.", kb(*rows)
    if name == "dom":
        lst = ", ".join(cfg["allow"]) or "none"
        return (f"🌐 <b>Allowed domains</b> · {title}\nLinks are blocked except these:\n<code>{html.escape(lst)}</code>",
                kb([B("➕ Add domain", P("in", "dom_add")), B("🗑 Clear all", P("clr", "dom"))], back("mod")))
    if name == "bw":
        lst = ", ".join(cfg["badwords"]) or "none"
        return (f"🚫 <b>Bad words</b> · {title}\n<code>{html.escape(lst)}</code>",
                kb([B("➕ Add word", P("in", "bw_add")), B("🗑 Clear all", P("clr", "bw"))], back("mod")))
    if name == "buy" or (name == "tok" and arg not in chat["assets"]):
        rows = [[B(f"💠 {v['name']} ({k})", P("tok", k))] for k, v in chat["assets"].items()]
        rows += [[B("➕ Add token", P("in", "addtoken"))], back()]
        msg = "Tap a token to customise its alerts." if chat["assets"] else "No tokens yet — tap <b>Add token</b>."
        return f"📈 <b>Buy alerts</b> · {title}\n{msg}", kb(*rows)
    if name == "tok":
        c = chat["assets"][arg]
        text = (f"💠 <b>{html.escape(c['name'])}</b> ({arg})\n"
                f"Chart: {html.escape(c.get('chart') or 'default')}\n"
                f"Website: {html.escape(c.get('site') or '—')}\n"
                f"Twitter: {html.escape(c.get('twitter') or '—')}\n"
                f"Telegram: {html.escape(c.get('telegram') or '—')}\n"
                f"Min buy: ${float(c.get('min_usd', 0)):g}\nEmoji: {html.escape(c.get('emoji') or 'not set')}\n"
                f"Image: {'✅ set' if c.get('image') else '—'}")
        return text, kb(
            [B("🔗 Chart link", P("in", f"chart:{arg}")), B("🌐 Website", P("in", f"site:{arg}"))],
            [B("𝕏 Twitter", P("in", f"twitter:{arg}")), B("✈️ Telegram", P("in", f"telegram:{arg}"))],
            [B(f"💵 Min buy: ${float(c.get('min_usd', 0)):g}", P("min", arg)), B(f"{c.get('emoji') or '😀'} Emoji", P("emo", arg))],
            [B("🖼 Alert image", P("in", f"img:{arg}"))],
            [B("🧪 Preview", P("prev", arg)), B("🗑 Remove", P("rm", arg))],
            back("buy"))
    if name == "min":
        row = [B(f"${v}" if v else "Off", P("setmin", f"{arg}:{v}")) for v in PRESET_MIN]
        return "💵 <b>Minimum buy</b>\nHide buys smaller than:", kb(row[:3], row[3:], back("tok", arg))
    if name == "emo":
        return "😀 <b>Alert emoji</b>\nSend your preferred emoji (any emoji is accepted):", kb(
            [B("✏️ Enter my emoji", P("in", f"emoji:{arg}"))], back("tok", arg))
    if name == "rm":
        return (f"🗑 Remove <b>{html.escape(chat['assets'][arg]['name'])}</b> from this group?",
                kb([B("✅ Yes, remove", P("rmyes", arg)), B("❌ No", P("tok", arg))]))
    if name == "wr":
        w = html.escape(html.unescape(cfg["welcome"]))
        r = html.escape(html.unescape(cfg["rules"])) or "—"
        return (f"👋 <b>Welcome &amp; rules</b> · {title}\n<b>Welcome:</b> {w}\n<b>Rules:</b> {r}",
                kb([B("✏️ Welcome message", P("in", "welcome")), B("📜 Rules", P("in", "rules"))],
                   [B("👀 Preview welcome", P("pw"))], back()))
    # default: group home
    return (f"⚙️ <b>{title}</b>\nChoose what to configure:",
            kb([B("🛡 Moderation", P("mod"))], [B("📈 Buy alerts", P("buy"))],
               [B("👋 Welcome & rules", P("wr"))], [B("⬅️ My groups", "h|groups")]))


def prompt_screen(cid, action):
    kind, _, aid = action.partition(":")
    dest = {"dom_add": ("dom", ""), "bw_add": ("bw", ""), "welcome": ("wr", ""), "rules": ("wr", ""),
            "addtoken": ("buy", ""), "chart": ("tok", aid), "site": ("tok", aid), "img": ("tok", aid),
            "emoji": ("tok", aid), "twitter": ("tok", aid), "telegram": ("tok", aid)}[kind]
    data = f"p|{cid}|{dest[0]}" + (f"|{dest[1]}" if dest[1] else "")
    return PROMPTS[kind], kb([B("❌ Cancel", data)])


def edit(msg, text, markup):
    cid, mid = msg["chat"]["id"], msg["message_id"]
    try:
        tg("editMessageText", chat_id=cid, message_id=mid, text=text, parse_mode="HTML",
           disable_web_page_preview=True, reply_markup=markup)
    except Exception as e:
        if "not modified" in str(e):
            return
        try:  # e.g. the message is a photo and can't be edited as text
            tg("deleteMessage", chat_id=cid, message_id=mid)
        except Exception:
            pass
        say(cid, text, reply_markup=markup)


def send_home(uid):
    text, markup = home_screen()
    if BRAND_IMAGE:
        try:
            tg("sendPhoto", chat_id=uid, photo=BRAND_IMAGE, caption=text, parse_mode="HTML", reply_markup=markup)
            return
        except Exception as e:
            print(f"[brand image] {e}", file=sys.stderr)
    say(uid, text, reply_markup=markup)


def on_panel(state, cq):
    uid, msg, data = cq["from"]["id"], cq["message"], cq["data"]
    inputs = state.setdefault("inputs", {})
    parts = data.split("|", 3)

    if parts[0] == "h":  # private-chat menu (no group involved)
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        inputs.pop(str(uid), None)
        s = parts[1]
        if s in ("buyinfo", "modinfo", "help"):
            edit(msg, *info_screen(s))
        elif s == "groups":
            edit(msg, *groups_screen(state, uid))
        else:
            edit(msg, *home_screen())
        return

    cid, name = int(parts[1]), parts[2]
    arg = parts[3] if len(parts) > 3 else ""
    if not is_admin(cid, uid):
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Only group admins can do that.", show_alert=True)
        return
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    if name == "noop":
        return
    chat = get_chat(state, cid)
    cfg, mset = cfg_of(chat), chat["mod"]
    title = html.escape(chat.get("title") or str(cid))
    aid_part = arg.split(":")[0]
    inputs.pop(str(uid), None)  # leaving any prompt cancels it

    if name == "in":
        inputs[str(uid)] = {"a": arg, "cid": cid}
        edit(msg, *prompt_screen(cid, arg))
        return
    if name == "tg" and arg in TOGGLES:
        mset[arg] = not cfg[arg]
        name = "mod"
    elif name == "wl":
        mset["warn_limit"] = max(1, min(10, cfg["warn_limit"] + int(arg)))
        name = "mod"
    elif name == "wa":
        mset["warn_action"] = "ban" if cfg["warn_action"] == "mute" else "mute"
        name = "mod"
    elif name == "clr":
        mset["allow" if arg == "dom" else "badwords"] = []
        name = arg
    elif name == "setmin" and aid_part in chat["assets"]:
        chat["assets"][aid_part]["min_usd"] = float(arg.split(":")[1])
        name, arg = "tok", aid_part
    elif name == "rmyes":
        chat["assets"].pop(arg, None)
        name = "buy"
    elif name == "pw":
        say(uid, "👀 <b>Welcome preview</b>\n\n" + cfg["welcome"].replace("{name}", "<b>NewMember</b>")
            .replace("{chat}", title))
        return
    elif name == "prev" and arg in chat["assets"]:
        try:
            c = chat["assets"][arg]
            meta = asset_meta(int(arg))
            b = {"txid": "PREVIEW", "buyer": "PREVIEWADDRESS", "asset_id": int(arg),
                 "token_raw": int(1000 * 10 ** meta["decimals"]), "algo_micro": 69_000_000, "round": 0}
            text, _ = format_alert(b, meta, c, algo_usd(), 0)
            send_alert(uid, c, arg, "🧪 <i>Preview</i>\n" + text)
        except Exception as e:
            say(uid, f"Couldn't build a preview right now ({html.escape(str(e))}).")
        return
    edit(msg, *screen(state, cid, name, arg))


def apply_input(state, uid, msg, inp):
    """Handle the text/photo a user sent after a prompt. Returns (screen, arg, note) or None."""
    a, cid = inp["a"], inp["cid"]
    if not is_admin(cid, uid):
        return None
    chat = get_chat(state, cid)
    mset, cfg = chat["mod"], cfg_of(chat)
    text = (msg.get("text") or "").strip()
    kind, _, aid = a.partition(":")

    if kind == "dom_add":
        d = re.sub(r"^https?://", "", text.lower()).split("/")[0].strip()
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", d):
            return "dom", "", "⚠️ That doesn't look like a domain. Try e.g. tinyman.org"
        mset["allow"] = sorted(set(cfg["allow"]) | {d})
        return "dom", "", f"✅ Allowed {html.escape(d)}"
    if kind == "bw_add":
        w = text.lower().split()[0] if text else ""
        if not w:
            return "bw", "", "⚠️ Send one word."
        mset["badwords"] = sorted(set(cfg["badwords"]) | {w})
        return "bw", "", "✅ Added"
    if kind in ("welcome", "rules"):
        if not text:
            return "wr", "", "⚠️ Send some text."
        mset[kind] = html.escape(text)
        return "wr", "", "✅ Saved"
    if kind == "addtoken":
        if not text.isdigit():
            return "buy", "", "⚠️ The Asset ID must be a number."
        try:
            meta = asset_meta(int(text))
        except Exception:
            return "buy", "", "⚠️ Couldn't find that asset on Algorand mainnet."
        chat["assets"][text] = {"name": meta["name"], "min_usd": 0, "chart": "", "site": "",
                                "emoji": "🟢", "image": ""}
        if text not in state["assets"]:
            state["assets"][text] = {"round": get_json(f"{IDX}/health")["round"], "seen": []}
        return "tok", text, f"✅ Now tracking {html.escape(meta['name'])}"
    if kind == "emoji":
        c = chat["assets"].get(aid)
        if not c:
            return "buy", "", "⚠️ That token is no longer tracked here."
        if not text or any(ch.isspace() for ch in text) or not any(ord(ch) > 127 for ch in text):
            return "tok", aid, "⚠️ Send one emoji without spaces. Any emoji is accepted."
        c["emoji"] = text
        return "tok", aid, "✅ Custom emoji saved"
    if kind in ("chart", "site", "twitter", "telegram", "img"):
        c = chat["assets"].get(aid)
        if not c:
            return "buy", "", "⚠️ That token isn't tracked here any more."
        if kind == "img":
            if msg.get("photo"):
                c["image"] = msg["photo"][-1]["file_id"]
            elif text.lower() == "remove":
                c["image"] = ""
            elif re.match(r"https?://\S+$", text):
                c["image"] = text
            else:
                return "tok", aid, "⚠️ Send a photo, an image link, or the word remove."
            return "tok", aid, "✅ Alert image updated"
        if not re.match(r"https?://\S+$", text):
            return "tok", aid, "⚠️ Send a full link starting with https://"
        c[{"chart": "chart", "site": "site", "twitter": "twitter", "telegram": "telegram"}[kind]] = text
        return "tok", aid, "✅ Saved"
    return None


def handle_track_setup(state, uid, msg, inp):
    """Collect project links and a user-supplied emoji after validating a token."""
    inputs = state.setdefault("inputs", {})
    cid, stage = inp["cid"], inp["a"]
    text = (msg.get("text") or "").strip()

    if stage == "addtoken":
        if not text.isdigit():
            inputs[str(uid)] = inp
            say(uid, "⚠️ The Asset ID must be a number. Send the token Asset ID to continue.")
            return
        try:
            meta = asset_meta(int(text))
        except Exception:
            inputs[str(uid)] = inp
            say(uid, "⚠️ Could not find that asset on Algorand mainnet. Send a valid Asset ID.")
            return
        chat = get_chat(state, cid)
        chat["assets"][text] = {"name": meta["name"], "min_usd": 0, "chart": "", "site": "",
                                "twitter": "", "telegram": "", "emoji": "", "image": ""}
        if text not in state["assets"]:
            state["assets"][text] = {"round": get_json(f"{IDX}/health")["round"], "seen": []}
        inputs[str(uid)] = {"a": "track_telegram", "cid": cid, "aid": text}
        say(uid, f"✅ Token <b>{html.escape(meta['name'])}</b> found.\n\n✈️ Send the project Telegram link (or type <code>skip</code>).")
        return

    aid = inp["aid"]
    token = get_chat(state, cid)["assets"].get(aid)
    if not token:
        say(uid, "That token is no longer tracked. Start again from Track a token.")
        return

    if stage == "track_emoji":
        if not text or any(ch.isspace() for ch in text) or not any(ord(ch) > 127 for ch in text):
            inputs[str(uid)] = inp
            say(uid, "⚠️ Send one emoji without spaces. Any emoji is accepted.")
            return
        token["emoji"] = text
        t, k = screen(state, cid, "tok", aid)
        say(uid, f"✅ Now tracking <b>{html.escape(token['name'])}</b>. Your website, Twitter/X, Telegram, and custom emoji have been saved.\n\n{t}",
            reply_markup=k)
        return

    fields = {
        "track_telegram": ("telegram", "✈️ Send the project Telegram link (or type <code>skip</code>).", "track_twitter"),
        "track_twitter": ("twitter", "𝕏 Send the project Twitter/X link (or type <code>skip</code>).", "track_site"),
        "track_site": ("site", "🌐 Send the project website link (or type <code>skip</code>).", "track_emoji"),
    }
    field, next_prompt, next_stage = fields[stage]
    if text.lower() == "skip":
        token[field] = ""
    elif re.match(r"https?://\\S+$", text):
        token[field] = text
    else:
        inputs[str(uid)] = inp
        label = {"site": "website", "twitter": "Twitter/X", "telegram": "Telegram"}[field]
        say(uid, f"⚠️ Send a full {label} link starting with https://, or type <code>skip</code>.")
        return
    inputs[str(uid)] = {"a": next_stage, "cid": cid, "aid": aid}
    if next_stage == "track_emoji":
        say(uid, "😀 Send your preferred emoji for this token. You can send any emoji; there are no preset choices.")
    else:
        say(uid, next_prompt)


def handle_dm(state, msg):
    uid = msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    inputs = state.setdefault("inputs", {})

    if cmd == "/start":
        inputs.pop(str(uid), None)
        payload = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        if payload == "help":
            t, k = info_screen("help")
            say(uid, t, reply_markup=k)
            return
        if payload.startswith("add_"):  # "Track a token" button in the group
            try:
                cid = int(payload[4:])
            except ValueError:
                cid = None
            if cid is not None and str(cid) in state["chats"] and is_admin(cid, uid):
                inputs[str(uid)] = {"a": "addtoken", "cid": cid}
                t, k = prompt_screen(cid, "addtoken")
                say(uid, f"📈 <b>Track a token</b> · {html.escape(state['chats'][str(cid)].get('title') or '')}\n\n{t}",
                    reply_markup=k)
            else:
                say(uid, "You need to be an admin of that group to do that.")
            return
        if payload.startswith("cfg_"):
            try:
                cid = int(payload[4:])
            except ValueError:
                cid = None
            if cid is not None and str(cid) in state["chats"] and is_admin(cid, uid):
                t, k = screen(state, cid, "g")
                say(uid, t, reply_markup=k)
            else:
                say(uid, "You need to be an admin of that group to configure it.")
            return
        send_home(uid)
        return
    if cmd == "/help":
        t, k = info_screen("help")
        say(uid, t, reply_markup=k)
        return
    if cmd == "" and str(uid) in inputs:
        inp = inputs.pop(str(uid))
        if inp.get("a") == "addtoken" or inp.get("a", "").startswith("track_"):
            handle_track_setup(state, uid, msg, inp)
            return
        res = apply_input(state, uid, msg, inp)
        if not res:
            say(uid, "That request expired. Open the menu with /start.")
            return
        name, arg, note = res
        t, k = screen(state, inp["cid"], name, arg)
        say(uid, f"{note}\n\n{t}", reply_markup=k)
        return
    send_home(uid)


def on_my_chat_member(state, m):
    chat = m["chat"]
    if chat["type"] == "private":
        return
    status = m["new_chat_member"]["status"]
    c = get_chat(state, chat["id"])
    c["title"] = chat.get("title", "")
    if status == "administrator":
        say(chat["id"], f"🔭 <b>{html.escape(BRAND)}</b> is active in this group.\n\n"
                        "Group admins can now track a token for buy alerts and configure protection.",
            reply_markup=group_buttons(chat["id"]))
    elif status == "member":
        say(chat["id"], f"🔭 <b>{html.escape(BRAND)}</b> has been added.\n\n"
                        "To activate it, promote the bot to <b>admin</b> with permission to delete messages "
                        "and restrict users.")


# ====================================================================== update dispatch
def handle_update(state, u):
    if "my_chat_member" in u:
        on_my_chat_member(state, u["my_chat_member"])
        return
    if "callback_query" in u:
        cq = u["callback_query"]
        if (cq.get("data") or "").startswith(("p|", "h|")):
            on_panel(state, cq)
        else:
            on_callback(state, cq)
        return
    msg = u.get("message") or u.get("edited_message")
    if not msg or "chat" not in msg:
        return
    edited = "edited_message" in u
    if msg["chat"]["type"] == "private":
        if not edited and "from" in msg:
            handle_dm(state, msg)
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
        if text.split()[0].split("@")[0].lower() in ("/start", "/help"):
            say(cid, HELP, reply_markup=group_buttons(cid))
            return
        if text.split()[0].split("@")[0].lower() in ("/settings", "/panel"):
            if sender_is_admin(msg):
                say(cid, "⚙️ Settings open in a private chat with the bot (admins only).",
                    reply_markup=kb([U("⚙️ Open settings", deep_url(cid))]))
            else:
                say(cid, "Only group admins can open settings.")
            return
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
        # The ALGO leg may go to another pool/router in a routed swap.
        # Correlate outgoing ALGO from the buyer across the complete atomic group.
        algo = sum(x["payment-transaction"]["amount"] for x in flat
                   if x.get("tx-type") == "pay" and x.get("sender") == buyer
                   and x["payment-transaction"].get("receiver") != buyer)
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
    decimals = 10 ** meta["decimals"]
    tokens = b["token_raw"] / decimals
    algo = b["algo_micro"] / 1e6
    spent_usd = algo * price_usd
    supply_raw = circulating(b["asset_id"], meta)
    supply = supply_raw / decimals
    token_price = spent_usd / tokens if tokens else 0
    market_cap = token_price * supply
    existing = holder_bal > b["token_raw"]
    position = (holder_bal / supply_raw * 100) if existing and supply_raw else 0
    unit = html.escape(meta["name"])
    buyer_short = b["buyer"][:7] + "..." + b["buyer"][-5:]
    tx_short = b["txid"][:8] + "..." + b["txid"][-6:]
    holder_text = (f"Existing holder · {position:.4f}% of supply"
                   if existing else "🆕 New holder")
    lines = [
        f"{html.escape(cfg.get('emoji') or '🟢')} <b>{unit} Buy!</b>",
        f"💵 <b>${spent_usd:,.2f}</b>",
        f"Spent: ${spent_usd:,.2f} ({algo:,.4f} ALGO)",
        f"Got: {tokens:,.4f} {unit}",
        f'Buyer: <a href="https://allo.info/account/{b["buyer"]}">{buyer_short}</a> · '
        f'<a href="https://allo.info/tx/{b["txid"]}">TX {tx_short}</a>',
        f"Position: {holder_text}",
        f"Price: ${token_price:.10f}",
        f"Market Cap: ${market_cap:,.2f}",
    ]
    return "\n".join(lines), spent_usd


def alert_kb(c, aid, txid=None):
    """Scan, chart, buy, and trending links under every buy alert."""
    chart = c.get("chart") or f"https://vestige.fi/asset/{aid}"
    buy = f"https://app.tinyman.org/swap?asset_in=0&asset_out={aid}"
    scan = f"https://allo.info/tx/{txid}" if txid else f"https://allo.info/asset/{aid}"
    trending_channel = os.getenv("TRENDING_CHANNEL", "").strip().lstrip("@")
    trending = (f"https://t.me/{trending_channel}" if trending_channel
                else f"https://t.me/{BOT_USERNAME[0]}?start=trending")
    rows = [[{"text": "🔎 Scan", "url": scan}, {"text": "📊 Chart", "url": chart}],
            [{"text": "🛒 Buy", "url": buy}, {"text": "🔥 Trending", "url": trending}]]
    for label, field in (("🌐 Website", "site"), ("𝕏 Twitter", "twitter"), ("✈️ Telegram", "telegram")):
        if c.get(field):
            rows.append([{"text": label, "url": c[field]}])
    return {"inline_keyboard": rows}


def send_alert(cid, c, aid, text, txid=None):
    kbd = alert_kb(c, aid, txid)
    if c.get("image"):
        try:
            tg("sendPhoto", chat_id=cid, photo=c["image"], caption=text, parse_mode="HTML", reply_markup=kbd)
            return
        except Exception as e:
            print(f"[photo {cid}] {e}", file=sys.stderr)
    say(cid, text, reply_markup=kbd)


def scan_asset(state, aid):
    st, asset_id = state["assets"][aid], int(aid)
    txns = idx_all(f"/v2/assets/{aid}/transactions", "transactions", **{"min-round": st["round"] + 1})
    if not txns:
        return
    meta, price = asset_meta(asset_id), algo_usd()
    # Fetch the complete round, not only the pool account's transactions.
    # Routed swaps can pay ALGO to an earlier pool/router while a later pool
    # sends the tracked ASA to the buyer; an account-filtered query omits that pay.
    round_txns, new = {}, []
    for pool, rnd in pool_candidates(txns, asset_id):
        if rnd not in round_txns:
            round_txns[rnd] = idx_all("/v2/transactions", "transactions",
                                      **{"min-round": rnd, "max-round": rnd})
        for b in find_buys(round_txns[rnd], asset_id, pool):
            if b["txid"] not in st["seen"] and all(b["txid"] != n["txid"] for n in new):
                b["asset_id"] = asset_id
                new.append(b)
    for b in sorted(new, key=lambda x: x["round"]):
        st["seen"] = (st["seen"] + [b["txid"]])[-300:]
        bal = asset_balance(b["buyer"], asset_id)
        buy_usd = b["algo_micro"] / 1e6 * price
        for cid, chat in state["chats"].items():
            c = chat["assets"].get(aid)
            if not c:
                continue
            text, usd = format_alert(b, meta, c, price, bal)
            if usd >= float(c.get("min_usd", 0)):
                send_alert(cid, c, aid, text, b["txid"])
        # Maintain rolling 24-hour ALGO buy volume for the Trending list.
        volume = state.setdefault("buy_volume_24h", {})
        entries = volume.setdefault(aid, [])
        entries.append([now(), buy_usd])
        cutoff = now() - 86400
        volume[aid] = [item for item in entries if item[0] >= cutoff]
        # The public buy channel receives each detected purchase once, independent
        # of per-group minimums. st["seen"] is the shared transaction de-duplicator.
        channel_cfg = {"name": meta["name"], "min_usd": CHANNEL_MIN_USD,
                       "chart": "", "site": "", "emoji": "🟢", "image": ""}
        channel_text, channel_usd = format_alert(b, meta, channel_cfg, price, bal)
        if BUY_CHANNEL and channel_usd >= CHANNEL_MIN_USD:
            send_alert(BUY_CHANNEL, channel_cfg, aid, channel_text, b["txid"])
    st["round"] = max(t.get("confirmed-round", 0) for t in txns)


# ====================================================================== main loop
def run():
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN")
    state = load()
    me = tg("getMe")
    BOT_USERNAME[0] = me["username"]
    try:
        tg("setMyCommands", commands=[{"command": "start", "description": "Open the menu"},
                                      {"command": "help", "description": "How to use the bot"}])
        tg("setMyShortDescription", short_description=f"{BRAND}: Algorand buy alerts + group moderation")
        tg("setMyDescription", description=f"{BRAND} posts live buy alerts for any Algorand token and "
           "protects your group from scams and spam. Tap START to set it up with buttons.")
    except Exception as e:
        print(f"[profile] {e}", file=sys.stderr)
    print(f"@{me['username']} running | {len(state['chats'])} chats | {len(state['assets'])} tokens")
    while True:
        try:
            ups = tg("getUpdates", offset=state["offset"], timeout=3,
                     allowed_updates=["message", "edited_message", "callback_query", "my_chat_member"]) or []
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
    # Routed buy: buyer pays a different pool/router but receives ASA from this pool.
    routed = [
        {"id": "R1", "group": "RG", "confirmed-round": 3, "tx-type": "pay", "sender": buyer,
         "payment-transaction": {"amount": 25_000_000, "receiver": "ROUTER"}},
        {"id": "R2", "group": "RG", "confirmed-round": 3, "tx-type": "appl", "sender": buyer,
         "inner-txns": [{"id": "ri", "tx-type": "axfer", "sender": pool,
                         "asset-transfer-transaction": {"asset-id": aid, "amount": 2500, "receiver": buyer}}]},
    ]
    assert len(find_buys(routed, aid, pool)) == 1
    assert hosts_in("see e.g. this, and hello.zzzz") == set()
    # 12. button dashboard
    BOT_USERNAME[0] = "TestBot"
    C = state["chats"]["-1"]

    def dm(uid, text=None, **kw):
        n[0] += 1
        d = {"message_id": n[0], "chat": {"id": uid, "type": "private"},
             "from": {"id": uid, "first_name": "A"}}
        if text is not None:
            d["text"] = text
        d.update(kw)
        reset()
        handle_update(state, {"update_id": n[0], "message": d})

    def cb(data, uid=99):
        reset()
        handle_update(state, {"callback_query": {
            "id": "q", "data": data, "from": {"id": uid, "first_name": "x"},
            "message": {"message_id": 7, "chat": {"id": uid, "type": "private"}}}})
        return [p for m, p in calls if m == "editMessageText"]

    def sent():
        return [p for m, p in calls if m == "sendMessage"]

    dm(99, "/start")
    s = sent()[0]
    assert "Algo Scope" in s["text"] and "startgroup=true" in json.dumps(s["reply_markup"])
    e = cb("h|groups")
    assert "Monko" in json.dumps(e[0]["reply_markup"], ensure_ascii=False)
    assert "Moderation" in json.dumps(cb("p|-1|g")[0]["reply_markup"], ensure_ascii=False)
    before = cfg_of(C)["antiscam"]
    cb("p|-1|tg|antiscam")
    assert cfg_of(C)["antiscam"] is (not before)
    e = cb("p|-1|tg|antiscam", uid=5)  # non-admin is refused and nothing changes
    assert not e and any(m == "answerCallbackQuery" and p.get("show_alert") for m, p in calls)
    assert cfg_of(C)["antiscam"] is (not before)
    cb("p|-1|wl|1")
    assert cfg_of(C)["warn_limit"] == 4
    cb("p|-1|wa")
    assert cfg_of(C)["warn_action"] == "ban"
    # guided input: allowed domain
    cb("p|-1|in|dom_add")
    assert "99" in state["inputs"]
    dm(99, "https://Example.com/path")
    assert "example.com" in cfg_of(C)["allow"] and "Allowed" in sent()[0]["text"]
    dm(99, "not a domain")  # no pending input now -> just shows the menu
    assert "Algo Scope" in sent()[0]["text"]
    cb("p|-1|in|dom_add"); dm(99, "nodot")
    assert "doesn't look like a domain" in sent()[0]["text"]
    # token panel flow
    C["assets"]["42"] = {"name": "TST", "min_usd": 0, "chart": "", "site": "", "emoji": "🟢", "image": ""}
    assert "TST" in json.dumps(cb("p|-1|buy")[0]["reply_markup"])
    cb("p|-1|setmin|42:50")
    assert C["assets"]["42"]["min_usd"] == 50
    cb("p|-1|in|emoji:42"); dm(99, "🧪")
    assert C["assets"]["42"]["emoji"] == "🧪"
    cb("p|-1|in|chart:42"); dm(99, "hello")
    assert C["assets"]["42"]["chart"] == "" and "https://" in sent()[0]["text"]
    cb("p|-1|in|chart:42"); dm(99, "https://dexscreener.com/algorand/x")
    assert C["assets"]["42"]["chart"].startswith("https://dexscreener")
    cb("p|-1|in|img:42"); dm(99, photo=[{"file_id": "small"}, {"file_id": "BIG"}])
    assert C["assets"]["42"]["image"] == "BIG"
    kbd = alert_kb(C["assets"]["42"], "42", "TX42")
    assert kbd["inline_keyboard"][0][0]["url"] == "https://allo.info/tx/TX42"
    assert kbd["inline_keyboard"][0][1]["url"].startswith("https://dexscreener")
    assert "asset_out=42" in kbd["inline_keyboard"][1][0]["url"]
    assert "start=trending" in kbd["inline_keyboard"][1][1]["url"]
    reset(); send_alert(-1, C["assets"]["42"], "42", "hi", "TX42")
    assert "sendPhoto" in names()
    cb("p|-1|rm|42"); cb("p|-1|rmyes|42")
    assert "42" not in C["assets"]
    # deep link + group /settings + bot added as admin
    dm(99, "/start cfg_-1")
    assert "Moderation" in json.dumps(sent()[0]["reply_markup"], ensure_ascii=False)
    dm(5, "/start cfg_-1")
    assert "need to be an admin" in sent()[0]["text"]
    reset(); handle_update(state, M(99, "/settings"))
    assert "start=cfg_-1" in json.dumps(sent()[0]["reply_markup"])
    reset(); handle_update(state, M(5, "/settings"))
    assert "reply_markup" not in sent()[0]
    for c in ("/start", "/help@TestBot"):  # group /start shows a clean card, never a command dump
        reset(); handle_update(state, M(5, c))
        s = sent()[0]
        assert "/warn" not in s["text"] and "Algo Scope" in s["text"]
        assert "start=cfg_-1" in json.dumps(s["reply_markup"]) and "start=help" in json.dumps(s["reply_markup"])
    reset(); handle_update(state, M(5, "/start"))
    mk = json.dumps(sent()[0]["reply_markup"], ensure_ascii=False)
    assert "Track a token" in mk and "Bot settings" in mk and "start=add_-1" in mk
    dm(99, "/start add_-1")
    assert state["inputs"]["99"]["a"] == "addtoken" and "Asset ID" in sent()[0]["text"]
    dm(99, "abc")  # invalid Asset ID keeps the Track Token flow active
    assert "must be a number" in sent()[0]["text"] and state["inputs"]["99"]["a"] == "addtoken"
    dm(5, "/start add_-1")
    assert "need to be an admin" in sent()[0]["text"] and "5" not in state["inputs"]
    dm(5, "/start help")
    assert "Getting started" in sent()[0]["text"]
    assert "Real-time posts" in home_screen()[0] and "/warn" not in home_screen()[0]
    reset(); handle_update(state, {"update_id": 99, "my_chat_member": {
        "chat": G, "new_chat_member": {"status": "administrator"}}})
    assert "start=cfg_-1" in json.dumps(sent()[0]["reply_markup"])
    print("selftest OK")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else run()