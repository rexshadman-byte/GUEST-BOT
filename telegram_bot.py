import concurrent.futures
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import threading
import time

import requests

from rex_engine import (
    OUTPUT_FOLDER,
    check_version,
    create_one_fast,
    ensure_output_dir,
    is_rare_account,
    save_account,
    start_proxy_harvester,
)


# ==================== RENDER KEEP-ALIVE PORT SERVER ====================
def _start_keepalive_server():
    port_raw = os.environ.get("PORT", "10000").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 10000

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"REX TELEGRAM BOT RUNNING")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            return

    def _serve():
        while True:
            try:
                srv = HTTPServer(("0.0.0.0", port), _HealthHandler)
                srv.serve_forever()
            except Exception:
                time.sleep(2)

    threading.Thread(target=_serve, daemon=True).start()


# Start port binding immediately on import/startup for Render Web Service
_start_keepalive_server()

# ==================== BOT & ADMIN CONFIG ====================
BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "9258224251:AAH7jO0gFiebu1bflElgutbST5Jmd1qcVJk").strip()
_ADMIN_ENV = os.environ.get("ADMIN_IDS", "8574277447").strip()
ADMIN_IDS = {int(x.strip()) for x in _ADMIN_ENV.split(",") if x.strip().isdigit()}

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}" if BOT_TOKEN else ""
CONFIG_FILE = os.path.join(OUTPUT_FOLDER, "tg_user_configs.json")
STATE_FILE = os.path.join(OUTPUT_FOLDER, "tg_bot_state.json")

DEFAULT_CFG = {
    "region": "BD",
    "prefix": "REX",
    "bio": "",
    "count": 1,
}

DEFAULT_STATE = {
    "users": {},        # str(user_id): {"name": ..., "username": ..., "joined_at": ...}
    "channels": [],     # max 4 items: [{"chat_id": "@chan", "url": "https://t.me/chan", "title": "Channel 1"}]
    "total_generated": 0,
}

_DATA_LOCK = threading.Lock()
_ACTIVE_JOBS = {}      # chat_id -> threading.Event
_JOB_LOCK = threading.Lock()
_PENDING_INPUT = {}    # admin_id -> "set_channels" | "broadcast"


def is_admin(user_id: int) -> bool:
    if not ADMIN_IDS:
        # If no ADMIN_IDS env is set, first user who messages becomes admin
        return True
    return int(user_id) in ADMIN_IDS


def _load_json(path: str, fallback: dict) -> dict:
    ensure_output_dir()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return json.loads(json.dumps(fallback))


def _save_json(path: str, data: dict):
    ensure_output_dir()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _load_state() -> dict:
    st = _load_json(STATE_FILE, DEFAULT_STATE)
    if not isinstance(st.get("users"), dict):
        st["users"] = {}
    if not isinstance(st.get("channels"), list):
        st["channels"] = []
    if not isinstance(st.get("total_generated"), int):
        st["total_generated"] = 0
    return st


