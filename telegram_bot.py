import concurrent.futures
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

BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "9258224251:AAE00hqqWWhoZBtICxLfN_NVLDzf60qB0NI").strip()
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
CONFIG_FILE = os.path.join(OUTPUT_FOLDER, "tg_user_configs.json")

DEFAULT_CFG = {
    "region": "BD",
    "prefix": "REX",
    "bio": "",  # "" means random from DEFAULT_BIO_LIST
    "count": 1,
}

_CFG_LOCK = threading.Lock()
_ACTIVE_JOBS = {}  # chat_id -> threading.Event (stop flag)
_JOB_LOCK = threading.Lock()


def _load_all_cfgs() -> dict:
    ensure_output_dir()
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_all_cfgs(data: dict):
    ensure_output_dir()
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def get_user_cfg(chat_id: int) -> dict:
    key = str(chat_id)
    with _CFG_LOCK:
        all_c = _load_all_cfgs()
        if key not in all_c:
            all_c[key] = dict(DEFAULT_CFG)
            _save_all_cfgs(all_c)
        merged = dict(DEFAULT_CFG)
        merged.update(all_c[key])
        return merged


def update_user_cfg(chat_id: int, **kwargs) -> dict:
    key = str(chat_id)
    with _CFG_LOCK:
        all_c = _load_all_cfgs()
        cur = dict(DEFAULT_CFG)
        cur.update(all_c.get(key, {}))
        cur.update(kwargs)
        all_c[key] = cur
        _save_all_cfgs(all_c)
        return cur


def revert_user_cfg(chat_id: int) -> dict:
    return update_user_cfg(chat_id, **DEFAULT_CFG)


def tg_post(method: str, payload: dict = None, files: dict = None):
    try:
        if files:
            r = requests.post(f"{API_BASE}/{method}", data=payload or {}, files=files, timeout=20)
        else:
            r = requests.post(f"{API_BASE}/{method}", json=payload or {}, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def main_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "🌍 Server: BD", "callback_data": "set_reg_BD"},
                {"text": "🌍 Server: IND", "callback_data": "set_reg_IND"},
            ],
            [
                {"text": "🔢 Count: 1", "callback_data": "set_cnt_1"},
                {"text": "🔢 Count: 4", "callback_data": "set_cnt_4"},
                {"text": "🔢 Count: 10", "callback_data": "set_cnt_10"},
            ],
            [
                {"text": "🚀 Run Generator", "callback_data": "run_gen"},
                {"text": "🛑 Stop", "callback_data": "stop_gen"},
            ],
            [
                {"text": "↩️ Revert Defaults", "callback_data": "revert_cfg"},
                {"text": "📁 Get Files", "callback_data": "send_files"},
            ],
        ]
    }


def format_status_text(chat_id: int) -> str:
    cfg = get_user_cfg(chat_id)
    bio_lbl = re.sub(r"\[[^\]]*\]", "", cfg["bio"]).strip() if cfg["bio"] else "Auto Stylish REX Bio"
    return (
        "<b>⚡ REX TELEGRAM ACCOUNT BOT</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Server:</b> <code>{cfg['region']}</code>\n"
        f"• <b>Name Prefix:</b> <code>{cfg['prefix']}</code>\n"
        f"• <b>Auto Bio:</b> <code>{bio_lbl}</code>\n"
        f"• <b>Count:</b> <code>{cfg['count']}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Commands:</b>\n"
        "• <code>/setname REX</code> — নাম প্রিফিক্স সেট\n"
        "• <code>/setbio [b][c][ff0033]REX VIP</code> — বায়ো সেট (বা <code>/setbio AUTO</code>)\n"
        "• <code>/setcount 4</code> — অ্যাকাউন্ট সংখ্যা (১–২০)\n"
        "• <code>/revert</code> — সব সেটিংস ডিফল্টে রিভার্ট\n"
        "• <code>/run</code> — জেনারেটর চালু"
    )


def send_menu(chat_id: int, text: str = None):
    tg_post(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text or format_status_text(chat_id),
            "parse_mode": "HTML",
            "reply_markup": main_keyboard(),
        },
    )


def send_output_files(chat_id: int, region: str):
    reg_low = str(region or "bd").lower()
    paths = [
        os.path.join(OUTPUT_FOLDER, "account_uid_pass.txt"),
        os.path.join(OUTPUT_FOLDER, f"gen_active_{reg_low}.txt"),
    ]
    for fp in paths:
        if os.path.exists(fp) and os.path.getsize(fp) > 0:
            try:
                with open(fp, "rb") as f:
                    tg_post(
                        "sendDocument",
                        payload={"chat_id": chat_id, "caption": f"📄 <code>{os.path.basename(fp)}</code>", "parse_mode": "HTML"},
                        files={"document": (os.path.basename(fp), f)},
                    )
            except Exception:
                pass


