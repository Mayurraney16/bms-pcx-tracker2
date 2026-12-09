#!/usr/bin/env python3
"""
BookMyShow Ticket Watcher — Prasads Multiplex, Hyderabad
--------------------------------------------------------
Monitors Avengers: Doomsday (English) across Dec 17–24, 2026 on BookMyShow.

Key fixes in this version:
  1. Per-showtime/screen tracking (alerted_shows.json) so standard or
     MS-Infinity Vision 3D shows NEVER mute a later PCX Screen 6 opening.
  2. Dual fetch engine: fast curl_cffi TLS impersonation with automatic
     Playwright Chromium fallback if BookMyShow returns a Cloudflare 403.
  3. Loud WARNING logs on HTTP 403 / Cloudflare blocks (no silent failures).
  4. Zero hardcoded secrets — reads Telegram/WhatsApp/SMS keys from
     environment variables (GitHub Secrets) or a local untracked config.json.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

# ==============================================================================
# CONFIGURATION (Env vars / GitHub Secrets take priority over local config.json)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
STATE_FILE = BASE_DIR / "alerted_shows.json"


def load_local_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


FILE_CONFIG = load_local_config()


def cfg(env_key: str, json_key: str, default: str = "") -> str:
    val = os.getenv(env_key)
    if val is not None and val.strip() != "":
        return val.strip()
    raw = FILE_CONFIG.get(json_key, default)
    return str(raw).strip() if raw is not None else default


# Alert channel: "telegram", "callmebot", "twilio_sms", "twilio_whatsapp", "ntfy", "console_only"
ALERT_MODE = cfg("BMS_ALERT_MODE", "alert_mode", "telegram").lower()

# Credentials — NEVER hardcode tokens here if pushing to a public GitHub repo
TELEGRAM_BOT_TOKEN = cfg("TELEGRAM_BOT_TOKEN", "telegram_bot_token")
TELEGRAM_CHAT_ID = cfg("TELEGRAM_CHAT_ID", "telegram_chat_id")
CALLMEBOT_PHONE = cfg("CALLMEBOT_PHONE", "callmebot_phone")
CALLMEBOT_API_KEY = cfg("CALLMEBOT_API_KEY", "callmebot_api_key")
NTFY_TOPIC = cfg("NTFY_TOPIC", "ntfy_topic")
TWILIO_ACCOUNT_SID = cfg("TWILIO_ACCOUNT_SID", "twilio_account_sid")
TWILIO_AUTH_TOKEN = cfg("TWILIO_AUTH_TOKEN", "twilio_auth_token")
TWILIO_FROM = cfg("TWILIO_FROM", "twilio_from")
TWILIO_TO = cfg("TWILIO_TO", "twilio_to")

# Target movie, venue, language, and screens
VENUE_CODE = cfg("BMS_VENUE_CODE", "venue_code", "PRHN")
MOVIE_KEYWORDS = ["avengers: doomsday", "avengers doomsday", "doomsday"]
LANGUAGE_KEYWORD = cfg("BMS_LANGUAGE", "language", "english").lower()
SCREEN_KEYWORDS = [
    "pcx screen",
    "pcx hdr",
    "pcx",
    "infinity vision 3d",
    "ms infinity vision",
    "screen 6",
    "screen-6",
    "scr 6",
]

# True = skip 2D / standard screens (alert for PCX Screen 6, PCX HDR, Infinity Vision 3D only)
PCX_ONLY = cfg("BMS_PCX_ONLY", "pcx_only", "true").lower() == "true"

DEFAULT_DATES = [
    ("20261218", "Fri, 18 Dec 2026"),
    ("20261219", "Sat, 19 Dec 2026"),
    ("20261220", "Sun, 20 Dec 2026"),
    ("20261221", "Mon, 21 Dec 2026"),
    ("20261222", "Tue, 22 Dec 2026"),
    ("20261223", "Wed, 23 Dec 2026"),
    ("20261224", "Thu, 24 Dec 2026"),
    ("20261217", "Thu, 17 Dec 2026"),
]

_EVENING_WINDOW = (15 * 60 + 45, 19 * 60 + 15)    # ~3:45 PM - 7:15 PM (near 5:15 PM)
_LATENIGHT_WINDOW = (21 * 60 + 45, 23 * 60 + 59)  # ~9:45 PM - 11:59 PM (near 11:35 PM)

# Priority VIP target slots for Screen 6 PCX (broad nearby evening & late-night windows for Dune release shifts)
VIP_TARGET_WINDOWS: Dict[str, List[Tuple[int, int]]] = {
    "20261218": [_LATENIGHT_WINDOW],
    "20261219": [_EVENING_WINDOW, _LATENIGHT_WINDOW],
    "20261220": [_EVENING_WINDOW],
    "20261221": [_EVENING_WINDOW, _LATENIGHT_WINDOW],
    "20261222": [_EVENING_WINDOW, _LATENIGHT_WINDOW],
    "20261223": [_EVENING_WINDOW, _LATENIGHT_WINDOW],
    "20261224": [_EVENING_WINDOW, _LATENIGHT_WINDOW],
}


def load_target_dates() -> List[Tuple[str, str]]:
    raw_dates = FILE_CONFIG.get("target_dates")
    if isinstance(raw_dates, list) and raw_dates:
        parsed = []
        for code in raw_dates:
            code_str = str(code).strip()
            try:
                dt = datetime.strptime(code_str, "%Y%m%d")
                parsed.append((code_str, dt.strftime("%a, %d %b %Y")))
            except ValueError:
                continue
        if parsed:
            return parsed
    return DEFAULT_DATES


TARGET_DATES = load_target_dates()

PRASADS_BASE_URL = (
    "https://in.bookmyshow.com/cinemas/hyderabad/"
    f"prasads-multiplex-hyderabad/buytickets/{VENUE_CODE}/{{date}}"
)

CHECK_INTERVAL_SECONDS = int(cfg("BMS_CHECK_INTERVAL", "polling_interval_seconds", "10"))
OFFLINE_RETRY_SECONDS = 30
HEADLESS = cfg("BMS_HEADLESS", "headless", "true").lower() != "false"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("pcx_ticket_bot")

TIME_PATTERN = re.compile(r"\b(?:0?[1-9]|1[0-2]):[0-5]\d\s?(?:AM|PM)\b", re.IGNORECASE)


# ==============================================================================
# NETWORK & PER-SHOWTIME STATE HELPERS
# ==============================================================================

def has_internet_connection(timeout: float = 5.0) -> bool:
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 443)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def parse_alerted_shows_json(raw_text: str) -> Set[str]:
    try:
        data = json.loads(raw_text)
        return set(data.get("alerted_shows", []))
    except Exception:
        return set()


def load_alerted_shows() -> Set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        return parse_alerted_shows_json(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return set()


def save_alerted_shows(shows: Set[str]) -> None:
    try:
        STATE_FILE.write_text(
            json.dumps({"alerted_shows": sorted(shows)}, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("Could not save state file %s: %s", STATE_FILE, exc)


def format_show_time(raw_time: str) -> str:
    """Format raw time strings like '202612170800' into '08:00 AM'."""
    raw = raw_time.strip()
    if len(raw) == 12 and raw.isdigit():
        try:
            hh = int(raw[8:10])
            mm = int(raw[10:12])
            period = "AM" if hh < 12 else "PM"
            hh_12 = hh if 1 <= hh <= 12 else (hh - 12 if hh > 12 else 12)
            return f"{hh_12:02d}:{mm:02d} {period}"
        except Exception:
            pass
    return raw.upper()


def parse_minutes_of_day(raw_time: str) -> Optional[int]:
    """Convert '202612191715' or '05:15 PM' into minutes since midnight."""
    formatted = format_show_time(raw_time)
    m = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", formatted.strip(), re.IGNORECASE)
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2))
    period = m.group(3).upper()
    if period == "AM":
        hh = 0 if hh == 12 else hh
    else:
        hh = 12 if hh == 12 else hh + 12
    return hh * 60 + mm


def _kill_own_browser_subtree(root_pid: int) -> List[int]:
    """On POSIX, bottom-up SIGKILL descendant processes of root_pid to break frozen Playwright IPC."""
    if os.name != "posix":
        return []
    children_map: Dict[int, List[int]] = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == root_pid:
                continue
            try:
                stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                if rparen == -1:
                    continue
                ppid = int(stat_txt[rparen + 2 :].split()[1])
                children_map.setdefault(ppid, []).append(pid)
            except Exception:
                continue
    except Exception:
        return []

    descendants: List[int] = []
    stack = list(children_map.get(root_pid, []))
    while stack:
        cur = stack.pop()
        descendants.append(cur)
        stack.extend(children_map.get(cur, []))

    killed: List[int] = []
    for pid in reversed(descendants):
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except Exception:
            pass
    return killed


def is_vip_target_show(date_code: str, show_time: str, is_screen6: bool) -> bool:
    """Return True for priority Screen 6 PCX slots and nearby shifted times."""
    if not is_screen6:
        return False
    windows = VIP_TARGET_WINDOWS.get(date_code)
    if not windows:
        return False
    mins = parse_minutes_of_day(show_time)
    if mins is None:
        return False
    return any(lo <= mins <= hi for lo, hi in windows)


def make_show_key(
    date_code: str,
    show_time: str,
    screen_label: str,
    is_main: bool = False,
    is_screen6: bool = False,
) -> str:
    clean_time = format_show_time(show_time)
    if is_screen6:
        clean_screen = "SCREEN_6_PCX"
    elif is_main:
        clean_screen = "MAIN_SCREEN"
    else:
        clean_screen = re.sub(r"\s+", " ", screen_label.strip().upper())
    return f"{date_code}|{clean_time}|{clean_screen}"


def fetch_remote_alerted_shows() -> Optional[Set[str]]:
    """Fetch origin/main:alerted_shows.json without mutating local git history (conflict-free)."""
    try:
        import subprocess
        if not os.getenv("GITHUB_ACTIONS"):
            return None
        subprocess.run(["git", "fetch", "--quiet", "origin", "main"], check=False, timeout=15)
        res = subprocess.run(
            ["git", "show", "origin/main:alerted_shows.json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            return parse_alerted_shows_json(res.stdout)
    except Exception as exc:
        log.warning("Could not fetch remote alerted_shows.json: %s", exc)
    return None


def git_commit_and_push_state(alerted_shows: Optional[Set[str]] = None) -> None:
    """Merge local and remote alerted_shows.json cleanly and push to main (retries on race)."""
    try:
        import subprocess
        if not os.getenv("GITHUB_ACTIONS"):
            return
        local_shows: Set[str] = set(alerted_shows) if alerted_shows is not None else load_alerted_shows()
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=False)
        subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], check=False)

        for attempt in range(3):
            remote_shows = fetch_remote_alerted_shows()
            if remote_shows:
                local_shows |= remote_shows
            save_alerted_shows(local_shows)
            subprocess.run(["git", "add", "alerted_shows.json"], check=False)
            diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
            if diff.returncode == 0:
                if alerted_shows is not None:
                    alerted_shows |= local_shows
                return
            subprocess.run(["git", "commit", "-m", "chore: auto-save alerted shows [skip ci]"], check=False)
            push = subprocess.run(["git", "push", "origin", "main"], capture_output=True, text=True, check=False)
            if push.returncode == 0:
                if alerted_shows is not None:
                    alerted_shows |= local_shows
                log.info("alerted_shows.json successfully committed and pushed to GitHub.")
                return
            log.info("Git push raced with sibling worker (attempt %d/3); merging state and retrying...", attempt + 1)
            subprocess.run(["git", "reset", "--hard", "origin/main"], check=False)
    except Exception as exc:
        log.warning("Could not auto-push alerted_shows.json: %s", exc)


# ==============================================================================
# ALERTING
# ==============================================================================

def play_desktop_alert() -> None:
    try:
        if sys.platform.startswith("win"):
            import winsound  # type: ignore
            for _ in range(4):
                winsound.Beep(1200, 280)
                winsound.Beep(1800, 280)
                time.sleep(0.1)
        else:
            for _ in range(3):
                sys.stdout.write("\a")
                sys.stdout.flush()
                time.sleep(0.25)
    except Exception:
        pass


def send_telegram_alert(message: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Telegram not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": message}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                log.info("Telegram alert sent successfully.")
                return True
            log.error("Telegram returned HTTP %s", resp.status)
            return False
    except urllib.error.URLError as exc:
        log.error("Telegram network error: %s", exc)
        return False


def send_callmebot_whatsapp(message: str) -> bool:
    phone = CALLMEBOT_PHONE.replace("+", "")
    if not phone or "XXXX" in phone or not CALLMEBOT_API_KEY:
        log.error("CallMeBot not configured. Set CALLMEBOT_PHONE and CALLMEBOT_API_KEY.")
        return False
    query = urllib.parse.urlencode({"phone": phone, "text": message, "apikey": CALLMEBOT_API_KEY})
    url = f"https://api.callmebot.com/whatsapp.php?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "PCXTicketBot/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except urllib.error.URLError as exc:
        log.error("CallMeBot network error: %s", exc)
        return False


def send_ntfy_alert(message: str, click_url: str = "") -> bool:
    if not NTFY_TOPIC:
        log.error("ntfy not configured. Set NTFY_TOPIC.")
        return False
    headers = {"Title": "Prasads Ticket Alert - Avengers Doomsday", "Priority": "urgent"}
    if click_url:
        headers["Click"] = click_url
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except urllib.error.URLError as exc:
        log.error("ntfy network error: %s", exc)
        return False


def send_twilio_message(message: str, whatsapp: bool = False) -> bool:
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_FROM or not TWILIO_TO:
        log.error("Twilio not configured. Set TWILIO_* environment variables.")
        return False
    from_num = f"whatsapp:{TWILIO_FROM}" if whatsapp and not TWILIO_FROM.startswith("whatsapp:") else TWILIO_FROM
    to_num = f"whatsapp:{TWILIO_TO}" if whatsapp and not TWILIO_TO.startswith("whatsapp:") else TWILIO_TO
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    data = urllib.parse.urlencode({"From": from_num, "To": to_num, "Body": message}).encode("utf-8")
    token = base64.b64encode(f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except urllib.error.URLError as exc:
        log.error("Twilio network error: %s", exc)
        return False


def send_alert(message: str, click_url: str = "") -> bool:
    play_desktop_alert()
    print("\n" + "=" * 72, flush=True)
    print(message, flush=True)
    print("=" * 72 + "\n", flush=True)

    if ALERT_MODE == "telegram":
        return send_telegram_alert(message)
    if ALERT_MODE == "callmebot":
        return send_callmebot_whatsapp(message)
    if ALERT_MODE == "ntfy":
        return send_ntfy_alert(message, click_url)
    if ALERT_MODE == "twilio_sms":
        return send_twilio_message(message, whatsapp=False)
    if ALERT_MODE == "twilio_whatsapp":
        return send_twilio_message(message, whatsapp=True)
    if ALERT_MODE == "console_only":
        return True
    log.error("Unknown ALERT_MODE '%s'.", ALERT_MODE)
    return False


# ==============================================================================
# BOOKMYSHOW PARSING (CURL_CFFI PRIMARY + PLAYWRIGHT FALLBACK)
# ==============================================================================

STEALTH_PROFILES = [
    {"viewport": {"width": 1920, "height": 1080}},
    {"viewport": {"width": 1440, "height": 900}},
    {"viewport": {"width": 1366, "height": 768}},
]

STEALTH_INIT_SCRIPT_CHROME = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-IN', 'en-US', 'en']});
if (!window.chrome) {
    window.chrome = {runtime: {}};
}
"""