def register_user(user_obj: dict):
    if not user_obj or "id" not in user_obj:
        return
    uid = int(user_obj["id"])
    with _DATA_LOCK:
        st = _load_state()
        # Bootstrap first user as admin if ADMIN_IDS was empty
        if not ADMIN_IDS and len(st["users"]) == 0:
            ADMIN_IDS.add(uid)
        key = str(uid)
        full_name = " ".join(x for x in [user_obj.get("first_name", ""), user_obj.get("last_name", "")] if x).strip() or "User"
        uname = f"@{user_obj['username']}" if user_obj.get("username") else "N/A"
        if key not in st["users"]:
            st["users"][key] = {
                "id": uid,
                "name": full_name,
                "username": uname,
                "first_seen": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        else:
            st["users"][key]["name"] = full_name
            st["users"][key]["username"] = uname
        _save_json(STATE_FILE, st)


def inc_generated_stat(n: int = 1):
    with _DATA_LOCK:
        st = _load_state()
        st["total_generated"] = int(st.get("total_generated", 0)) + int(n)
        _save_json(STATE_FILE, st)


def get_channels() -> list:
    with _DATA_LOCK:
        st = _load_state()
        return list(st.get("channels", []))[:4]


def set_channels(ch_list: list) -> list:
    trimmed = ch_list[:4]
    with _DATA_LOCK:
        st = _load_state()
        st["channels"] = trimmed
        _save_json(STATE_FILE, st)
    return trimmed


def get_user_cfg(chat_id: int) -> dict:
    key = str(chat_id)
    with _DATA_LOCK:
        all_c = _load_json(CONFIG_FILE, {})
        if key not in all_c:
            all_c[key] = dict(DEFAULT_CFG)
            _save_json(CONFIG_FILE, all_c)
        merged = dict(DEFAULT_CFG)
        merged.update(all_c[key])
        return merged


def update_user_cfg(chat_id: int, **kwargs) -> dict:
    key = str(chat_id)
    with _DATA_LOCK:
        all_c = _load_json(CONFIG_FILE, {})
        cur = dict(DEFAULT_CFG)
        cur.update(all_c.get(key, {}))
        cur.update(kwargs)
        all_c[key] = cur
        _save_json(CONFIG_FILE, all_c)
        return cur


def revert_user_cfg(chat_id: int) -> dict:
    return update_user_cfg(chat_id, **DEFAULT_CFG)


def tg_post(method: str, payload: dict = None, files: dict = None):
    if not API_BASE:
        return None
    try:
        if files:
            r = requests.post(f"{API_BASE}/{method}", data=payload or {}, files=files, timeout=25)
        else:
            r = requests.post(f"{API_BASE}/{method}", json=payload or {}, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


# ==================== FORCE JOIN VERIFICATION ====================
def _normalize_channel_target(raw_target: str) -> str:
    t = raw_target.strip()
    if t.startswith("https://t.me/") or t.startswith("http://t.me/"):
        slug = t.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
        if slug and not slug.startswith("+") and not slug.startswith("joinchat"):
            return f"@{slug}"
    if t and not t.startswith("@") and not t.lstrip("-").isdigit():
        return f"@{t}"
    return t


def check_user_joined_channels(user_id: int) -> tuple:
    """Returns (all_joined: bool, missing_channels: list)"""
    channels = get_channels()
    if not channels:
        return True, []

    missing = []
    for idx, ch in enumerate(channels, start=1):
        target = ch.get("chat_id") or ch.get("url") or ""
        norm = _normalize_channel_target(target)
        if not norm:
            continue
        res = tg_post("getChatMember", {"chat_id": norm, "user_id": int(user_id)})
        ok = False
        if isinstance(res, dict) and res.get("ok"):
            status = ((res.get("result") or {}).get("status") or "").lower()
            if status in ("creator", "administrator", "member", "restricted"):
                # If restricted, check is_member if present
                if status == "restricted":
                    ok = bool((res.get("result") or {}).get("is_member", True))
                else:
                    ok = True
        if not ok:
            missing.append({
                "index": idx,
                "title": ch.get("title") or f"Channel {idx}",
                "url": ch.get("url") or (f"https://t.me/{norm.lstrip('@')}" if norm.startswith("@") else "https://t.me/"),
            })

    return (len(missing) == 0), missing


def force_join_keyboard(channels: list) -> dict:
    rows = []
    for i, ch in enumerate(channels[:4], start=1):
        url = ch.get("url") or "https://t.me/"
        title = ch.get("title") or f"Channel {i}"
        rows.append([{"text": f"📢 Join {i}: {title}", "url": url}])
    rows.append([{"text": "✅ Verify Join", "callback_data": "verify_join"}])
    rows.append([{"text": "⬅️ Back", "callback_data": "back_home"}])
    return {"inline_keyboard": rows}


def send_force_join_prompt(chat_id: int, missing: list = None):
    channels = missing if missing else get_channels()
    if not channels:
        send_home_menu(chat_id)
        return
    txt = (
        "<b>🔒 চ্যানেল জয়েন ভেরিফিকেশন প্রয়োজন</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "বট ব্যবহার করার আগে নিচের চ্যানেলগুলোতে জয়েন করুন, তারপর <b>Verify Join</b> বাটনে চাপ দিন।"
    )
    tg_post(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": txt,
            "parse_mode": "HTML",
            "reply_markup": force_join_keyboard(channels),
        },
    )


# ==================== PREMIUM INLINE MENUS ====================
def home_keyboard(user_id: int) -> dict:
    rows = [
        [
            {"text": "⚙️ Generator Options", "callback_data": "menu_options"},
            {"text": "🚀 Run Generator", "callback_data": "run_gen"},
        ],
        [
            {"text": "🛑 Stop Job", "callback_data": "stop_gen"},
            {"text": "📁 Get Files", "callback_data": "send_files"},
        ],
        [
            {"text": "↩️ Revert Defaults", "callback_data": "revert_cfg"},
        ],
    ]
    if is_admin(user_id):
        rows.append([{"text": "👑 Admin Panel", "callback_data": "admin_panel"}])
    return {"inline_keyboard": rows}


def options_keyboard(cfg: dict) -> dict:
    reg = cfg.get("region", "BD")
    cnt = cfg.get("count", 1)
    bd_mark = "✅ " if reg == "BD" else ""
    ind_mark = "✅ " if reg == "IND" else ""
    return {
        "inline_keyboard": [
            [
                {"text": f"{bd_mark}🌍 Server: BD", "callback_data": "set_reg_BD"},
                {"text": f"{ind_mark}🌍 Server: IND", "callback_data": "set_reg_IND"},
            ],
            [
                {"text": f"{'✅ ' if cnt == 1 else ''}🔢 1", "callback_data": "set_cnt_1"},
                {"text": f"{'✅ ' if cnt == 3 else ''}🔢 3", "callback_data": "set_cnt_3"},
                {"text": f"{'✅ ' if cnt == 5 else ''}🔢 5", "callback_data": "set_cnt_5"},
                {"text": f"{'✅ ' if cnt == 10 else ''}🔢 10", "callback_data": "set_cnt_10"},
            ],
            [
                {"text": "✏️ Set Name (/setname)", "callback_data": "hint_name"},
                {"text": "💬 Set Bio (/setbio)", "callback_data": "hint_bio"},
            ],
            [
                {"text": "↩️ Revert Defaults", "callback_data": "revert_cfg"},
                {"text": "⬅️ Back", "callback_data": "back_home"},
            ],
        ]
    }


def admin_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "👥 Users List", "callback_data": "adm_users"},
                {"text": "📊 Live Stats", "callback_data": "adm_stats"},
            ],
            [
                {"text": "📢 Set 4 Channels", "callback_data": "adm_set_ch"},
                {"text": "📣 Broadcast", "callback_data": "adm_broadcast"},
            ],
            [
                {"text": "🗑️ Clear Channels", "callback_data": "adm_clear_ch"},
                {"text": "⬅️ Back", "callback_data": "back_home"},
            ],
        ]
    }