def _run_generation_job(chat_id: int):
    with _JOB_LOCK:
        if chat_id in _ACTIVE_JOBS and not _ACTIVE_JOBS[chat_id].is_set():
            tg_post("sendMessage", {"chat_id": chat_id, "text": "⚠️ ইতিমধ্যে একটি জব চলছে। আগে /stop বা Stop চাপুন।"})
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
            "text": f"🚀 <b>Started</b> | Server: <code>{region}</code> | Prefix: <code>{prefix}</code> | Target: <code>{count}</code>",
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
            "text": f"🏁 <b>Completed:</b> <code>{created}/{count}</code> in <code>{elapsed:.2f}s</code>.",
            "parse_mode": "HTML",
            "reply_markup": main_keyboard(),
        },
    )
    if created > 0:
        send_output_files(chat_id, region)


def handle_text_command(chat_id: int, text: str):
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/menu", "/status"):
        send_menu(chat_id)
    elif cmd == "/setname":
        if not arg:
            tg_post("sendMessage", {"chat_id": chat_id, "text": "ব্যবহার: <code>/setname REX</code>", "parse_mode": "HTML"})
            return
        update_user_cfg(chat_id, prefix=arg[:10])
        send_menu(chat_id, f"✅ Name Prefix সেট হয়েছে: <code>{arg[:10]}</code>\n\n" + format_status_text(chat_id))
    elif cmd == "/setbio":
        if not arg or arg.upper() == "AUTO":
            update_user_cfg(chat_id, bio="")
            send_menu(chat_id, "✅ Bio রিভার্ট হয়ে <b>Auto Stylish Bio</b> সেট হয়েছে।\n\n" + format_status_text(chat_id))
        else:
            update_user_cfg(chat_id, bio=arg)
            send_menu(chat_id, f"✅ Custom Bio সেট হয়েছে:\n<code>{arg}</code>\n\n" + format_status_text(chat_id))
    elif cmd == "/setcount":
        if arg.isdigit() and 1 <= int(arg) <= 20:
            c = int(arg)
            update_user_cfg(chat_id, count=c)
            send_menu(chat_id, f"✅ Count সেট হয়েছে: <code>{c}</code>\n\n" + format_status_text(chat_id))
        else:
            tg_post("sendMessage", {"chat_id": chat_id, "text": "ব্যবহার: <code>/setcount 4</code> (১ থেকে ২০ এর মধ্যে)", "parse_mode": "HTML"})
    elif cmd == "/revert":
        revert_user_cfg(chat_id)
        send_menu(chat_id, "↩️ সব সেটিংস ডিফল্টে <b>Revert</b> করা হয়েছে!\n\n" + format_status_text(chat_id))
    elif cmd == "/run":
        threading.Thread(target=_run_generation_job, args=(chat_id,), daemon=True).start()
    elif cmd == "/stop":
        with _JOB_LOCK:
            ev = _ACTIVE_JOBS.get(chat_id)
            if ev:
                ev.set()
        tg_post("sendMessage", {"chat_id": chat_id, "text": "🛑 Stop সিগন্যাল পাঠানো হয়েছে।"})
    elif cmd == "/files":
        cfg = get_user_cfg(chat_id)
        send_output_files(chat_id, cfg["region"])
    else:
        send_menu(chat_id)


def handle_callback(cq: dict):
    cq_id = cq.get("id")
    data = cq.get("data", "")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return

    tg_post("answerCallbackQuery", {"callback_query_id": cq_id})

    if data == "set_reg_BD":
        update_user_cfg(chat_id, region="BD")
        send_menu(chat_id)
    elif data == "set_reg_IND":
        update_user_cfg(chat_id, region="IND")
        send_menu(chat_id)
    elif data.startswith("set_cnt_"):
        try:
            c = int(data.split("_")[-1])
            update_user_cfg(chat_id, count=c)
        except Exception:
            pass
        send_menu(chat_id)
    elif data == "revert_cfg":
        revert_user_cfg(chat_id)
        send_menu(chat_id, "↩️ সব সেটিংস ডিফল্টে <b>Revert</b> করা হয়েছে!\n\n" + format_status_text(chat_id))
    elif data == "run_gen":
        threading.Thread(target=_run_generation_job, args=(chat_id,), daemon=True).start()
    elif data == "stop_gen":
        with _JOB_LOCK:
            ev = _ACTIVE_JOBS.get(chat_id)
            if ev:
                ev.set()
        tg_post("sendMessage", {"chat_id": chat_id, "text": "🛑 জব বন্ধ করা হচ্ছে..."})
    elif data == "send_files":
        cfg = get_user_cfg(chat_id)
        send_output_files(chat_id, cfg["region"])


def run_telegram_bot():
    if not BOT_TOKEN or BOT_TOKEN == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("আগে TG_BOT_TOKEN সেট করুন (env বা BOT_TOKEN ভেরিয়েবলে)।")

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
                    m = upd["message"]
                    cid = m["chat"]["id"]
                    txt = m.get("text") or ""
                    if txt:
                        handle_text_command(cid, txt)
                elif "callback_query" in upd:
                    handle_callback(upd["callback_query"])
        except KeyboardInterrupt:
            break
        except Exception:
            time.sleep(2)

from http.server import BaseHTTPRequestHandler, HTTPServer

def _start_keepalive_server():
    port = int(os.environ.get("PORT", "10000"))

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            return

    server = HTTPServer(("0.0.0.0", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


if __name__ == "__main__":
    run_telegram_bot()