STEALTH_INIT_SCRIPT_FIREFOX = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-IN', 'en-US', 'en']});
"""


def build_consistent_user_agent(browser_version: str) -> str:
    """Match Chrome major version and host OS so User-Agent matches Sec-Ch-Ua and TLS."""
    major = (browser_version or "136").split(".")[0].strip()
    if not major.isdigit():
        major = "136"
    if sys.platform.startswith("win"):
        platform_token = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        platform_token = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        platform_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({platform_token}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def extract_initial_state(html_text: str) -> Optional[dict]:
    """Extract window.__INITIAL_STATE__ JSON object cleanly from BookMyShow HTML."""
    if not HAS_BS4:
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    decoder = json.JSONDecoder()
    marker = "window.__INITIAL_STATE__"
    for s in soup.find_all("script"):
        txt = s.text or ""
        idx = txt.find(marker)
        if idx == -1:
            continue
        brace_idx = txt.find("{", idx)
        if brace_idx == -1:
            continue
        try:
            obj, _ = decoder.raw_decode(txt, brace_idx)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def parse_shows_from_initial_state(
    state: dict, date_code: str, dump_details: bool = False
) -> List[Dict[str, object]]:
    """
    Extract matching English shows for Avengers: Doomsday from BookMyShow's
    venueShowtimesFunctionalApi payload, including real ScreenName, AvailStatus,
    MinPrice, and EventUrl/EventCode for direct movie deep-links.
    """
    api = state.get("venueShowtimesFunctionalApi", {})
    queries = api.get("queries", {})
    target_query = f"getShowtimesByVenue-{VENUE_CODE}-{date_code}"

    q_data = queries.get(target_query, {}).get("data", {})
    if not q_data:
        return []

    events = q_data.get("showDetailsTransformed", {}).get("Event", [])
    results: List[Dict[str, object]] = []

    if dump_details:
        all_titles = [f"{ev.get('EventTitle')} (code={ev.get('EventCode')})" for ev in events]
        log.info("[DIAG %s] All events at PRHN: %s", date_code, all_titles)

    avail_map = {
        "2": "Available",
        "3": "Available",
        "1": "Fast Filling",
        "0": "Sold Out / Locked",
    }

    for ev in events:
        title = (ev.get("EventTitle") or "").lower()
        if not any(k in title for k in MOVIE_KEYWORDS):
            continue
        if dump_details:
            ev_meta = {k: v for k, v in ev.items() if k != "ChildEvents" and not isinstance(v, (list, dict))}
            log.info("[DIAG %s] Matching Event meta: %s", date_code, json.dumps(ev_meta, ensure_ascii=False))
        for ch in ev.get("ChildEvents", []):
            name = (ch.get("EventName") or "").lower()
            lang = (ch.get("EventLanguage") or "").lower()
            ev_code = str(ch.get("EventCode") or "").strip()
            ev_url = str(ch.get("EventUrl") or "").strip()
            if dump_details:
                ch_meta = {k: v for k, v in ch.items() if k != "ShowTimes" and not isinstance(v, (list, dict))}
                log.info("[DIAG %s] ChildEvent (%d shows): %s", date_code, len(ch.get("ShowTimes", [])), json.dumps(ch_meta, ensure_ascii=False))
            if LANGUAGE_KEYWORD and (LANGUAGE_KEYWORD not in name and LANGUAGE_KEYWORD not in lang):
                continue
            for idx, sh in enumerate(ch.get("ShowTimes", [])):
                if dump_details:
                    sh_meta = {k: v for k, v in sh.items() if not isinstance(v, (list, dict))}
                    log.info("[DIAG %s] Show[%d]: %s", date_code, idx, json.dumps(sh_meta, ensure_ascii=False))
                raw_attr = str(sh.get("Attributes") or "").strip()
                screen_name = str(sh.get("ScreenName") or "").strip()
                combined_screen = f"{screen_name} — {raw_attr}" if (screen_name and raw_attr and screen_name.lower() not in raw_attr.lower()) else (raw_attr or screen_name or "Standard")

                attr_low = raw_attr.lower()
                scr_low = screen_name.lower()
                is_screen6 = (scr_low == "screen 6" or scr_low == "screen-6" or ("pcx screen" in attr_low and "barco" not in attr_low))
                is_pcx = is_screen6 or any(k in attr_low for k in SCREEN_KEYWORDS) or any(k in scr_low for k in SCREEN_KEYWORDS)
                if PCX_ONLY and not is_pcx:
                    continue

                avail_code = str(sh.get("AvailStatus") if sh.get("AvailStatus") is not None else "").strip()
                is_bookable = avail_code != "0"
                avail_text = avail_map.get(avail_code, "Open")
                min_price = str(sh.get("MinPrice") or "").split(".")[0].strip()

                show_time = (sh.get("ShowTimeDisplay") or sh.get("ShowDateTime") or "Open").strip()
                vip_target = is_vip_target_show(date_code, show_time, is_screen6)
                movie_url = ""
                if ev_url and ev_code:
                    movie_url = f"https://in.bookmyshow.com/movies/hyderabad/{ev_url}/buytickets/{ev_code}/{date_code}"

                results.append({
                    "time": show_time,
                    "screen": combined_screen,
                    "raw_attr": raw_attr or screen_name or "Standard",
                    "screen_name": screen_name or raw_attr or "Standard",
                    "is_pcx": is_pcx,
                    "is_screen6": is_screen6,
                    "is_vip_target": vip_target,
                    "is_bookable": is_bookable,
                    "avail_label": avail_text,
                    "min_price": min_price,
                    "movie_url": movie_url,
                })
    return results


def is_cloudflare_challenge(text: str) -> bool:
    low = text[:2500].lower()
    return "just a moment" in low or "attention required" in low


class ShowFetcher:
    """Multi-engine Playwright fetcher (Firefox primary + Chrome fallback) preserving healthy sessions."""

    def __init__(self, dump_details: bool = False, preferred_engine: str = "firefox") -> None:
        self.profile_idx = 0
        self.cffi_session = None
        self.cffi_failures = 0
        self.cffi_cooldown_until = float("inf")
        self.logged_cache_header = False
        self.context_warmed = False
        self.context_healthy = False
        self.last_cycle_ok = 0
        self.last_cycle_blocked = 0
        self.dump_details = dump_details
        self.dumped_dates: Set[str] = set()
        self.engine = preferred_engine if preferred_engine in ("firefox", "chrome") else "firefox"
        self.active_engine = self.engine

        self.pw_inst = None
        self.browser = None
        self.context = None

    def _current_profile(self) -> Dict[str, object]:
        return STEALTH_PROFILES[self.profile_idx % len(STEALTH_PROFILES)]

    def _log_cache_header(self, headers: dict, source: str) -> None:
        if self.logged_cache_header or not headers:
            return
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}
        cf_cache = lowered.get("cf-cache-status", "")
        cache_ctrl = lowered.get("cache-control", "")
        age = lowered.get("age", "")
        if cf_cache or age:
            log.info(
                "BMS CDN headers (%s): cf-cache-status=%s, age=%s, cache-control=%s",
                source,
                cf_cache or "none",
                age or "none",
                cache_ctrl or "none",
            )
            self.logged_cache_header = True

    def switch_engine(self) -> str:
        """Toggle between Firefox and Chrome TLS/browser fingerprints when blocked."""
        self.close_browser_only()
        self.engine = "chrome" if self.engine == "firefox" else "firefox"
        self.logged_cache_header = False
        return self.engine

    def _ensure_browser(self) -> None:
        if not HAS_PLAYWRIGHT or self.browser is not None:
            return
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]
        try:
            self.pw_inst = sync_playwright().start()
            attempts = (
                [("firefox", {}), ("chrome", {"channel": "chrome", "args": launch_args}), ("chromium", {"args": launch_args})]
                if self.engine == "firefox"
                else [("chrome", {"channel": "chrome", "args": launch_args}), ("chromium", {"args": launch_args}), ("firefox", {})]
            )
            for label, opts in attempts:
                try:
                    if label == "firefox":
                        self.browser = self.pw_inst.firefox.launch(headless=HEADLESS, **opts)
                    else:
                        self.browser = self.pw_inst.chromium.launch(headless=HEADLESS, **opts)
                    self.active_engine = "firefox" if label == "firefox" else "chrome"
                    log.info("Launched Playwright browser (%s).", label)
                    return
                except Exception:
                    continue
            raise RuntimeError("No Firefox, Chrome, or Chromium browser binary available.")
        except Exception as exc:
            log.warning("Could not start Playwright browser: %s", exc)
            self.browser = None

    def _ensure_context(self) -> None:
        self._ensure_browser()
        if self.browser is None or self.context is not None:
            return
        prof = self._current_profile()
        ctx_kwargs = {
            "viewport": prof["viewport"],
            "locale": "en-IN",
            "timezone_id": "Asia/Kolkata",
        }
        if self.active_engine == "chrome":
            ctx_kwargs["user_agent"] = build_consistent_user_agent(self.browser.version)
        self.context = self.browser.new_context(**ctx_kwargs)
        self.context.add_init_script(
            STEALTH_INIT_SCRIPT_FIREFOX if self.active_engine == "firefox" else STEALTH_INIT_SCRIPT_CHROME
        )
        self.context_warmed = True
        self.context_healthy = False

    def _warmup_context(self) -> bool:
        """Warmup is skipped on cold direct buytickets calls so explore/home 403s never block fetching."""
        return self.context is not None

    def _rotate_context(self) -> None:
        """Discard blocked browser cookies/fingerprint and rotate to next stealth profile."""
        if self.context is not None:
            try:
                self.context.close()
            except Exception:
                pass
            self.context = None
        self.profile_idx = (self.profile_idx + 1) % len(STEALTH_PROFILES)
        self._ensure_context()

    def _sync_cookies_to_cffi(self) -> None:
        """Share Cloudflare clearance cookies earned by Playwright with curl_cffi."""
        if self.cffi_session is None or self.context is None:
            return
        try:
            for c in self.context.cookies("https://in.bookmyshow.com"):
                self.cffi_session.cookies.set(
                    c["name"],
                    c["value"],
                    domain=c.get("domain", ".bookmyshow.com"),
                    path=c.get("path", "/"),
                )
        except Exception:
            pass

    def _should_dump(self, date_code: str) -> bool:
        if self.dump_details and date_code not in self.dumped_dates:
            self.dumped_dates.add(date_code)
            return True
        return False

    def _fetch_via_cffi(self, url: str, date_code: str) -> Tuple[str, List[Dict[str, object]]]:
        if not HAS_CURL_CFFI or self.cffi_session is None:
            return "error", []
        if time.time() < self.cffi_cooldown_until:
            return "cooldown", []

        prof = self._current_profile()
        candidates = [str(prof["cffi"]), "chrome124", "chrome120"]
        for impersonate_target in candidates:
            try:
                r = self.cffi_session.get(
                    url,
                    impersonate=impersonate_target,
                    timeout=10,
                )
                break
            except Exception as exc:
                msg = str(exc).lower()
                if "impersonate" in msg or "browser" in msg or "not supported" in msg:
                    continue
                log.warning("curl_cffi request failed for %s: %s", date_code, exc)
                self._note_cffi_block()
                return "error", []
        else:
            return "error", []

        if r.status_code in (403, 429, 503):
            log.warning("BookMyShow returned HTTP %s (Cloudflare) via cffi on %s", r.status_code, date_code)
            self._note_cffi_block()
            return "blocked", []
        if r.status_code != 200:
            log.warning("BookMyShow returned HTTP %s for %s", r.status_code, date_code)
            return "error", []
        if is_cloudflare_challenge(r.text):
            log.warning("Cloudflare challenge HTML via cffi on %s", date_code)
            self._note_cffi_block()
            return "blocked", []

        state = extract_initial_state(r.text)
        if not state:
            log.warning("Missing __INITIAL_STATE__ via cffi on %s", date_code)
            self._note_cffi_block()
            return "blocked", []

        self._log_cache_header(dict(r.headers), "cffi")
        self.cffi_failures = 0
        return "ok", parse_shows_from_initial_state(state, date_code, dump_details=self._should_dump(date_code))

    def _note_cffi_block(self) -> None:
        self.cffi_failures += 1
        # Put cffi on 15-min cooldown once blocked so repeated 403s stop hurting Playwright's IP score
        if self.cffi_failures >= 2:
            self.cffi_cooldown_until = time.time() + 900

    def _fetch_via_playwright_once(self, url: str, date_code: str) -> Tuple[str, List[Dict[str, object]]]:
        """Try loading url in persistent Playwright context, waiting gently if JS challenge runs."""
        if not HAS_PLAYWRIGHT:
            log.warning("Playwright not installed; cannot run browser check.")
            return "error", []

        self._ensure_context()
        if self.context is None:
            return "error", []
        if not self._warmup_context():
            return "blocked", []

        page = None
        try:
            page = self.context.new_page()
            resp = page.goto(
                url,
                referer="https://in.bookmyshow.com/",
                wait_until="domcontentloaded",
                timeout=18000,
            )
            if resp is not None:
                try:
                    self._log_cache_header(resp.headers, "playwright")
                except Exception:
                    pass

            # Poll briefly for __INITIAL_STATE__ so transient Cloudflare JS checks can resolve cleanly
            deadline = time.time() + 4.8
            page.wait_for_timeout(450)
            while True:
                if date_code not in page.url and "bookmyshow" in page.url:
                    return "ok", []
                title = (page.title() or "").lower()
                if "attention required" in title:
                    log.warning("Playwright hit hard Cloudflare 403 block on %s.", date_code)
                    return "blocked", []

                html = page.content()
                if "window.__INITIAL_STATE__" in html:
                    state = extract_initial_state(html)
                    if state:
                        self.context_healthy = True
                        self._sync_cookies_to_cffi()
                        return "ok", parse_shows_from_initial_state(
                            state, date_code, dump_details=self._should_dump(date_code)
                        )

                if time.time() >= deadline:
                    if "just a moment" in title or is_cloudflare_challenge(html):
                        log.warning("Playwright Cloudflare JS challenge timed out on %s.", date_code)
                        return "blocked", []
                    break

                page.wait_for_timeout(400)

            # DOM text fallback only when not blocked by Cloudflare
            body_text = page.inner_text("body")
            low = body_text.lower()
            shows: List[Dict[str, object]] = []
            if any(k in low for k in MOVIE_KEYWORDS) and LANGUAGE_KEYWORD in low:
                is_pcx = any(k in low for k in SCREEN_KEYWORDS)
                if not PCX_ONLY or is_pcx:
                    times = sorted(set(TIME_PATTERN.findall(body_text))) or ["Check BookMyShow"]
                    for t in times:
                        shows.append({
                            "time": t.upper(),
                            "screen": "PCX / Infinity Vision (Screen 6)" if is_pcx else "Prasads Screen",
                            "is_pcx": is_pcx,
                        })
                self.context_healthy = True
                return "ok", shows
            return "blocked", []
        except Exception as exc:
            log.warning("Playwright execution error on %s: %s", date_code, exc)
            if "closed" in str(exc).lower() or "crashed" in str(exc).lower():
                self.close_browser_only()
            return "error", []
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

    def fetch_shows(self, url: str, date_code: str) -> Tuple[str, List[Dict[str, object]]]:
        """Fetch shows via persistent stealth browser context, guarded by a 40s IPC-hang watchdog."""
        hung_flag = False

        def _watchdog() -> None:
            nonlocal hung_flag
            hung_flag = True
            log.error("Playwright fetch hung >40s on %s; killing browser driver subtree to recover.", date_code)
            _kill_own_browser_subtree(os.getpid())

        timer = threading.Timer(40.0, _watchdog)
        timer.daemon = True
        timer.start()
        try:
            was_healthy = self.context_healthy
            status, shows = self._fetch_via_playwright_once(url, date_code)
            if status == "ok":
                return "ok", shows

            if status == "blocked" and not hung_flag:
                if was_healthy:
                    time.sleep(1.0)
                    log.info("Transient block on healthy session; retrying %s once before rotating...", date_code)
                    status, shows = self._fetch_via_playwright_once(url, date_code)
                    if status == "ok":
                        return "ok", shows
                time.sleep(1.5)
                log.info("Rotating stealth browser session and retrying %s...", date_code)
                self._rotate_context()
                status, shows = self._fetch_via_playwright_once(url, date_code)
                return status, shows

            return status, shows
        finally:
            timer.cancel()
            if hung_flag:
                self.close_browser_only()

    def close_browser_only(self) -> None:
        ctx, br, pw = self.context, self.browser, self.pw_inst
        self.context = None
        self.browser = None
        self.pw_inst = None
        self.context_healthy = False
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def close(self) -> None:
        self.close_browser_only()
        if self.cffi_session is not None:
            try:
                self.cffi_session.close()
            except Exception:
                pass
            self.cffi_session = None


def filter_new_shows(
    date_code: str, shows: List[Dict[str, object]], alerted_shows: Set[str]
) -> List[Tuple[str, Dict[str, object]]]:
    """Return only bookable (key, show_dict) entries not previously alerted."""
    new_items: List[Tuple[str, Dict[str, object]]] = []
    for sh in shows:
        if not bool(sh.get("is_bookable", True)):
            continue
        time_str = str(sh["time"])
        screen_name = str(sh.get("screen_name") or sh["screen"])
        raw_attr = str(sh.get("raw_attr") or sh["screen"])
        is_screen6 = bool(sh.get("is_screen6", False))
        is_pcx = bool(sh.get("is_pcx", False))

        norm_key = make_show_key(
            date_code, time_str, screen_name, is_main=False, is_screen6=is_screen6
        )
        raw_attr_key = f"{date_code}|{time_str.upper()}|{raw_attr.upper()}"
        raw_scr_key = f"{date_code}|{time_str.upper()}|{screen_name.upper()}"
        legacy_main_key = f"{date_code}|{format_show_time(time_str)}|MAIN_SCREEN"

        if norm_key in alerted_shows or raw_attr_key in alerted_shows or raw_scr_key in alerted_shows:
            continue
        # Only let legacy MAIN_SCREEN mute non-Screen-6 shows so a future Screen 6 show is never hidden
        if not is_screen6 and is_pcx and legacy_main_key in alerted_shows:
            continue
        new_items.append((norm_key, sh))
    return new_items


def run_check_cycle(
    alerted_shows: Set[str],
    fetcher: Optional[ShowFetcher] = None,
    alert_stagger_seconds: float = 0.0,
) -> bool:
    found_new = False
    ok_dates = 0
    blocked_dates = 0
    own_fetcher = fetcher is None
    if fetcher is None:
        fetcher = ShowFetcher()

    try:
        for idx, (date_code, date_label) in enumerate(TARGET_DATES):
            if idx > 0 and not fetcher.context_healthy and ok_dates == 0 and blocked_dates > 0:
                log.info("Skipping remaining dates this cycle because session is cold-blocked.")
                break
            if idx > 0:
                time.sleep(0.35)
            try:
                url = PRASADS_BASE_URL.format(date=date_code)
                log.info("Checking Prasads for %s (%s)...", date_label, date_code)

                status, shows = fetcher.fetch_shows(url, date_code)
                if status != "ok":
                    if status == "blocked":
                        blocked_dates += 1
                    log.info("No shows parsed for %s (fetch status: %s).", date_label, status)
                    continue

                ok_dates += 1
                new_items = filter_new_shows(date_code, shows, alerted_shows)
                if not new_items:
                    locked_cnt = sum(1 for s in shows if not bool(s.get("is_bookable", True)))
                    log.info(
                        "No new bookable shows for %s (total visible: %d, sold-out/locked: %d).",
                        date_label,
                        len(shows),
                        locked_cnt,
                    )
                    continue

                # Wait briefly on backup workers, then merge origin/main state so healthy primary wins
                if alert_stagger_seconds > 0:
                    time.sleep(alert_stagger_seconds)
                remote_shows = fetch_remote_alerted_shows()
                if remote_shows:
                    alerted_shows |= remote_shows
                    save_alerted_shows(alerted_shows)
                    new_items = filter_new_shows(date_code, shows, alerted_shows)
                    if not new_items:
                        log.info("Shows for %s were already alerted by sibling worker; skipping duplicate.", date_label)
                        continue

                new_items.sort(
                    key=lambda item: (
                        not bool(item[1].get("is_vip_target")),
                        not bool(item[1].get("is_screen6")),
                        str(item[1].get("time")),
                    )
                )
                found_new = True
                has_vip = any(bool(sh.get("is_vip_target")) for _, sh in new_items)
                has_screen6 = any(bool(sh.get("is_screen6")) for _, sh in new_items)
                has_pcx = any(bool(sh.get("is_pcx")) for _, sh in new_items)
                if has_vip:
                    header = "🚨💎🎯 [VIP PCX SCREEN 6 TARGET OPEN!] 🎯💎🚨"
                elif has_screen6:
                    header = "🚨🔥 [TRUE PCX SCREEN 6 OPEN FOR BOOKING!] 🔥🚨"
                elif has_pcx:
                    header = "🎥 [PRASADS INFINITY / HDR SCREEN OPEN!] 🎥"
                else:
                    header = "🎟️ NEW PRASADS SHOWS OPEN!"

                lines = []
                movie_urls: List[str] = []
                for _, sh in new_items:
                    display_time = format_show_time(str(sh["time"]))
                    avail_lbl = str(sh.get("avail_label") or "Open")
                    price_str = f" ₹{sh['min_price']}" if sh.get("min_price") else ""
                    if sh.get("is_vip_target"):
                        tag = f"🎯 [VIP TARGET — SCREEN 6 PCX] ({avail_lbl}{price_str})"
                    elif sh.get("is_screen6"):
                        tag = f"[SCREEN 6 — PCX MAIN] ({avail_lbl}{price_str})"
                    else:
                        tag = f"[{sh['screen']}] ({avail_lbl}{price_str})"
                    lines.append(f"  • {display_time} {tag}")
                    m_url = str(sh.get("movie_url") or "")
                    if m_url and m_url not in movie_urls:
                        movie_urls.append(m_url)

                extra_links = ""
                if movie_urls:
                    extra_links = "\n\n🎬 Direct Movie Booking Link:\n" + "\n".join(movie_urls)

                detected_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %I:%M:%S %p IST")
                msg = (
                    f"{header}\n\n"
                    f"🎬 Movie: Avengers: Doomsday (English)\n"
                    f"📍 Venue: Prasads Multiplex, Hyderabad\n"
                    f"📅 Date: {date_label}\n"
                    f"🕒 Detected: {detected_ist}\n"
                    f"⏰ Bookable Shows:\n" + "\n".join(lines) + f"\n\n🔗 Book at Prasads:\n{url}"
                    + extra_links
                    + "\n\n💡 Tip: Long-press link -> Open in Chrome or BookMyShow App (Telegram browser may get blocked)."
                )
                log.info("NEW BOOKABLE SHOWS DETECTED for %s (%d new)! Sending alert...", date_label, len(new_items))
                if send_alert(msg, click_url=url):
                    for key, sh in new_items:
                        alerted_shows.add(key)
                        raw_attr = str(sh.get("raw_attr") or sh["screen"])
                        scr_name = str(sh.get("screen_name") or sh["screen"])
                        alerted_shows.add(f"{date_code}|{str(sh['time']).upper()}|{raw_attr.upper()}")
                        alerted_shows.add(f"{date_code}|{str(sh['time']).upper()}|{scr_name.upper()}")
                    save_alerted_shows(alerted_shows)
                    git_commit_and_push_state(alerted_shows)
                else:
                    log.warning("Alert delivery failed for %s; will retry next cycle.", date_label)
            except Exception as date_exc:
                log.error("Unexpected error checking date %s (%s): %s", date_label, date_code, date_exc)
    finally:
        fetcher.last_cycle_ok = ok_dates
        fetcher.last_cycle_blocked = blocked_dates
        if own_fetcher:
            fetcher.close()

    return found_new


# ==============================================================================
# MAIN LOOP
# ==============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="Prasads Multiplex BookMyShow Ticket Watcher")
    parser.add_argument("--test-alert", action="store_true", help="Send a test alert and exit.")
    parser.add_argument("--once", action="store_true", help="Run a single check cycle and exit.")
    parser.add_argument("--loop-minutes", type=int, default=0, help="Run continuous loop for N minutes.")
    parser.add_argument("--until-epoch", type=int, default=0, help="Stop cleanly at this Unix timestamp (half-hour slot alignment).")
    parser.add_argument("--engine", choices=["auto", "firefox", "chrome"], default="auto", help="Preferred browser engine.")
    parser.add_argument("--worker-id", type=int, default=int(os.getenv("BMS_WORKER_ID", "1")), help="Worker index (1-based).")
    parser.add_argument("--worker-count", type=int, default=int(os.getenv("BMS_WORKER_COUNT", "1")), help="Total parallel workers.")
    parser.add_argument("--sync-state", action="store_true", help="Merge and push alerted_shows.json cleanly, then exit.")
    args = parser.parse_args()

    if args.sync_state:
        git_commit_and_push_state()
        sys.exit(0)

    if args.test_alert:
        ok = send_alert("🎬 Test alert from Prasads Ticket Bot: Notifications are working!")
        sys.exit(0 if ok else 1)

    worker_id = max(1, args.worker_id)
    worker_count = max(worker_id, args.worker_count)
    start_stagger = (worker_id - 1) * 2.0
    alert_stagger = (worker_id - 1) * 2.5
    preferred_engine = (
        args.engine if args.engine != "auto" else ("chrome" if worker_count >= 4 and worker_id == worker_count else "firefox")
    )

    log.info(
        "Starting Prasads Watcher [Worker %d/%d | Engine: %s] (Mode: %s | PCX Only: %s | Dates: %s | Interval: %ss)",
        worker_id,
        worker_count,
        preferred_engine,
        ALERT_MODE,
        PCX_ONLY,
        [d[0] for d in TARGET_DATES],
        CHECK_INTERVAL_SECONDS,
    )
    if start_stagger > 0 and not args.once:
        time.sleep(start_stagger)

    alerted_shows = load_alerted_shows()
    fetcher = ShowFetcher(dump_details=args.once, preferred_engine=preferred_engine)

    try:
        if args.once:
            run_check_cycle(alerted_shows, fetcher=fetcher, alert_stagger_seconds=0.0)
            return

        start_time = time.time()
        max_duration = args.loop_minutes * 60 if args.loop_minutes > 0 else 0
        stop_deadline: Optional[float] = None
        if args.until_epoch > 0:
            stop_deadline = float(args.until_epoch)
            if max_duration > 0:
                stop_deadline = min(stop_deadline, start_time + max_duration)
        elif max_duration > 0:
            stop_deadline = start_time + max_duration

        total_ok = 0
        consecutive_blocked_cycles = 0
        cycles_since_recycle = 0
        last_target_dt = max(
            datetime.strptime(code, "%Y%m%d") for code, _ in TARGET_DATES
        ).replace(hour=23, minute=59, second=59)

        while True:
            if datetime.now() > last_target_dt:
                log.info("Target date window passed (%s). Exiting.", last_target_dt.strftime("%Y-%m-%d"))
                break

            if stop_deadline is not None and (time.time() + 10) >= stop_deadline:
                log.info("Completed scheduled monitoring slot. Exiting cleanly.")
                break

            if not has_internet_connection():
                log.warning("Internet disconnected. Retrying in %ss...", OFFLINE_RETRY_SECONDS)
                time.sleep(OFFLINE_RETRY_SECONDS)
                continue

            try:
                run_check_cycle(alerted_shows, fetcher=fetcher, alert_stagger_seconds=alert_stagger)
            except Exception as exc:
                log.error("Unexpected error in check cycle: %s", exc)

            cycles_since_recycle += 1
            if cycles_since_recycle >= 15:
                log.info("Recycling browser after %d cycles to prevent Playwright IPC freeze.", cycles_since_recycle)
                fetcher.close_browser_only()
                cycles_since_recycle = 0

            total_ok += fetcher.last_cycle_ok
            if fetcher.last_cycle_ok == 0 and fetcher.last_cycle_blocked > 0:
                consecutive_blocked_cycles += 1
                if consecutive_blocked_cycles % 2 == 0:
                    new_eng = fetcher.switch_engine()
                    log.info("Switched browser engine to %s after %d blocked cycles.", new_eng, consecutive_blocked_cycles)
                if total_ok == 0 and consecutive_blocked_cycles >= 10 and worker_id <= max(1, worker_count - 2):
                    log.warning(
                        "Worker %d/%d appears permanently Cloudflare-blocked across both engines (%d cycles); yielding to sibling workers.",
                        worker_id,
                        worker_count,
                        consecutive_blocked_cycles,
                    )
                    break
                sleep_s = min(15 * consecutive_blocked_cycles, 40)
            else:
                consecutive_blocked_cycles = 0
                sleep_s = CHECK_INTERVAL_SECONDS

            if stop_deadline is not None and (time.time() + sleep_s) >= stop_deadline:
                log.info("Completed scheduled monitoring slot. Exiting cleanly.")
                break

            time.sleep(sleep_s)
    finally:
        fetcher.close()


if __name__ == "__main__":
    main()