def back_to_admin_keyboard() -> dict:
    return {"inline_keyboard": [[{"text": "⬅️ Back to Admin", "callback_data": "admin_panel"}]]}


def format_home_text(chat_id: int) -> str:
    cfg = get_user_cfg(chat_id)
    bio_lbl = re.sub(r"\[[^\]]*\]", "", cfg["bio"]).strip() if cfg["bio"] else "Auto Stylish REX Bio"
    return (
        "<b>✨ REX PREMIUM ACCOUNT BOT ✨</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Server:</b> <code>{cfg['region']}</code>\n"
        f"• <b>Name Prefix:</b> <code>{cfg['prefix']}</code>\n"
        f"• <b>Auto Bio:</b> <code>{bio_lbl}</code>\n"
        f"• <b>Count:</b> <code>{cfg['count']}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "নিচের প্রিমিয়াম বাটনগুলো ব্যবহার করে সহজেই সেটিংস ও জেনারেটর কন্ট্রোল করুন।"
    )


def send_home_menu(chat_id: int, edit_message_id: int = None, extra_prefix: str = ""):
    txt = (f"{extra_prefix}\n\n" if extra_prefix else "") + format_home_text(chat_id)
    payload = {
        "chat_id": chat_id,
        "text": txt,
        "parse_mode": "HTML",
        "reply_markup": home_keyboard(chat_id),
    }
    if edit_message_id:
        payload["message_id"] = edit_message_id
        res = tg_post("editMessageText", payload)
        if isinstance(res, dict) and res.get("ok"):
            return
    tg_post("sendMessage", payload)


def send_options_menu(chat_id: int, edit_message_id: int = None, extra_prefix: str = ""):
    cfg = get_user_cfg(chat_id)
    bio_lbl = re.sub(r"\[[^\]]*\]", "", cfg["bio"]).strip() if cfg["bio"] else "Auto Stylish REX Bio"
    txt = (
        (f"{extra_prefix}\n\n" if extra_prefix else "")
        + "<b>⚙️ GENERATOR OPTIONS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Server:</b> <code>{cfg['region']}</code>\n"
        f"• <b>Prefix:</b> <code>{cfg['prefix']}</code>\n"
        f"• <b>Bio:</b> <code>{bio_lbl}</code>\n"
        f"• <b>Count:</b> <code>{cfg['count']}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "• নাম বদলাতে: <code>/setname YOUR_PREFIX</code>\n"
        "• বায়ো বদলাতে: <code>/setbio YOUR_BIO</code> বা <code>/setbio AUTO</code>\n"
        "• সংখ্যা বদলাতে: <code>/setcount 1-20</code>"
    )
    payload = {
        "chat_id": chat_id,
        "text": txt,
        "parse_mode": "HTML",
        "reply_markup": options_keyboard(cfg),
    }
    if edit_message_id:
        payload["message_id"] = edit_message_id
        res = tg_post("editMessageText", payload)
        if isinstance(res, dict) and res.get("ok"):
            return
    tg_post("sendMessage", payload)


def send_admin_panel(chat_id: int, edit_message_id: int = None):
    if not is_admin(chat_id):
        tg_post("sendMessage", {"chat_id": chat_id, "text": "⛔ শুধুমাত্র অ্যাডমিন এই প্যানেল ব্যবহার করতে পারবেন।"})
        return
    with _DATA_LOCK:
        st = _load_state()
    user_cnt = len(st.get("users", {}))
    ch_cnt = len(st.get("channels", []))
    tot_gen = st.get("total_generated", 0)
    with _JOB_LOCK:
        active_cnt = sum(1 for ev in _ACTIVE_JOBS.values() if not ev.is_set())

    txt = (
        "<b>👑 REX ADMIN CONTROL PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Total Users:</b> <code>{user_cnt}</code>\n"
        f"• <b>Active Jobs Now:</b> <code>{active_cnt}</code>\n"
        f"• <b>Total Accounts Gen:</b> <code>{tot_gen}</code>\n"
        f"• <b>Force Join Channels:</b> <code>{ch_cnt}/4</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "যেকোনো সময় ৪টি চ্যানেল সেট/চেঞ্জ করতে <b>Set 4 Channels</b> বাটনে চাপুন।"
    )
    payload = {
        "chat_id": chat_id,
        "text": txt,
        "parse_mode": "HTML",
        "reply_markup": admin_keyboard(),
    }
    if edit_message_id:
        payload["message_id"] = edit_message_id
        res = tg_post("editMessageText", payload)
        if isinstance(res, dict) and res.get("ok"):
            return
    tg_post("sendMessage", payload)


def send_users_list(chat_id: int, edit_message_id: int = None):
    if not is_admin(chat_id):
        return
    with _DATA_LOCK:
        st = _load_state()
    users = list(st.get("users", {}).values())
    lines = ["<b>👥 REGISTERED USERS LIST</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    if not users:
        lines.append("কোনো ইউজার পাওয়া যায়নি।")
    else:
        for i, u in enumerate(users[-40:], start=1):
            lines.append(f"{i}. <b>{u.get('name', 'User')}</b> ({u.get('username', 'N/A')}) — <code>{u.get('id')}</code>")
    lines.append(f"\n<b>Total Users:</b> <code>{len(users)}</code>")

    payload = {
        "chat_id": chat_id,
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "reply_markup": back_to_admin_keyboard(),
    }
    if edit_message_id:
        payload["message_id"] = edit_message_id
        res = tg_post("editMessageText", payload)
        if isinstance(res, dict) and res.get("ok"):
            return
    tg_post("sendMessage", payload)


def send_live_stats(chat_id: int, edit_message_id: int = None):
    if not is_admin(chat_id):
        return
    with _DATA_LOCK:
        st = _load_state()
    user_cnt = len(st.get("users", {}))
    tot_gen = st.get("total_generated", 0)
    channels = st.get("channels", [])
    with _JOB_LOCK:
        running_ids = [str(cid) for cid, ev in _ACTIVE_JOBS.items() if not ev.is_set()]

    ch_lines = []
    if not channels:
        ch_lines.append("• কোনো চ্যানেল সেট করা নেই")
    else:
        for idx, ch in enumerate(channels, start=1):
            ch_lines.append(f"• Ch{idx}: <code>{ch.get('chat_id')}</code> ({ch.get('title')})")

    txt = (
        "<b>📊 LIVE BOT & GENERATOR STATS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Total Users:</b> <code>{user_cnt}</code>\n"
        f"• <b>Currently Generating:</b> <code>{len(running_ids)}</code> user(s)\n"
        f"• <b>Active Chat IDs:</b> <code>{', '.join(running_ids) if running_ids else 'None'}</code>\n"
        f"• <b>Total Generated IDs:</b> <code>{tot_gen}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Configured Channels:</b>\n" + "\n".join(ch_lines)
    )
    payload = {
        "chat_id": chat_id,
        "text": txt,
        "parse_mode": "HTML",
        "reply_markup": back_to_admin_keyboard(),
    }
    if edit_message_id:
        payload["message_id"] = edit_message_id
        res = tg_post("editMessageText", payload)
        if isinstance(res, dict) and res.get("ok"):
            return
    tg_post("sendMessage", payload)


def send_output_files(chat_id: int, region: str):
    reg_low = str(region or "bd").lower()
    paths = [
        os.path.join(OUTPUT_FOLDER, "account_uid_pass.txt"),
        os.path.join(OUTPUT_FOLDER, f"gen_active_{reg_low}.txt"),
    ]
    sent_any = False
    for fp in paths:
        if os.path.exists(fp) and os.path.getsize(fp) > 0:
            try:
                with open(fp, "rb") as f:
                    res = tg_post(
                        "sendDocument",
                        payload={"chat_id": chat_id, "caption": f"📄 <code>{os.path.basename(fp)}</code>", "parse_mode": "HTML"},
                        files={"document": (os.path.basename(fp), f)},
                    )
                    if isinstance(res, dict) and res.get("ok"):
                        sent_any = True
            except Exception:
                pass
    if not sent_any:
        tg_post("sendMessage", {"chat_id": chat_id, "text": "ℹ️ এখনো কোনো সেভ করা ফাইল নেই। আগে জেনারেটর চালান।"})


# ==================== BROADCAST ENGINE ====================
def _broadcast_message_worker(admin_chat_id: int, source_chat_id: int, message_id: int):
    with _DATA_LOCK:
        st = _load_state()
    user_ids = [int(k) for k in st.get("users", {}).keys() if str(k).lstrip("-").isdigit()]
    sent = 0
    failed = 0
    for uid in user_ids:
        res = tg_post("copyMessage", {"chat_id": uid, "from_chat_id": source_chat_id, "message_id": message_id})
        if isinstance(res, dict) and res.get("ok"):
            sent += 1
        else:
            failed += 1
        time.sleep(0.04)

    tg_post(
        "sendMessage",
        {
            "chat_id": admin_chat_id,
            "text": f"📣 <b>Broadcast Complete!</b>\n• Sent: <code>{sent}</code>\n• Failed: <code>{failed}</code>",
            "parse_mode": "HTML",
            "reply_markup": admin_keyboard(),
        },
    )


def _parse_channels_input(raw_text: str) -> list:
    """
    Supports up to 4 channels separated by newline or |
    Examples per line:
      @mychannel https://t.me/mychannel Channel Title
      @mychannel
      https://t.me/mychannel
    """
    chunks = []
    for line in raw_text.splitlines():
        for part in line.split("|"):
            p = part.strip()
            if p:
                chunks.append(p)

    parsed = []
    for idx, item in enumerate(chunks[:4], start=1):
        tokens = item.split()
        chat_id_val = ""
        url_val = ""
        title_parts = []
        for tok in tokens:
            if tok.startswith("http://") or tok.startswith("https://"):
                if not url_val:
                    url_val = tok
            elif not chat_id_val and (tok.startswith("@") or tok.lstrip("-").isdigit()):
                chat_id_val = tok
            else:
                title_parts.append(tok)

        if not chat_id_val and url_val:
            chat_id_val = _normalize_channel_target(url_val)
        if chat_id_val and not chat_id_val.startswith("@") and not chat_id_val.lstrip("-").isdigit():
            chat_id_val = _normalize_channel_target(chat_id_val)
        if not url_val and chat_id_val.startswith("@"):
            url_val = f"https://t.me/{chat_id_val.lstrip('@')}"
        if not url_val:
            url_val = "https://t.me/"

        title = " ".join(title_parts).strip() or (chat_id_val if chat_id_val.startswith("@") else f"Channel {idx}")
        if chat_id_val:
            parsed.append({"chat_id": chat_id_val, "url": url_val, "title": title})
    return parsed


# ==================== GENERATION JOB ====================
def _run_generation_job(chat_id: int):
    joined, missing = check_user_joined_channels(chat_id)
    if not joined:
        send_force_join_prompt(chat_id, missing)
        return

    with _JOB_LOCK:
        if chat_id in _ACTIVE_JOBS and not _ACTIVE_JOBS[chat_id].is_set():
            tg_post("sendMessage", {"chat_id": chat_id, "text": "⚠️ ইতিমধ্যে একটি জব চলছে। আগে Stop চাপুন।"})
            return
        stop_ev = threading.Event()
        _ACTIVE_JOBS[chat_id] = stop_ev

    cfg = get_user_cfg(chat_id)
    region = cfg["region"]
    prefix = cfg["prefix"]
    bio = cfg["bio"]
    count = max(1, min(20, int(cfg["count"])))

    tg_post(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"🚀 <b>Generating Started</b>\n• Server: <code>{region}</code> | Prefix: <code>{prefix}</code> | Target: <code>{count}</code>",
            "parse_mode": "HTML",
        },
    )

    t0_all = time.monotonic()
    vc = check_version(region)
    created = 0
    done_lock = threading.Lock()
    target_stop = threading.Event()

    def _worker():
        nonlocal created
        while not stop_ev.is_set() and not target_stop.is_set():
            t0 = time.monotonic()
            res = create_one_fast(region=region, custom_prefix=prefix, custom_bio=bio, vc=vc)
            if isinstance(res, dict):
                with done_lock:
                    if created >= count:
                        target_stop.set()
                        return
                    created += 1
                    idx = created
                    if created >= count:
                        target_stop.set()
                save_account(res, region)
                inc_generated_stat(1)
                dt = time.monotonic() - t0
                rare_tag = " ★ RARE" if is_rare_account(res) else ""
                clean_bio = re.sub(r"\[[^\]]*\]", "", res["bio"]).strip()
                card = (
                    f"<b>✅ GEN+ACTIVE #{idx}/{count}{rare_tag}</b>\n"
                    f"• <b>Name:</b> <code>{res['nickname']}</code>\n"
                    f"• <b>Game UID:</b> <code>{res['game_uid']}</code>\n"
                    f"• <b>UID:</b> <code>{res['login_uid']}</code>\n"
                    f"• <b>Password:</b> <code>{res['password']}</code>\n"
                    f"• <b>Bio:</b> <code>{clean_bio}</code>\n"
                    f"• <b>Server:</b> <code>{res['server']}</code> ({dt:.2f}s)"
                )
                tg_post("sendMessage", {"chat_id": chat_id, "text": card, "parse_mode": "HTML"})
            else:
                time.sleep(0.05)

    workers = min(8, count)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_worker) for _ in range(workers)]
            for f in concurrent.futures.as_completed(futs):
                try:
                    f.result()
                except Exception:
                    pass
    finally:
        with _JOB_LOCK:
            _ACTIVE_JOBS.pop(chat_id, None)

    elapsed = time.monotonic() - t0_all
    tg_post(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"🏁 <b>Finished:</b> <code>{created}/{count}</code> in <code>{elapsed:.2f}s</code>.",
            "parse_mode": "HTML",
            "reply_markup": home_keyboard(chat_id),
        },
    )
    if created > 0:
        send_output_files(chat_id, region)


# ==================== MESSAGE & CALLBACK HANDLERS ====================
def handle_message(msg: dict):
    chat_id = msg["chat"]["id"]
    user_obj = msg.get("from") or {}
    user_id = int(user_obj.get("id") or chat_id)
    register_user(user_obj)

    # Pending admin actions (set_channels or broadcast)
    if is_admin(user_id) and user_id in _PENDING_INPUT:
        mode = _PENDING_INPUT.pop(user_id)
        if mode == "set_channels":
            raw_txt = (msg.get("text") or "").strip()
            ch_parsed = _parse_channels_input(raw_txt)
            set_channels(ch_parsed)
            tg_post(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"✅ <b>{len(ch_parsed)}/4</b> Force-Join চ্যানেল সেট/আপডেট করা হয়েছে!",
                    "parse_mode": "HTML",
                    "reply_markup": admin_keyboard(),
                },
            )
            return
        elif mode == "broadcast":
            tg_post("sendMessage", {"chat_id": chat_id, "text": "📣 ব্রডকাস্ট পাঠানো শুরু হচ্ছে..."})
            threading.Thread(
                target=_broadcast_message_worker,
                args=(chat_id, chat_id, msg["message_id"]),
                daemon=True,
            ).start()
            return

    txt = (msg.get("text") or "").strip()
    if not txt:
        send_home_menu(chat_id)
        return

    parts = txt.split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/menu", "/home"):
        send_home_menu(chat_id)
    elif cmd == "/admin":
        send_admin_panel(chat_id)
    elif cmd == "/setname":
        if not arg:
            tg_post("sendMessage", {"chat_id": chat_id, "text": "ব্যবহার: <code>/setname REX</code>", "parse_mode": "HTML"})
            return
        update_user_cfg(chat_id, prefix=arg[:10])
        send_options_menu(chat_id, extra_prefix=f"✅ Prefix সেট হয়েছে: <code>{arg[:10]}</code>")
    elif cmd == "/setbio":
        if not arg or arg.upper() == "AUTO":
            update_user_cfg(chat_id, bio="")
            send_options_menu(chat_id, extra_prefix="✅ Bio রিভার্ট হয়ে <b>Auto Bio</b> সেট হয়েছে।")
        else:
            update_user_cfg(chat_id, bio=arg)
            send_options_menu(chat_id, extra_prefix=f"✅ Bio সেট হয়েছে: <code>{arg}</code>")
    elif cmd == "/setcount":
        if arg.isdigit() and 1 <= int(arg) <= 20:
            c = int(arg)
            update_user_cfg(chat_id, count=c)
            send_options_menu(chat_id, extra_prefix=f"✅ Count সেট হয়েছে: <code>{c}</code>")
        else:
            tg_post("sendMessage", {"chat_id": chat_id, "text": "ব্যবহার: <code>/setcount 5</code> (১–২০)", "parse_mode": "HTML"})
    elif cmd == "/revert":
        revert_user_cfg(chat_id)
        send_home_menu(chat_id, extra_prefix="↩️ সব সেটিংস ডিফল্টে <b>Revert</b> করা হয়েছে!")
    elif cmd == "/run":
        threading.Thread(target=_run_generation_job, args=(chat_id,), daemon=True).start()
    elif cmd == "/stop":
        with _JOB_LOCK:
            ev = _ACTIVE_JOBS.get(chat_id)
            if ev:
                ev.set()
        tg_post("sendMessage", {"chat_id": chat_id, "text": "🛑 Stop সিগন্যাল পাঠানো হয়েছে।"})
    else:
        send_home_menu(chat_id)


def handle_callback(cq: dict):
    cq_id = cq.get("id")
    data = cq.get("data", "")
    user_obj = cq.get("from") or {}
    user_id = int(user_obj.get("id") or 0)
    register_user(user_obj)

    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")
    if not chat_id:
        return

    tg_post("answerCallbackQuery", {"callback_query_id": cq_id})

    if data == "back_home":
        send_home_menu(chat_id, edit_message_id=msg_id)
    elif data == "menu_options":
        send_options_menu(chat_id, edit_message_id=msg_id)
    elif data == "set_reg_BD":
        update_user_cfg(chat_id, region="BD")
        send_options_menu(chat_id, edit_message_id=msg_id)
    elif data == "set_reg_IND":
        update_user_cfg(chat_id, region="IND")
        send_options_menu(chat_id, edit_message_id=msg_id)
    elif data.startswith("set_cnt_"):
        try:
            c = int(data.split("_")[-1])
            update_user_cfg(chat_id, count=c)
        except Exception:
            pass
        send_options_menu(chat_id, edit_message_id=msg_id)
    elif data == "hint_name":
        tg_post("sendMessage", {"chat_id": chat_id, "text": "✏️ নাম বদলাতে লিখুন: <code>/setname REX</code>", "parse_mode": "HTML"})
    elif data == "hint_bio":
        tg_post("sendMessage", {"chat_id": chat_id, "text": "💬 বায়ো বদলাতে লিখুন: <code>/setbio [b][c][ff0033]REX VIP</code> অথবা <code>/setbio AUTO</code>", "parse_mode": "HTML"})
    elif data == "revert_cfg":
        revert_user_cfg(chat_id)
        send_home_menu(chat_id, edit_message_id=msg_id, extra_prefix="↩️ সব সেটিংস ডিফল্টে <b>Revert</b> করা হয়েছে!")
    elif data == "verify_join":
        joined, missing = check_user_joined_channels(user_id)
        if joined:
            send_home_menu(chat_id, edit_message_id=msg_id, extra_prefix="✅ <b>ভেরিফাই সফল!</b> এখন জেনারেটর চালাতে পারবেন।")
        else:
            send_force_join_prompt(chat_id, missing)
    elif data == "run_gen":
        threading.Thread(target=_run_generation_job, args=(chat_id,), daemon=True).start()
    elif data == "stop_gen":
        with _JOB_LOCK:
            ev = _ACTIVE_JOBS.get(chat_id)
            if ev:
                ev.set()
        tg_post("sendMessage", {"chat_id": chat_id, "text": "🛑 জব বন্ধ করা হচ্ছে..."})
    elif data == "send_files":
        joined, missing = check_user_joined_channels(user_id)
        if not joined:
            send_force_join_prompt(chat_id, missing)
            return
        cfg = get_user_cfg(chat_id)
        send_output_files(chat_id, cfg["region"])

    # ---- ADMIN CALLBACKS ----
    elif data == "admin_panel":
        send_admin_panel(chat_id, edit_message_id=msg_id)
    elif data == "adm_users":
        send_users_list(chat_id, edit_message_id=msg_id)
    elif data == "adm_stats":
        send_live_stats(chat_id, edit_message_id=msg_id)
    elif data == "adm_set_ch":
        if not is_admin(user_id):
            return
        _PENDING_INPUT[user_id] = "set_channels"
        guide = (
            "<b>📢 SET UP TO 4 FORCE-JOIN CHANNELS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "প্রতি লাইনে ১টি করে সর্বোচ্চ ৪টি চ্যানেলের তথ্য পাঠান:\n"
            "<code>@channel1 https://t.me/channel1 Main Channel</code>\n"
            "<code>@channel2 https://t.me/channel2 Backup</code>\n"
            "<code>@channel3 https://t.me/channel3 Group</code>\n"
            "<code>@channel4 https://t.me/channel4 Updates</code>\n\n"
            "<i>নোট: বটকে ওই চ্যানেলগুলোর Admin করতে ভুলবেন না, নাহলে জয়েন চেক কাজ করবে না।</i>"
        )
        tg_post("sendMessage", {"chat_id": chat_id, "text": guide, "parse_mode": "HTML", "reply_markup": back_to_admin_keyboard()})
    elif data == "adm_clear_ch":
        if not is_admin(user_id):
            return
        set_channels([])
        send_admin_panel(chat_id, edit_message_id=msg_id)
    elif data == "adm_broadcast":
        if not is_admin(user_id):
            return
        _PENDING_INPUT[user_id] = "broadcast"
        tg_post(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "📣 যেকোনো মেসেজ, ছবি, ভিডিও বা ফাইল পাঠান—আমি সেটি সব ইউজারের কাছে ব্রডকাস্ট করে দেবো।",
                "parse_mode": "HTML",
                "reply_markup": back_to_admin_keyboard(),
            },
        )


def run_telegram_bot():
    if not BOT_TOKEN:
        raise RuntimeError("TG_BOT_TOKEN environment variable সেট করা নেই!")

    ensure_output_dir()
    start_proxy_harvester()
    offset = None

    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset
            r = requests.get(f"{API_BASE}/getUpdates", params=params, timeout=30)
            if r.status_code != 200:
                time.sleep(2)
                continue
            res = r.json()
            if not res.get("ok"):
                time.sleep(2)
                continue

            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                if "message" in upd:
                    handle_message(upd["message"])
                elif "callback_query" in upd:
                    handle_callback(upd["callback_query"])
        except KeyboardInterrupt:
            break
        except Exception:
            time.sleep(2)


if __name__ == "__main__":
    run_telegram_bot()