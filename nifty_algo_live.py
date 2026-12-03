# ============================================================
# LIVE / PAPER-TRADING ENGINE
# Builds on V47.2's plumbing (WebSocket handling, candle
# reconstruction, gap detection, reconnection) which was solid.
# ============================================================
# WHAT CHANGED VS V47.2 (see the accompanying writeup for why):
#
#  1. Indicator/signal math moved to nifty_algo_core.py as pure
#     functions -> the exact same code can be backtested
#     (see nifty_algo_backtest.py) instead of only ever running live.
#  2. Added ADX trend-strength filter (chop protection) and a
#     5-minute higher-timeframe agreement filter, both computed
#     from the SAME 1-min history you already collect.
#  3. Option stop/target now delta-adjusted (uses the option's own
#     streamed delta) instead of a flat spot_atr * 0.55 guess.
#  4. Added an IV-percentile filter: skip entries when the chosen
#     option's IV is near the top of its own recent range.
#  5. Paper-trade entry/exit now price off ask/bid (falls back to
#     LTP with a flag) instead of always using LTP.
#  6. Added an approximate Indian-retail cost model subtracted from
#     paper P&L (brokerage/STT/exchange/SEBI/stamp-duty/GST) -- see
#     nifty_algo_core.DEFAULT_COST_MODEL, rates are placeholders,
#     VERIFY against your current Upstox contract note.
#  7. Added a real risk-management layer: daily max-loss circuit
#     breaker, optional daily profit lock, max trades/day,
#     consecutive-loss cooldown, and capital-based position sizing
#     (lots, not a single implicit unit). V47.2 had none of this.
#  8. Strikes are now periodically re-centered on ATM as spot moves
#     (V47.2 selected strikes once at startup and never revisited).
#  9. Removed the duplicated OI/volume delta-tracking system
#     (V47.2 had both an inline tracker AND a separate "V31" tracker
#     whose output silently overrode the first one -- dead code).
# 10. Every generated signal and every closed trade is appended to
#     a CSV so you can actually build the backtest/analysis loop
#     this strategy needs before real money touches it.
# 11. ATR low-volatility filter now uses ATR as a % of spot instead
#     of a fixed point value, so it doesn't quietly stop making
#     sense if NIFTY's price level moves a lot over time.
# 12. `import upstox_client` is now deferred into main() so the rest
#     of this file -- all the actual decision logic -- can be
#     imported and unit-tested without the broker SDK installed.
#
# WHAT DID NOT CHANGE (deliberately):
#  - REAL_ORDER stays False. Real order placement is NOT implemented
#    here -- see place_real_order() below for why, and what needs to
#    happen before it should be.
#  - This is still fundamentally a rule-based heuristic combining
#    trend/momentum/option-pressure signals, not a statistically
#    validated model. Nothing in this file substitutes for the
#    backtest in nifty_algo_backtest.py -- run that first.
# ============================================================

import csv
import datetime
import json
import os
import threading
import time
import traceback
from collections import deque

import requests

import nifty_algo_core as core

# ============================================================
# CONFIG
# ============================================================

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ACCESS_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "")

REAL_ORDER = False  # leave False. See place_real_order() below.

NIFTY_KEY = "NSE_INDEX|Nifty 50"

STRIKE_STEP = 50
STRIKE_RANGE = 5

DISPLAY_SECONDS = 5
REST_SECONDS = 3

HISTORY_INTERVAL = 1
HISTORY_DAYS = 7

EMA_FAST = 20
EMA_SLOW = 50
RSI_LENGTH = 14
ATR_LENGTH = 14
ADX_LENGTH = 14

# ============================================================
# STRATEGY PROFILES (Toggleable Strategy Configurations)
# ============================================================

STRATEGY_PROFILES = {
    "BALANCED": {
        "name": "BALANCED",
        "label": "Balanced",
        "description": "Default multi-factor trend-following strategy with single 5-min HTF confirmation, standard ATR targets, and full-day trading window.",
        "confidence_threshold": 65,
        "min_adx_for_trend_signal": 0,
        "htf_veto_mode": "single_tf",
        "atr_sl_multiplier": 1.2,
        "atr_target_multiplier": 2.4,
        "trail_activate_r": 1.0,
        "trail_distance_r": 0.8,
        "max_trades_per_day": 6,
        "iv_percentile_max": 80,
        "max_spread_pct": None,
        "vwap_stretch_atr": None,
        "trade_start_minutes": 9 * 60 + 25,  # 565 (09:25)
        "trade_end_minutes": 14 * 60 + 50,    # 890 (14:50)
        "trade_start_str": "09:25",
        "trade_end_str": "14:50",
        "lunch_start_minutes": None,
        "lunch_end_minutes": None,
        "lunch_start_str": None,
        "lunch_end_str": None,
        "time_stop_minutes": None,
        "time_stop_min_r": None,
        "square_off_minutes": None,
        "reentry_cooldown_seconds": 0,
        "expiry_day_conf_bonus": 0,
        "expiry_day_size_factor": 1.0,
        "vwap_use_volume": False,
        "signals_log_interval_seconds": 60,
        "signal_confirm_ticks": 1,
    },
    "SCALP": {
        "name": "SCALP",
        "label": "Scalp",
        "description": "Tuned for frequent intraday scalps with tighter SL/targets, relaxed dual HTF veto (3m+5m), spread cap (3.5%), VWAP-stretch filter, and lunch-hour exclusion (11:30-13:30 IST).",
        "confidence_threshold": 70,
        "min_adx_for_trend_signal": 0,
        "htf_veto_mode": "both_tf",
        "atr_sl_multiplier": 1.0,
        "atr_target_multiplier": 2.0,
        "trail_activate_r": 0.8,
        "trail_distance_r": 0.6,
        "max_trades_per_day": 8,
        "iv_percentile_max": 75,
        "max_spread_pct": 3.5,
        "vwap_stretch_atr": 2.5,
        "trade_start_minutes": 9 * 60 + 20,  # 560 (09:20)
        "trade_end_minutes": 14 * 60 + 45,    # 885 (14:45)
        "trade_start_str": "09:20",
        "trade_end_str": "14:45",
        "lunch_start_minutes": 11 * 60 + 30, # 690 (11:30)
        "lunch_end_minutes": 13 * 60 + 30,   # 810 (13:30)
        "lunch_start_str": "11:30",
        "lunch_end_str": "13:30",
        "time_stop_minutes": 12,
        "time_stop_min_r": 0.3,
        "square_off_minutes": 15 * 60 + 15,  # 915 (15:15 IST)
        "reentry_cooldown_seconds": 180,
        "expiry_day_conf_bonus": 5,
        "expiry_day_size_factor": 0.5,
        "vwap_use_volume": False,
        "signals_log_interval_seconds": 60,
        "signal_confirm_ticks": 3,
    },
}

ACTIVE_STRATEGY_PROFILE = os.environ.get("STRATEGY_PROFILE", "BALANCED").upper().strip()
if ACTIVE_STRATEGY_PROFILE not in STRATEGY_PROFILES:
    ACTIVE_STRATEGY_PROFILE = "BALANCED"

_init_profile = STRATEGY_PROFILES[ACTIVE_STRATEGY_PROFILE]

CONFIDENCE_THRESHOLD = int(os.environ.get("CONFIDENCE_THRESHOLD", str(_init_profile["confidence_threshold"])))
MIN_DIRECTION_SCORE = 30
MIN_ADX_FOR_TREND_SIGNAL = _init_profile["min_adx_for_trend_signal"]

REQUIRE_HTF_AGREEMENT = True
HTF_FACTOR = 5
HTF_VETO_MODE = _init_profile["htf_veto_mode"]

ATR_PCT_MIN = 0.015
IV_PERCENTILE_MAX = _init_profile["iv_percentile_max"]
IV_HISTORY_LEN = 300

ATR_SL_MULTIPLIER = _init_profile["atr_sl_multiplier"]
ATR_TARGET_MULTIPLIER = _init_profile["atr_target_multiplier"]
TRAIL_ACTIVATE_R = _init_profile["trail_activate_r"]
TRAIL_DISTANCE_R = _init_profile["trail_distance_r"]

MAX_SPREAD_PCT = _init_profile["max_spread_pct"]
VWAP_STRETCH_ATR = _init_profile["vwap_stretch_atr"]

TRADE_START_MINUTES = _init_profile["trade_start_minutes"]
TRADE_END_MINUTES = _init_profile["trade_end_minutes"]
TRADE_START_STR = _init_profile["trade_start_str"]
TRADE_END_STR = _init_profile["trade_end_str"]
LUNCH_START_MINUTES = _init_profile["lunch_start_minutes"]
LUNCH_END_MINUTES = _init_profile["lunch_end_minutes"]
LUNCH_START_STR = _init_profile["lunch_start_str"]
LUNCH_END_STR = _init_profile["lunch_end_str"]

MAX_TRADES_PER_DAY = _init_profile["max_trades_per_day"]

TIME_STOP_MINUTES = _init_profile["time_stop_minutes"]
TIME_STOP_MIN_R = _init_profile["time_stop_min_r"]
SQUARE_OFF_MINUTES = _init_profile["square_off_minutes"]
REENTRY_COOLDOWN_SECONDS = _init_profile["reentry_cooldown_seconds"]
EXPIRY_DAY_CONF_BONUS = _init_profile["expiry_day_conf_bonus"]
EXPIRY_DAY_SIZE_FACTOR = _init_profile["expiry_day_size_factor"]
VWAP_USE_VOLUME = _init_profile["vwap_use_volume"]
SIGNALS_LOG_INTERVAL_SECONDS = _init_profile["signals_log_interval_seconds"]
SIGNAL_CONFIRM_TICKS = _init_profile.get("signal_confirm_ticks", 1)

signal_streak = 0
last_seen_signal = None

scalp_reentry_cooldown_until = 0.0
scalp_last_closed_signal = None
scalp_reentry_armed = True

_last_logged_signal_key = None
_last_logged_signal_time = 0.0

LAST_INTRADAY_REFRESH_TIME = 0.0
INTRADAY_REFRESH_COOLDOWN = 15.0

# --- Risk management (V47.2 had none of this) ------------------
CAPITAL = 100000.0          # << SET THIS to your actual paper/real capital
RISK_PER_TRADE_PCT = 0.01   # risk 1% of capital per trade (via stop distance)
LOT_SIZE = 65                # NIFTY lot size effective Jan-2026 revision.
                              # ⚠ VERIFY current lot size before using this
                              # for real sizing -- NSE revises it periodically.
MAX_LOTS_PER_TRADE = 5
MAX_DAILY_LOSS = 3000.0      # halt new entries for the day past this loss
DAILY_PROFIT_LOCK = None     # e.g. 6000.0 to stop trading after hitting a
                              # daily profit target; None disables it
MAX_CONSECUTIVE_LOSSES = 3
COOLDOWN_MINUTES_AFTER_STREAK = 30

# --- Strike rebalancing -----------------------------------------
REBALANCE_THRESHOLD_POINTS = 150
REBALANCE_CHECK_SECONDS = 30

# --- Persistence --------------------------------------------------
DATA_DIR = os.environ.get("DATA_DIR", "")
if DATA_DIR:
    os.makedirs(DATA_DIR, exist_ok=True)
    SIGNALS_LOG_PATH = os.path.join(DATA_DIR, "signals_log.csv")
    TRADES_LOG_PATH = os.path.join(DATA_DIR, "trades_log.csv")
    OPEN_TRADE_PATH = os.path.join(DATA_DIR, "open_trade.json")
else:
    SIGNALS_LOG_PATH = "signals_log.csv"
    TRADES_LOG_PATH = "trades_log.csv"
    OPEN_TRADE_PATH = "open_trade.json"

HEADERS = {
    "Authorization": "Bearer " + ACCESS_TOKEN,
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def set_access_token(new_token: str) -> None:
    """Updates access token in-memory, in default API headers, and os.environ."""
    global ACCESS_TOKEN, HEADERS
    ACCESS_TOKEN = (new_token or "").strip()
    HEADERS["Authorization"] = f"Bearer {ACCESS_TOKEN}"
    os.environ["UPSTOX_ACCESS_TOKEN"] = ACCESS_TOKEN


def _update_env_file(key: str, value: str, filepath: str) -> None:
    lines = []
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except Exception:
            lines = []
    found = False
    new_lines = []
    for line in lines:
        if line.strip().startswith(f"{key}=") or line.strip().startswith(f"export {key}="):
            new_lines.append(f"{key}={value}\n")
            found = True
        else:
            new_lines.append(line)
    if not found:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines.append("\n")
        new_lines.append(f"{key}={value}\n")
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
    except Exception as e:
        safe_print("ENV UPDATE ERROR:", filepath, e)


def _apply_strategy_profile(name: str):
    global ACTIVE_STRATEGY_PROFILE, CONFIDENCE_THRESHOLD, MIN_ADX_FOR_TREND_SIGNAL
    global HTF_VETO_MODE, ATR_SL_MULTIPLIER, ATR_TARGET_MULTIPLIER
    global TRAIL_ACTIVATE_R, TRAIL_DISTANCE_R, MAX_TRADES_PER_DAY
    global IV_PERCENTILE_MAX, MAX_SPREAD_PCT, VWAP_STRETCH_ATR
    global TRADE_START_MINUTES, TRADE_END_MINUTES, TRADE_START_STR, TRADE_END_STR
    global LUNCH_START_MINUTES, LUNCH_END_MINUTES, LUNCH_START_STR, LUNCH_END_STR
    global TIME_STOP_MINUTES, TIME_STOP_MIN_R, SQUARE_OFF_MINUTES
    global REENTRY_COOLDOWN_SECONDS, EXPIRY_DAY_CONF_BONUS, EXPIRY_DAY_SIZE_FACTOR
    global VWAP_USE_VOLUME, SIGNALS_LOG_INTERVAL_SECONDS, SIGNAL_CONFIRM_TICKS
    global signal_streak, last_seen_signal

    p = STRATEGY_PROFILES[name]
    ACTIVE_STRATEGY_PROFILE = name
    CONFIDENCE_THRESHOLD = p["confidence_threshold"]
    MIN_ADX_FOR_TREND_SIGNAL = p["min_adx_for_trend_signal"]
    HTF_VETO_MODE = p["htf_veto_mode"]
    ATR_SL_MULTIPLIER = p["atr_sl_multiplier"]
    ATR_TARGET_MULTIPLIER = p["atr_target_multiplier"]
    TRAIL_ACTIVATE_R = p["trail_activate_r"]
    TRAIL_DISTANCE_R = p["trail_distance_r"]
    MAX_TRADES_PER_DAY = p["max_trades_per_day"]
    IV_PERCENTILE_MAX = p["iv_percentile_max"]
    MAX_SPREAD_PCT = p["max_spread_pct"]
    VWAP_STRETCH_ATR = p["vwap_stretch_atr"]
    TRADE_START_MINUTES = p["trade_start_minutes"]
    TRADE_END_MINUTES = p["trade_end_minutes"]
    TRADE_START_STR = p["trade_start_str"]
    TRADE_END_STR = p["trade_end_str"]
    LUNCH_START_MINUTES = p["lunch_start_minutes"]
    LUNCH_END_MINUTES = p["lunch_end_minutes"]
    LUNCH_START_STR = p["lunch_start_str"]
    LUNCH_END_STR = p["lunch_end_str"]
    TIME_STOP_MINUTES = p.get("time_stop_minutes")
    TIME_STOP_MIN_R = p.get("time_stop_min_r")
    SQUARE_OFF_MINUTES = p.get("square_off_minutes")
    REENTRY_COOLDOWN_SECONDS = p.get("reentry_cooldown_seconds", 0)
    EXPIRY_DAY_CONF_BONUS = p.get("expiry_day_conf_bonus", 0)
    EXPIRY_DAY_SIZE_FACTOR = p.get("expiry_day_size_factor", 1.0)
    VWAP_USE_VOLUME = p.get("vwap_use_volume", False)
    SIGNALS_LOG_INTERVAL_SECONDS = p.get("signals_log_interval_seconds", 60)
    SIGNAL_CONFIRM_TICKS = p.get("signal_confirm_ticks", 1)
    signal_streak = 0
    last_seen_signal = None


def set_strategy_profile(name: str) -> dict:
    norm_name = (name or "").strip().upper()
    if norm_name not in STRATEGY_PROFILES:
        return {
            "success": False,
            "reason": f"Unknown strategy profile '{name}'. Available: {list(STRATEGY_PROFILES.keys())}"
        }

    with data_lock:
        if paper_trade is not None:
            sig = paper_trade.get("signal", "")
            strike = paper_trade.get("strike", "")
            return {
                "success": False,
                "reason": f"Cannot switch profile with an open position ({sig} {strike}). Wait for it to close."
            }
        _apply_strategy_profile(norm_name)

    # Persist to .env so choice survives a restart
    try:
        root_dir = os.path.dirname(os.path.abspath(__file__))
        root_env = os.path.join(root_dir, ".env")
        _update_env_file("STRATEGY_PROFILE", norm_name, root_env)
        backend_env = os.path.join(root_dir, "backend", ".env")
        if os.path.exists(os.path.dirname(backend_env)):
            _update_env_file("STRATEGY_PROFILE", norm_name, backend_env)
        os.environ["STRATEGY_PROFILE"] = norm_name
    except Exception as e:
        safe_print("FAILED TO PERSIST STRATEGY_PROFILE TO .env:", e)

    return {
        "success": True,
        "profile": norm_name,
        "message": f"Strategy profile switched to {norm_name} successfully."
    }


def get_active_strategy_profile() -> dict:
    with data_lock:
        name = ACTIVE_STRATEGY_PROFILE
        p = dict(STRATEGY_PROFILES.get(name, STRATEGY_PROFILES["BALANCED"]))
        is_locked = paper_trade is not None
    return {
        "active": name,
        "available": list(STRATEGY_PROFILES.keys()),
        "parameters": p,
        "locked": is_locked,
    }


def verify_upstox_token(token: str) -> dict:
    """
    Validates token with Upstox API v2 /user/profile.
    Returns dict with {valid: bool, user_name: str, user_id: str, error: str}.
    """
    cleaned = (token or "").strip()
    if not cleaned or len(cleaned) < 8:
        return {"valid": False, "error": "Token is empty or too short."}
    url = "https://api.upstox.com/v2/user/profile"
    headers = {
        "Authorization": f"Bearer {cleaned}",
        "Accept": "application/json",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=6)
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            return {
                "valid": True,
                "user_name": data.get("user_name", "Authorized Upstox User"),
                "user_id": data.get("user_id", ""),
                "email": data.get("email", ""),
                "broker": "Upstox",
            }
        else:
            err_msg = f"HTTP {resp.status_code}"
            try:
                err_json = resp.json()
                errs = err_json.get("errors", [])
                if errs and isinstance(errs, list) and "message" in errs[0]:
                    err_msg += f": {errs[0]['message']}"
            except Exception:
                pass
            return {"valid": False, "error": err_msg}
    except requests.exceptions.RequestException as e:
        return {"valid": False, "error": f"Connection error: {str(e)}"}

# ============================================================
# GLOBAL STATE
# ============================================================

running = True
ws_connected = False
streamer = None

ws_connect_attempts = 0
ws_reconnect_count = 0
ws_subscribed = False
ws_last_open_time = None
ws_last_error = None
ws_last_close_time = None
ws_last_reconnecting_time = None
ws_connect_thread = None

selected_expiry = None
selected_strikes = []
full_chain = None          # full option chain fetched once at startup,
                            # reused for strike rebalancing (no re-fetch)
last_atm_used = None
_last_rebalance_check = 0.0

live_data = {}
option_prev_tick = {}       # single OI/price delta tracker (replaces the
                             # two duplicated trackers in V47.2)
option_session_baseline = {}
option_iv_history = {}      # key -> deque of recent IV readings

paper_trade = None
paper_trades = []

data_lock = threading.Lock()
print_lock = threading.Lock()

history_loaded = False

MAX_CANDLES = 3000

candle_time = deque(maxlen=MAX_CANDLES)
open_history = deque(maxlen=MAX_CANDLES)
high_history = deque(maxlen=MAX_CANDLES)
low_history = deque(maxlen=MAX_CANDLES)
close_history = deque(maxlen=MAX_CANDLES)
volume_history = deque(maxlen=MAX_CANDLES)

current_candle = {
    "minute": None, "open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0, "volume": 0,
}

historical_last_minute = None
last_live_minute = None
candle_status = "WAITING"

LIVE_WARMUP_TICKS = 20
LIVE_WARMUP_SECONDS = 15
live_tick_count = 0
live_session_started = False
live_session_start_time = None
live_completed_candles = 0

historical_candle_count = 0

paper_trade_stats = {
    "closed": 0, "wins": 0, "losses": 0,
    "gross_pnl": 0.0, "net_pnl": 0.0, "total_cost": 0.0,
}

# --- Risk-state (mutated only from the single display-loop thread,
#     same threading assumption V47.2 made for its trading state) ---
daily_pnl = 0.0
trades_today = 0
consecutive_losses = 0
cooldown_until = None
current_trade_date = None

last_signal_audit = {}
V36_LAST_HISTORY_REFRESH = 0.0
V36_REFRESH_COOLDOWN = 10.0


# ============================================================
# HELPERS
# ============================================================

def safe_print(*args, **kwargs):
    with print_lock:
        try:
            print(*args, **kwargs)
        except UnicodeEncodeError:
            text = " ".join(str(x) for x in args)
            safe_text = text.encode("ascii", "replace").decode("ascii")
            print(safe_text, end=kwargs.get("end", "\n"),
                  file=kwargs.get("file", None), flush=kwargs.get("flush", False))


recent_exceptions = deque(maxlen=50)


def log_exception(label, e):
    safe_print(f"{label}:", e)
    tb = traceback.format_exc()[-1200:]
    safe_print(tb)
    recent_exceptions.append({
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "label": str(label),
        "error": str(e),
        "traceback": tb,
    })


def get_recent_exceptions():
    return list(recent_exceptions)


def num(value, default=0.0):
    try:
        if value is None:
            return default
        x = float(value)
        if x != x or x in (float("inf"), float("-inf")):  # NaN/inf guard, no math import needed here
            return default
        return x
    except Exception:
        return default


def integer(value, default=0):
    try:
        return int(num(value, default))
    except Exception:
        return default


def get_ist_now():
    """Returns current datetime in Indian Standard Time (UTC+5:30) regardless of host system timezone."""
    import datetime
    ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    return datetime.datetime.now(ist_tz)


def today_string():
    return get_ist_now().strftime("%Y-%m-%d")


def ist_minutes_now():
    now_ist = get_ist_now()
    return now_ist.hour * 60 + now_ist.minute


def candle_day(value):
    sec = candle_epoch_seconds(value)
    if sec is None:
        return None
    ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    try:
        return datetime.datetime.fromtimestamp(sec, tz=ist_tz).strftime("%Y-%m-%d")
    except Exception:
        return None


def is_scalping_time():
    return is_trade_time()


def timestamp_minute(ts=None):
    if ts is None:
        ts = time.time()
    return int(ts // 60)


def nse_market_open_now():
    try:
        now_ist = get_ist_now()
        if now_ist.weekday() >= 5:
            return False
        minutes = now_ist.hour * 60 + now_ist.minute
        return 9 * 60 + 15 <= minutes < 15 * 60 + 30
    except Exception:
        return False


def is_trade_time(now_ist=None, lunch_start_minutes=None, lunch_end_minutes=None,
                  trade_start_minutes=None, trade_end_minutes=None):
    try:
        if now_ist is None:
            now_ist = get_ist_now()
        if now_ist.weekday() >= 5:
            return False
        minutes = now_ist.hour * 60 + now_ist.minute
        s_min = trade_start_minutes if trade_start_minutes is not None else TRADE_START_MINUTES
        e_min = trade_end_minutes if trade_end_minutes is not None else TRADE_END_MINUTES
        l_start = lunch_start_minutes if lunch_start_minutes is not None else LUNCH_START_MINUTES
        l_end = lunch_end_minutes if lunch_end_minutes is not None else LUNCH_END_MINUTES

        allowed, _ = core.is_within_trade_window(minutes, s_min, e_min, l_start, l_end)
        return allowed
    except Exception:
        return False


# ============================================================
# EXPIRY + CHAIN + REST  (unchanged from V47.2)
# ============================================================

def get_expiry():
    safe_print("\nFinding active NIFTY expiry...")
    url = "https://api.upstox.com/v2/option/contract"
    try:
        r = requests.get(url, headers=HEADERS, params={"instrument_key": NIFTY_KEY}, timeout=10)
        safe_print("Contract API:", r.status_code)
        if r.status_code != 200:
            safe_print(r.text[:500])
            return None
        contracts = r.json().get("data", [])
        today = today_string()
        expiries = sorted(set(c.get("expiry") for c in contracts if c.get("expiry") and c.get("expiry") >= today))
        if not expiries:
            return None
        expiry = expiries[0]
        safe_print("SELECTED EXPIRY:", expiry)
        return expiry
    except Exception as e:
        log_exception("EXPIRY ERROR", e)
        return None


def get_option_chain(expiry):
    safe_print("\nLoading option chain...")
    url = "https://api.upstox.com/v2/option/chain"
    try:
        r = requests.get(url, headers=HEADERS,
                          params={"instrument_key": NIFTY_KEY, "expiry_date": expiry}, timeout=10)
        safe_print("Option Chain API:", r.status_code)
        if r.status_code != 200:
            safe_print(r.text[:500])
            return None
        chain = r.json().get("data", [])
        safe_print("Option chain strikes:", len(chain))
        return chain
    except Exception as e:
        log_exception("OPTION CHAIN ERROR", e)
        return None


def get_nifty_rest():
    url = "https://api.upstox.com/v3/market-quote/quotes"
    try:
        r = requests.get(url, headers=HEADERS, params={"instrument_key": NIFTY_KEY}, timeout=10)
        if r.status_code != 200:
            return None
        data = r.json().get("data", {})
        item = data.get(NIFTY_KEY)
        if item is None and data:
            item = list(data.values())[0]
        if not isinstance(item, dict):
            return None
        return {
            "ltp": num(item.get("last_price", item.get("ltp"))),
            "cp": num(item.get("prev_close_price", item.get("cp"))),
            "volume": integer(item.get("volume")),
            "oi": integer(item.get("oi")),
        }
    except Exception as e:
        log_exception("NIFTY REST ERROR", e)
        return None


# ============================================================
# CANDLE + HISTORY  (unchanged from V47.2)
# ============================================================

def candle_minute_from_timestamp(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            x = float(value)
            if x > 10000000000:
                x /= 1000
            return int(x // 60)
        s = str(value).strip()
        if "T" in s:
            from datetime import datetime
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return int(dt.timestamp() // 60)
        x = float(s)
        if x > 10000000000:
            x /= 1000
        return int(x // 60)
    except Exception:
        return None


def candle_epoch_seconds(value):
    """
    Converts any timestamp format (ISO string, epoch ms, epoch sec, or epoch minute)
    into standard Unix epoch seconds (integer) for lightweight-charts.
    """
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            x = float(value)
            if x > 10000000000:
                return int(x / 1000)
            if x < 100000000:
                return int(x * 60)
            return int(x)
        s = str(value).strip()
        if "T" in s:
            from datetime import datetime
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return int(dt.timestamp())
        x = float(s)
        if x > 10000000000:
            return int(x / 1000)
        if x < 100000000:
            return int(x * 60)
        return int(x)
    except Exception:
        return None


def refresh_today_intraday_history():
    global historical_last_minute, historical_candle_count, history_loaded
    safe_print("\nRefreshing CURRENT-DAY 1-minute candles...")
    url = ("https://api.upstox.com/v3/historical-candle/intraday/" +
           NIFTY_KEY.replace("|", "%7C") + "/minutes/" + str(HISTORY_INTERVAL))
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        safe_print("Intraday API:", r.status_code)
        if r.status_code != 200:
            safe_print("INTRADAY ERROR:", r.text[:500])
            return False
        candles = r.json().get("data", {}).get("candles", [])
        if not candles:
            return False

        merged = {}
        with data_lock:
            n = min(len(candle_time), len(open_history), len(high_history),
                    len(low_history), len(close_history), len(volume_history))
            for i in range(n):
                minute = candle_minute_from_timestamp(candle_time[i])
                if minute is not None:
                    merged[minute] = (candle_time[i], open_history[i], high_history[i],
                                       low_history[i], close_history[i], volume_history[i])

        current_minute = timestamp_minute()
        for c in candles:
            if not isinstance(c, list) or len(c) < 6:
                continue
            ts = c[0]
            minute = candle_minute_from_timestamp(ts)
            if minute is None or minute >= current_minute:
                continue
            op, hi, lo, cl, vol = num(c[1]), num(c[2]), num(c[3]), num(c[4]), integer(c[5])
            if cl <= 0:
                continue
            merged[minute] = (ts, op, hi, lo, cl, vol)

        ordered = sorted(merged.items(), key=lambda x: x[0])
        with data_lock:
            candle_time.clear(); open_history.clear(); high_history.clear()
            low_history.clear(); close_history.clear(); volume_history.clear()
            for _, row in ordered[-MAX_CANDLES:]:
                ts, op, hi, lo, cl, vol = row
                candle_time.append(ts); open_history.append(op); high_history.append(hi)
                low_history.append(lo); close_history.append(cl); volume_history.append(vol)
            historical_candle_count = len(close_history)
            historical_last_minute = ordered[-1][0] if ordered else None
            history_loaded = historical_candle_count >= EMA_SLOW

        safe_print("Merged completed candles:", historical_candle_count)
        return historical_candle_count > 0
    except Exception as e:
        log_exception("INTRADAY REFRESH ERROR", e)
        return False


def load_historical_data():
    global history_loaded, historical_last_minute, historical_candle_count
    safe_print("\nLoading historical NIFTY 1-minute candles...")
    import datetime
    now_ist = get_ist_now()
    to_date = now_ist.strftime("%Y-%m-%d")
    from_date = (now_ist - datetime.timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    url = ("https://api.upstox.com/v3/historical-candle/" + NIFTY_KEY.replace("|", "%7C") +
           "/minutes/" + str(HISTORY_INTERVAL) + "/" + to_date + "/" + from_date)
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        safe_print("Historical API:", r.status_code)
        if r.status_code != 200:
            safe_print(r.text[:500])
            return False
        candles = r.json().get("data", {}).get("candles", [])
        if not candles:
            return False
        try:
            candles = sorted(candles, key=lambda x: x[0])
        except Exception:
            pass
        loaded = 0
        last_minute = None
        for c in candles:
            if not isinstance(c, list) or len(c) < 6:
                continue
            op, hi, lo, cl, vol = num(c[1]), num(c[2]), num(c[3]), num(c[4]), integer(c[5])
            if cl <= 0:
                continue
            minute = candle_minute_from_timestamp(c[0])
            candle_time.append(c[0]); open_history.append(op); high_history.append(hi)
            low_history.append(lo); close_history.append(cl); volume_history.append(vol)
            if minute is not None:
                last_minute = minute
            loaded += 1
        historical_candle_count = loaded
        historical_last_minute = last_minute
        history_loaded = loaded >= EMA_SLOW
        safe_print("Historical candles loaded:", loaded)
        return loaded > 0
    except Exception as e:
        log_exception("HISTORICAL DATA ERROR", e)
        return False


def get_atm(spot):
    if num(spot) <= 0:
        return 0
    return round(spot / STRIKE_STEP) * STRIKE_STEP


def select_options(chain, atm):
    selected = []
    strikes = sorted(set(num(row.get("strike_price")) for row in chain if num(row.get("strike_price")) > 0))
    nearest = sorted(strikes, key=lambda x: abs(x - atm))[:STRIKE_RANGE]
    nearest = sorted(nearest)
    safe_print("\nSELECTED STRIKES")
    safe_print("--------------------------------")
    for row in chain:
        strike = num(row.get("strike_price"))
        if strike not in nearest:
            continue
        call = row.get("call_options", {})
        put = row.get("put_options", {})
        if isinstance(call, dict) and call.get("instrument_key"):
            selected.append({"strike": strike, "type": "CE", "key": call["instrument_key"]})
            safe_print(strike, "CE", call["instrument_key"])
        if isinstance(put, dict) and put.get("instrument_key"):
            selected.append({"strike": strike, "type": "PE", "key": put["instrument_key"]})
            safe_print(strike, "PE", put["instrument_key"])
    safe_print("--------------------------------")
    safe_print("OPTIONS:", len(selected))
    return selected


# ============================================================
# LIVE CANDLE  (unchanged from V47.2)
# ============================================================

def update_live_candle(ltp, volume=None, event_time=None):
    global historical_last_minute, last_live_minute, candle_status
    global live_tick_count, live_session_started, live_session_start_time, live_completed_candles

    if num(ltp) <= 0 or not nse_market_open_now():
        return

    live_tick_count += 1
    if not live_session_started:
        live_session_started = True
        live_session_start_time = time.time()

    minute = timestamp_minute(event_time) if event_time else timestamp_minute()

    with data_lock:
        c = current_candle
        if c["minute"] is None:
            if (historical_last_minute is not None and minute == historical_last_minute and close_history):
                c["minute"] = minute
                c["open"] = open_history[-1]
                c["high"] = max(high_history[-1], ltp)
                c["low"] = min(low_history[-1], ltp)
                c["close"] = ltp
                c["volume"] = max(volume_history[-1], integer(volume))
                open_history[-1] = c["open"]; high_history[-1] = c["high"]
                low_history[-1] = c["low"]; close_history[-1] = c["close"]; volume_history[-1] = c["volume"]
                last_live_minute = minute
                candle_status = "UPDATING HISTORICAL LAST CANDLE"
                return

            c["minute"] = minute
            c["open"] = c["high"] = c["low"] = c["close"] = ltp
            c["volume"] = integer(volume)
            last_live_minute = minute
            if historical_last_minute is None:
                candle_status = "LIVE CANDLE"
            elif minute == historical_last_minute + 1:
                candle_status = "CONTINUOUS"
            elif minute > historical_last_minute + 1:
                candle_status = "GAP DETECTED"
            else:
                candle_status = "OLDER LIVE DATA"
            return

        if minute == c["minute"]:
            c["high"] = max(c["high"], ltp); c["low"] = min(c["low"], ltp); c["close"] = ltp
            if volume is not None:
                c["volume"] = max(c["volume"], integer(volume))
            last_live_minute = minute
            candle_status = "LIVE CANDLE"
            return

        if c["close"] > 0:
            candle_time.append(c["minute"]); open_history.append(c["open"]); high_history.append(c["high"])
            low_history.append(c["low"]); close_history.append(c["close"]); volume_history.append(c["volume"])
            historical_last_minute = c["minute"]
            live_completed_candles += 1

        c["minute"] = minute
        c["open"] = c["high"] = c["low"] = c["close"] = ltp
        c["volume"] = integer(volume)
        last_live_minute = minute
        if minute == historical_last_minute + 1:
            candle_status = "CONTINUOUS"
        elif minute > historical_last_minute + 1:
            candle_status = "GAP DETECTED"
        else:
            candle_status = "OLDER LIVE DATA"


def get_indicator_series():
    with data_lock:
        closes = list(close_history); highs = list(high_history); lows = list(low_history)
        volumes = list(volume_history); times = list(candle_time)
        c = dict(current_candle); hist_last = historical_last_minute; status = candle_status

    if (c.get("minute") is not None and c.get("close", 0) > 0 and hist_last is not None and
            c["minute"] == hist_last + 1 and status in ("CONTINUOUS", "LIVE CANDLE")):
        closes.append(c["close"]); highs.append(c["high"]); lows.append(c["low"])
        volumes.append(c.get("volume", 0))
        times.append(c.get("minute"))
    return {"closes": closes, "highs": highs, "lows": lows, "volumes": volumes, "times": times}


def parse_message(message):
    if not isinstance(message, dict):
        return
    feeds = message.get("feeds")
    if not isinstance(feeds, dict):
        return
    for key, feed in feeds.items():
        if not isinstance(feed, dict):
            continue
        full = feed.get("fullFeed", {})
        if not isinstance(full, dict):
            continue
        index_feed = full.get("indexFF", {}); market_feed = full.get("marketFF", {})
        source = {}
        if isinstance(index_feed, dict):
            source.update(index_feed)
        if isinstance(market_feed, dict):
            source.update(market_feed)
        if not source:
            continue

        with data_lock:
            old = live_data.get(key, {}).copy()

        ltpc = source.get("ltpc", {})
        if not isinstance(ltpc, dict):
            ltpc = {}
        ltp = num(ltpc.get("ltp")); cp = num(ltpc.get("cp"))
        if ltp > 0:
            old["ltp"] = ltp
        if cp > 0:
            old["cp"] = cp

        market_level = source.get("marketLevel", {})
        if isinstance(market_level, dict):
            quotes = market_level.get("bidAskQuote", [])
            if isinstance(quotes, list) and quotes:
                q = quotes[0]
                if isinstance(q, dict):
                    if num(q.get("bidP")) > 0:
                        old["bid"] = num(q.get("bidP"))
                    if num(q.get("askP")) > 0:
                        old["ask"] = num(q.get("askP"))
                    if integer(q.get("bidQ")) > 0:
                        old["bid_qty"] = integer(q.get("bidQ"))
                    if integer(q.get("askQ")) > 0:
                        old["ask_qty"] = integer(q.get("askQ"))

        greeks = source.get("optionGreeks", {})
        iv_new = None
        if isinstance(greeks, dict):
            old["delta"] = num(greeks.get("delta"), old.get("delta", 0))
            old["gamma"] = num(greeks.get("gamma"), old.get("gamma", 0))
            old["theta"] = num(greeks.get("theta"), old.get("theta", 0))
            old["vega"] = num(greeks.get("vega"), old.get("vega", 0))
            iv_new = num(greeks.get("iv"), old.get("iv", 0))
            old["iv"] = iv_new

        oi = integer(source.get("oi")); volume = integer(source.get("vtt"))
        buy_qty = integer(source.get("tbq")); sell_qty = integer(source.get("tsq"))
        if oi > 0:
            old["oi"] = oi
        if volume > 0:
            old["volume"] = volume
        if buy_qty > 0:
            old["buy_qty"] = buy_qty
        if sell_qty > 0:
            old["sell_qty"] = sell_qty

        feed_time = ltpc.get("ltt") or source.get("ltt") or source.get("timestamp")
        if feed_time:
            old["timestamp"] = feed_time

        with data_lock:
            live_data[key] = old
            # IV history feeds the pre-entry IV-percentile filter. This
            # dict is written here (WebSocket thread) and read from the
            # display thread at trade entry, so it needs the same lock.
            if iv_new and iv_new > 0:
                option_iv_history.setdefault(key, deque(maxlen=IV_HISTORY_LEN)).append(iv_new)

        if key == NIFTY_KEY and ltp > 0:
            update_live_candle(
                ltp, volume=old.get("volume"),
                event_time=(num(feed_time) / 1000 if num(feed_time) > 10000000000
                            else num(feed_time) if num(feed_time) > 0 else None)
            )


# ============================================================
# WEBSOCKET  (unchanged from V47.2)
# ============================================================

def on_open(*args):
    global ws_connected, ws_subscribed, ws_last_open_time, ws_last_error
    ws_connected = True; ws_subscribed = False; ws_last_open_time = time.time(); ws_last_error = None
    safe_print("\n======================================"); safe_print("WEBSOCKET CONNECTED")
    keys = [NIFTY_KEY]
    for item in selected_strikes:
        if item["key"] not in keys:
            keys.append(item["key"])
    safe_print("SUBSCRIBING:", len(keys), "INSTRUMENTS")
    try:
        streamer.subscribe(keys, "full")
        ws_subscribed = True
        safe_print("SUBSCRIPTION SENT")
    except Exception as e:
        ws_subscribed = False
        ws_last_error = str(e)
        log_exception("SUBSCRIBE ERROR", e)


def on_message(message):
    try:
        parse_message(message)
    except Exception as e:
        log_exception("MESSAGE PARSER ERROR", e)


def on_error(error):
    global ws_last_error
    ws_last_error = str(error)
    safe_print("\nWEBSOCKET ERROR:", error)


def on_close(*args):
    global ws_connected, ws_subscribed, ws_last_close_time
    ws_connected = False; ws_subscribed = False; ws_last_close_time = time.time()
    safe_print("\nWEBSOCKET CLOSED")


def on_reconnecting(*args):
    global ws_reconnect_count, ws_last_reconnecting_time
    ws_reconnect_count += 1; ws_last_reconnecting_time = time.time()
    safe_print("\nWEBSOCKET RECONNECTING:", ws_reconnect_count)


def on_auto_reconnect_stopped(*args):
    safe_print("\nWEBSOCKET AUTO-RECONNECT STOPPED")


def websocket_connect_worker():
    global ws_connect_attempts, ws_last_error
    ws_connect_attempts += 1
    safe_print("WS CONNECT THREAD STARTED | ATTEMPT:", ws_connect_attempts)
    try:
        if streamer is not None:
            streamer.connect()
            safe_print("WS CONNECT CALL RETURNED")
    except Exception as e:
        ws_last_error = str(e)
        log_exception("WS CONNECT THREAD ERROR", e)


def update_options_quotes_rest():
    """Fetches quotes for selected option strikes via REST when WebSocket is inactive or in fallback."""
    global selected_strikes
    if not selected_strikes:
        return
    keys = [s["key"] for s in selected_strikes if s.get("key")]
    if not keys:
        return
    url = "https://api.upstox.com/v3/market-quote/quotes"
    try:
        chunk = ",".join(keys[:100])
        r = requests.get(url, headers=HEADERS, params={"instrument_key": chunk}, timeout=8)
        if r.status_code == 200:
            data = r.json().get("data", {})
            for key, quote in data.items():
                if not isinstance(quote, dict):
                    continue
                norm_key = key.replace(":", "|")
                with data_lock:
                    old = live_data.get(norm_key, {}).copy()
                    ltp = num(quote.get("last_price", quote.get("ltp")))
                    if ltp > 0:
                        old["ltp"] = ltp
                    cp = num(quote.get("prev_close_price", quote.get("cp")))
                    if cp > 0:
                        old["cp"] = cp
                    vol = integer(quote.get("volume"))
                    if vol > 0:
                        old["volume"] = vol
                    oi = integer(quote.get("oi"))
                    if oi > 0:
                        old["oi"] = oi
                    depth = quote.get("depth", {})
                    if isinstance(depth, dict):
                        bids = depth.get("buy", [])
                        asks = depth.get("sell", [])
                        if bids and isinstance(bids, list) and isinstance(bids[0], dict):
                            old["bid"] = num(bids[0].get("price"))
                            old["bid_qty"] = integer(bids[0].get("quantity"))
                        if asks and isinstance(asks, list) and isinstance(asks[0], dict):
                            old["ask"] = num(asks[0].get("price"))
                            old["ask_qty"] = integer(asks[0].get("quantity"))
                    live_data[norm_key] = old
                    live_data[key] = old
    except Exception as e:
        log_exception("OPTION REST QUOTES ERROR", e)


def rest_loop():
    global selected_expiry, full_chain, selected_strikes, last_atm_used
    while running:
        try:
            # 1. Discover expiry / chain if not yet loaded
            if not selected_expiry:
                selected_expiry = get_expiry()
            if selected_expiry and not full_chain:
                full_chain = get_option_chain(selected_expiry)

            # 2. Query spot NIFTY quote
            data = get_nifty_rest()
            if data and data["ltp"] > 0:
                with data_lock:
                    old = live_data.get(NIFTY_KEY, {}).copy()
                    old["ltp"] = data["ltp"]
                    if data["cp"] > 0:
                        old["cp"] = data["cp"]
                    if data["volume"] > 0:
                        old["volume"] = data["volume"]
                    if data["oi"] > 0:
                        old["oi"] = data["oi"]
                    live_data[NIFTY_KEY] = old

                # Form candles via REST ticks if WebSocket ticks are not active
                if not ws_connected or candle_status in ("WAITING", "GAP DETECTED"):
                    update_live_candle(data["ltp"], volume=data.get("volume"))

                # Initialize strikes if chain exists and strikes are empty
                if not selected_strikes and full_chain:
                    atm = get_atm(data["ltp"])
                    last_atm_used = atm
                    selected_strikes = select_options(full_chain, atm)

            # 3. If WebSocket is not connected or streaming, fetch option quotes via REST
            if not ws_connected and selected_strikes:
                update_options_quotes_rest()

        except Exception as e:
            log_exception("REST LOOP ERROR", e)
        time.sleep(REST_SECONDS)


# ============================================================
# INDICATOR / SIGNAL WRAPPERS
# (thin glue: pull live state, hand off to nifty_algo_core's
#  pure functions, which is what makes the core testable/backtestable)
# ============================================================

def compute_technical(s=None):
    series = s or get_indicator_series()
    return core.technical_score(series["closes"], series["highs"], series["lows"],
                                 ema_fast=EMA_FAST, ema_slow=EMA_SLOW,
                                 rsi_length=RSI_LENGTH, atr_length=ATR_LENGTH,
                                 adx_length=ADX_LENGTH, min_adx=MIN_ADX_FOR_TREND_SIGNAL)


def compute_momentum(s=None):
    series = s or get_indicator_series()
    return core.momentum_score(series["closes"], rsi_length=RSI_LENGTH)


def compute_htf_trend(factor=None, s=None):
    f = factor if factor is not None else HTF_FACTOR
    series = s or get_indicator_series()
    return core.higher_timeframe_trend(series["highs"], series["lows"], series["closes"],
                                        factor=f, ema_fast=EMA_FAST, ema_slow=EMA_SLOW)


def compute_vwap(s=None):
    series = s or get_indicator_series()
    highs = series.get("highs", [])
    lows = series.get("lows", [])
    closes = series.get("closes", [])
    volumes = series.get("volumes", [])
    times = series.get("times", [])

    if ACTIVE_STRATEGY_PROFILE == "SCALP":
        # Session VWAP: filter down to candles whose IST calendar day equals today
        today_date = today_string()
        if times and len(times) == len(closes):
            today_indices = []
            for i, t in enumerate(times):
                if candle_day(t) == today_date:
                    today_indices.append(i)
            if today_indices:
                highs = [highs[i] for i in today_indices]
                lows = [lows[i] for i in today_indices]
                closes = [closes[i] for i in today_indices]
                volumes = [volumes[i] for i in today_indices] if volumes else []
        return core.calculate_session_vwap(highs, lows, closes, volumes, use_volume=bool(VWAP_USE_VOLUME))
    else:
        return core.calculate_vwap(highs, lows, closes, volumes)


def compute_option_pressure(update_prev_tick=True):
    """
    Aggregates CE/PE totals across selected_strikes, then delegates the
    scoring math to core.option_pressure_score(). This is the ONE OI/price
    delta tracker (option_prev_tick / option_session_baseline).
    """
    ce_oi = pe_oi = ce_volume = pe_volume = 0
    ce_buy = pe_buy = ce_sell = pe_sell = 0
    ce_price_change = pe_price_change = 0.0
    ce_oi_change = pe_oi_change = 0
    ce_ivs = []
    pe_ivs = []
    live_count = 0

    today_str = today_string()

    # Reset baseline if stored date != today
    for k in list(option_session_baseline.keys()):
        if option_session_baseline[k].get("date") != today_str:
            del option_session_baseline[k]

    with data_lock:
        snapshot = [(item, live_data.get(item["key"], {}).copy()) for item in selected_strikes]

    for item, data in snapshot:
        key = item["key"]; typ = item["type"]
        ltp = num(data.get("ltp")); oi = integer(data.get("oi"))
        volume = integer(data.get("volume"))
        buy_qty = integer(data.get("buy_qty")); sell_qty = integer(data.get("sell_qty"))
        iv = num(data.get("iv"))
        if ltp > 0:
            live_count += 1
        if iv > 0:
            if typ == "CE":
                ce_ivs.append(iv)
            else:
                pe_ivs.append(iv)

        prev = option_prev_tick.get(key)
        price_delta = (ltp - num(prev.get("ltp"))) if prev and ltp > 0 and num(prev.get("ltp")) > 0 else 0.0

        if key not in option_session_baseline and oi > 0:
            option_session_baseline[key] = {"oi": oi, "volume": volume, "date": today_str}

        base_oi = option_session_baseline.get(key, {}).get("oi", oi)
        oi_delta = oi - base_oi

        if typ == "CE":
            ce_oi += oi; ce_volume += volume; ce_buy += buy_qty; ce_sell += sell_qty
            ce_price_change += price_delta
            ce_oi_change += oi_delta
        else:
            pe_oi += oi; pe_volume += volume; pe_buy += buy_qty; pe_sell += sell_qty
            pe_price_change += price_delta
            pe_oi_change += oi_delta

        if update_prev_tick:
            option_prev_tick[key] = {"ltp": ltp, "oi": oi, "volume": volume}

    if ACTIVE_STRATEGY_PROFILE == "SCALP":
        result = core.option_pressure_score(
            ce_oi, pe_oi, ce_volume, pe_volume,
            ce_buy, pe_buy, ce_sell, pe_sell,
            ce_price_change, pe_price_change,
            ce_oi_change=ce_oi_change, pe_oi_change=pe_oi_change,
        )
    else:
        result = core.option_pressure_score(
            ce_oi, pe_oi, ce_volume, pe_volume,
            ce_buy, pe_buy, ce_sell, pe_sell,
            ce_price_change, pe_price_change,
        )
    avg_ce_iv = (sum(ce_ivs) / len(ce_ivs)) if ce_ivs else 0.0
    avg_pe_iv = (sum(pe_ivs) / len(pe_ivs)) if pe_ivs else 0.0
    # Normalized IV skew (-100 to 100)
    iv_skew = max(-100.0, min(100.0, (avg_pe_iv - avg_ce_iv) * 10.0))
    result["iv_skew"] = round(iv_skew, 2)
    result["avg_ce_iv"] = round(avg_ce_iv, 2)
    result["avg_pe_iv"] = round(avg_pe_iv, 2)
    result["live_count"] = live_count
    return result


def live_signal_ready():
    with data_lock:
        c = dict(current_candle); status = candle_status
        ticks = live_tick_count; started = live_session_started
        started_at = live_session_start_time; hist_minute = historical_last_minute

    if not ws_connected:
        return False, "WAIT: WEBSOCKET DISCONNECTED"
    if not ws_subscribed:
        return False, "WAIT: WEBSOCKET NOT SUBSCRIBED"

    live_min = c.get("minute")
    if live_min is None or num(c.get("close", 0)) <= 0:
        return False, "NO LIVE CANDLE"
    if status == "OLDER LIVE DATA":
        return False, "LIVE TIMESTAMP OLDER THAN HISTORY"
    if hist_minute is None or live_min > hist_minute + 1:
        return False, "WAIT: HISTORICAL/LIVE CANDLE GAP"
    if not is_trade_time():
        now_ist = get_ist_now()
        minutes = now_ist.hour * 60 + now_ist.minute
        if LUNCH_START_MINUTES is not None and LUNCH_END_MINUTES is not None and LUNCH_START_MINUTES <= minutes <= LUNCH_END_MINUTES:
            return False, f"LUNCH HOUR EXCLUSION ({LUNCH_START_STR}-{LUNCH_END_STR})"
        return False, f"OUTSIDE TRADE WINDOW ({TRADE_START_STR}-{TRADE_END_STR})"

    elapsed = 0.0
    if started and started_at is not None:
        elapsed = max(0.0, time.time() - started_at)
    if ticks < LIVE_WARMUP_TICKS and elapsed < LIVE_WARMUP_SECONDS:
        return False, f"LIVE WARMUP {ticks}/{LIVE_WARMUP_TICKS}"

    return True, "LIVE DATA READY"


def generate_signal(spot=None):
    global last_signal_audit
    snapshot = get_indicator_series()
    ready, readiness_reason = live_signal_ready()
    if not ready:
        tech = compute_technical(s=snapshot)
        mom = compute_momentum(s=snapshot)
        opts = compute_option_pressure()
        htf = compute_htf_trend(factor=5, s=snapshot)
        htf_3m = compute_htf_trend(factor=3, s=snapshot) if HTF_VETO_MODE == "both_tf" else "NEUTRAL"
        epm = core.epm_score(
            volume_score=opts.get("volume_score", 0.0),
            iv_skew=opts.get("iv_skew", 0.0),
            underlying_trend_score=tech.get("score", 0.0),
        )
        result = {
            "signal": "WAIT", "confidence": 0.0, "reason": readiness_reason,
            "technical": tech, "momentum": mom,
            "options": opts, "htf_trend": htf,
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        if HTF_VETO_MODE == "both_tf":
            result["htf_trend_3m"] = htf_3m
        last_signal_audit = {
            "signal": result["signal"], "confidence": 0.0,
            "reason": result.get("reason", ""), "timestamp": get_ist_now().strftime("%H:%M:%S"),
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        log_signal_to_csv(result, spot)
        return result

    technical = compute_technical(s=snapshot)
    momentum = compute_momentum(s=snapshot)
    options = compute_option_pressure()
    htf_trend = compute_htf_trend(factor=5, s=snapshot)
    htf_trend_3m = compute_htf_trend(factor=3, s=snapshot) if HTF_VETO_MODE == "both_tf" else "NEUTRAL"
    epm = core.epm_score(
        volume_score=options.get("volume_score", 0.0),
        iv_skew=options.get("iv_skew", 0.0),
        underlying_trend_score=technical.get("score", 0.0),
    )

    if not technical.get("ready"):
        result = {
            "signal": "WAIT", "confidence": 0.0, "reason": "Technical history not ready",
            "technical": technical, "momentum": momentum, "options": options, "htf_trend": htf_trend,
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        if HTF_VETO_MODE == "both_tf":
            result["htf_trend_3m"] = htf_trend_3m
        last_signal_audit = {
            "signal": result["signal"], "confidence": 0.0,
            "reason": result.get("reason", ""), "timestamp": get_ist_now().strftime("%H:%M:%S"),
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        log_signal_to_csv(result, spot)
        return result

    atr_pct = technical.get("atr_pct")
    if atr_pct is not None and atr_pct < ATR_PCT_MIN:
        result = {
            "signal": "WAIT", "confidence": 0.0,
            "reason": f"Low volatility filter (ATR {atr_pct:.4f}% of spot < {ATR_PCT_MIN}%)",
            "technical": technical, "momentum": momentum, "options": options, "htf_trend": htf_trend,
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        if HTF_VETO_MODE == "both_tf":
            result["htf_trend_3m"] = htf_trend_3m
        last_signal_audit = {
            "signal": result["signal"], "confidence": 0.0,
            "reason": result.get("reason", ""), "timestamp": get_ist_now().strftime("%H:%M:%S"),
            "epm": epm,
            "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        }
        log_signal_to_csv(result, spot)
        return result

    # VWAP-stretch filter (engaged if configured in active profile, e.g. SCALP)
    if VWAP_STRETCH_ATR is not None:
        vwap = compute_vwap(s=snapshot)
        curr_spot = spot if (spot is not None and spot > 0) else (snapshot["closes"][-1] if snapshot.get("closes") else 0.0)
        atr = technical.get("atr")
        is_stretched, _ = core.check_vwap_stretch(curr_spot, vwap, atr, VWAP_STRETCH_ATR)
        if is_stretched:
            result = {
                "signal": "WAIT", "confidence": 0.0, "reason": "VWAP STRETCHED",
                "technical": technical, "momentum": momentum, "options": options,
                "htf_trend": htf_trend, "epm": epm, "vwap": vwap,
                "strategy_profile": ACTIVE_STRATEGY_PROFILE,
            }
            if HTF_VETO_MODE == "both_tf":
                result["htf_trend_3m"] = htf_trend_3m
            last_signal_audit = {
                "signal": result["signal"], "confidence": 0.0,
                "reason": result.get("reason", ""), "timestamp": get_ist_now().strftime("%H:%M:%S"),
                "epm": epm,
                "strategy_profile": ACTIVE_STRATEGY_PROFILE,
            }
            log_signal_to_csv(result, spot)
            return result

    decision = core.signal_decision(
        technical, momentum, options,
        min_direction_score=MIN_DIRECTION_SCORE,
        confidence_threshold=CONFIDENCE_THRESHOLD,
        min_adx_for_trend_signal=MIN_ADX_FOR_TREND_SIGNAL,
        require_htf_agreement=REQUIRE_HTF_AGREEMENT,
        htf_trend=htf_trend,
        epm=epm,
        htf_trend_3m=htf_trend_3m,
        htf_veto_mode=HTF_VETO_MODE,
    )
    result = dict(decision)
    result.update({
        "technical": technical, "momentum": momentum,
        "options": options, "htf_trend": htf_trend,
        "epm": epm,
        "strategy_profile": ACTIVE_STRATEGY_PROFILE,
    })
    if HTF_VETO_MODE == "both_tf":
        result["htf_trend_3m"] = htf_trend_3m

    last_signal_audit = {
        "signal": result["signal"], "confidence": result.get("confidence", 0.0),
        "reason": result.get("reason", ""), "timestamp": get_ist_now().strftime("%H:%M:%S"),
        "epm": epm,
        "strategy_profile": ACTIVE_STRATEGY_PROFILE,
    }
    log_signal_to_csv(result, spot)
    return result


# ============================================================
# RISK STATE + CSV PERSISTENCE
# ============================================================

def reset_daily_state_if_new_day():
    global daily_pnl, trades_today, consecutive_losses, cooldown_until, current_trade_date
    global scalp_reentry_cooldown_until, scalp_last_closed_signal, scalp_reentry_armed
    today = today_string()
    if current_trade_date != today:
        current_trade_date = today
        daily_pnl = 0.0
        trades_today = 0
        consecutive_losses = 0
        cooldown_until = None
        scalp_reentry_cooldown_until = 0.0
        scalp_last_closed_signal = None
        scalp_reentry_armed = True
        safe_print("NEW TRADING DAY -- risk counters reset:", today)


def _append_csv(path, fieldnames, row):
    file_exists = os.path.isfile(path)
    try:
        with open(path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        safe_print("CSV LOG ERROR:", path, e)


SIGNAL_FIELDS = ["timestamp", "spot", "signal", "confidence", "reason",
                  "technical_score", "trend", "trend_strength", "adx",
                  "momentum_score", "option_score", "option_bias",
                  "htf_trend", "atr_pct", "epm_score", "epm_bias", "strategy_profile"]


def log_signal_to_csv(result, spot):
    global _last_logged_signal_key, _last_logged_signal_time
    sig = result.get("signal")
    reason = result.get("reason")
    now = time.time()
    current_key = (sig, reason)
    interval = SIGNALS_LOG_INTERVAL_SECONDS if SIGNALS_LOG_INTERVAL_SECONDS is not None else 60
    if current_key == _last_logged_signal_key and (now - _last_logged_signal_time) < interval:
        return
    _last_logged_signal_key = current_key
    _last_logged_signal_time = now

    technical = result.get("technical", {}) or {}
    momentum = result.get("momentum", {}) or {}
    options = result.get("options", {}) or {}
    epm = result.get("epm", {}) or {}
    row = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "spot": spot,
        "signal": result.get("signal"),
        "confidence": round(num(result.get("confidence")), 2),
        "reason": result.get("reason"),
        "technical_score": technical.get("score"),
        "trend": technical.get("trend"),
        "trend_strength": technical.get("trend_strength"),
        "adx": technical.get("adx"),
        "momentum_score": momentum.get("score"),
        "option_score": options.get("score"),
        "option_bias": options.get("bias"),
        "htf_trend": result.get("htf_trend"),
        "atr_pct": technical.get("atr_pct"),
        "epm_score": epm.get("score") if isinstance(epm, dict) else None,
        "epm_bias": epm.get("bias") if isinstance(epm, dict) else None,
        "strategy_profile": result.get("strategy_profile", ACTIVE_STRATEGY_PROFILE),
    }
    _append_csv(SIGNALS_LOG_PATH, SIGNAL_FIELDS, row)


TRADE_FIELDS = [
    "date", "entry_time", "exit_time", "signal", "direction", "strike", "type",
    "entry", "exit", "sl_initial", "sl", "target", "lots",
    "gross", "gross_pnl", "cost", "net", "net_pnl",
    "reason", "exit_reason", "confidence", "iv_percentile_at_entry",
    "held_seconds", "atr_used", "option_delta",
    "used_ltp_fallback_entry", "used_ltp_fallback_exit", "strategy_profile"
]


def log_trade_to_csv(record):
    row = {k: record.get(k) for k in TRADE_FIELDS}
    if not row.get("date"):
        row["date"] = record.get("date") or today_string()
    if row.get("gross") is None:
        row["gross"] = record.get("gross_pnl")
    if row.get("net") is None:
        row["net"] = record.get("net_pnl")
    if row.get("reason") is None:
        row["reason"] = record.get("exit_reason")
    if row.get("sl_initial") is None:
        row["sl_initial"] = record.get("sl_initial") or record.get("sl")
    if not row.get("strategy_profile"):
        row["strategy_profile"] = record.get("strategy_profile", ACTIVE_STRATEGY_PROFILE)
    _append_csv(TRADES_LOG_PATH, TRADE_FIELDS, row)


def save_open_trade(trade=None):
    """
    Atomically saves open paper trade state to OPEN_TRADE_PATH using a temporary file
    and os.replace to prevent corrupt JSON on mid-write crashes.
    """
    global paper_trade
    t = trade if trade is not None else paper_trade
    if t is None:
        clear_open_trade()
        return
    try:
        dir_name = os.path.dirname(os.path.abspath(OPEN_TRADE_PATH))
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        temp_path = os.path.join(dir_name or ".", f".open_trade_{os.getpid()}_{time.time()}.tmp")
        data_str = json.dumps(t, indent=2)
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(data_str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, OPEN_TRADE_PATH)
    except Exception as e:
        safe_print(f"ERROR saving open trade to {OPEN_TRADE_PATH}: {e}")


def clear_open_trade():
    """
    Removes open_trade.json when position is closed.
    """
    try:
        if os.path.exists(OPEN_TRADE_PATH):
            os.remove(OPEN_TRADE_PATH)
    except Exception as e:
        safe_print(f"ERROR clearing open trade file: {e}")


def _finalize_stale_trade(stale_trade):
    """
    Force-closes a position left open from a PRIOR calendar day at its last known mark price,
    tagged reason 'STALE RESTART', without modifying today's counters.
    """
    try:
        entry = num(stale_trade.get("entry", 0.0))
        highest = num(stale_trade.get("highest", entry))
        exit_price = highest if highest > 0 else entry
        lots = int(stale_trade.get("lots", 1))
        gross_pnl = (exit_price - entry) * LOT_SIZE * lots
        cost, _ = core.estimate_option_trade_cost(entry, exit_price, LOT_SIZE, lots)
        net_pnl = gross_pnl - cost
        held_seconds = max(0, int(time.time() - num(stale_trade.get("entry_timestamp", time.time()))))

        record = dict(stale_trade)
        record.update({
            "date": stale_trade.get("date", today_string()),
            "exit": exit_price,
            "exit_reason": "STALE RESTART",
            "reason": "STALE RESTART",
            "gross": gross_pnl,
            "gross_pnl": gross_pnl,
            "cost": cost,
            "net": net_pnl,
            "net_pnl": net_pnl,
            "exit_time": "15:30:00",
            "used_ltp_fallback_exit": True,
            "sl_initial": stale_trade.get("sl_initial", stale_trade.get("sl")),
            "held_seconds": held_seconds,
        })
        log_trade_to_csv(record)
        paper_trades.append(record)
        clear_open_trade()
        safe_print(f"CRASH RECOVERY: Finalized stale prior-day trade ({stale_trade.get('strike')} {stale_trade.get('type')}) as STALE RESTART")
    except Exception as e:
        safe_print(f"ERROR finalizing stale trade: {e}")


def restore_open_trade():
    """
    Restores open_trade.json on startup if present.
    Ensures idempotency against mid-close crash duplication (Part B #5):
    if trades_log.csv for today already contains a matching closed trade
    (same date + entry_time + strike + type + signal), the JSON is treated as stale,
    cleared, and paper_trade stays None.
    Also handles missing 'risk' field with safe fallback (Part B #6).
    """
    global paper_trade
    if not os.path.exists(OPEN_TRADE_PATH):
        return None

    try:
        with open(OPEN_TRADE_PATH, "r", encoding="utf-8") as f:
            trade = json.load(f)
    except Exception as e:
        safe_print(f"CRASH RECOVERY: Corrupt open_trade.json ({e}). Clearing.")
        clear_open_trade()
        return None

    if not isinstance(trade, dict) or "strike" not in trade:
        clear_open_trade()
        return None

    # Safe fallback for missing 'risk' (Part B #6)
    if trade.get("risk") is None or num(trade.get("risk")) <= 0:
        atr_used = num(trade.get("atr_used", 8.0))
        prof = trade.get("strategy_profile", ACTIVE_STRATEGY_PROFILE)
        mult = ATR_SL_MULTIPLIER if prof == ACTIVE_STRATEGY_PROFILE else (1.0 if prof == "SCALP" else 1.2)
        trade["risk"] = atr_used * mult

    # Check calendar day: if left from prior day, force close as STALE RESTART without touching today's counters
    trade_date = trade.get("date")
    if not trade_date:
        entry_ts = trade.get("entry_timestamp")
        if entry_ts:
            trade_date = candle_day(entry_ts) or today_string()
        else:
            trade_date = today_string()
        trade["date"] = trade_date

    if trade_date < today_string():
        _finalize_stale_trade(trade)
        paper_trade = None
        return None

    # Idempotency check against today's trades_log.csv (Part B #5)
    if os.path.exists(TRADES_LOG_PATH):
        try:
            with open(TRADES_LOG_PATH, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if (row.get("date") == trade.get("date") and
                        row.get("entry_time") == trade.get("entry_time") and
                        str(row.get("strike")) == str(trade.get("strike")) and
                        str(row.get("type")) == str(trade.get("type")) and
                        str(row.get("signal")) == str(trade.get("signal"))):
                        safe_print("CRASH RECOVERY: Found matching closed trade in trades_log.csv; open_trade.json is stale after crash. Clearing.")
                        clear_open_trade()
                        paper_trade = None
                        return None
        except Exception as e:
            safe_print(f"WARNING: Error checking trades_log.csv for duplicates: {e}")

    paper_trade = trade
    safe_print(f"CRASH RECOVERY: Restored open {trade.get('signal')} position ({trade.get('strike')} {trade.get('type')})")
    return paper_trade


def restore_today_state():
    """
    Rebuilds all-time statistics, today's P&L, trade count, and loss streak from trades_log.csv on startup.
    Then restores any in-flight open position via restore_open_trade().
    """
    global daily_pnl, trades_today, consecutive_losses, current_trading_day
    current_trading_day = today_string()
    today_pnl = 0.0
    today_trades = 0
    today_losses = 0

    if os.path.exists(TRADES_LOG_PATH):
        try:
            with open(TRADES_LOG_PATH, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    net = num(row.get("net", row.get("net_pnl", 0.0)))
                    gross = num(row.get("gross", row.get("gross_pnl", 0.0)))
                    cost = num(row.get("cost", 0.0))

                    paper_trade_stats["closed"] += 1
                    paper_trade_stats["gross_pnl"] += gross
                    paper_trade_stats["net_pnl"] += net
                    paper_trade_stats["total_cost"] += cost
                    if net > 0:
                        paper_trade_stats["wins"] += 1
                    else:
                        paper_trade_stats["losses"] += 1

                    row_date = row.get("date", "")
                    if row_date == current_trading_day:
                        today_pnl += net
                        today_trades += 1
                        if net > 0:
                            today_losses = 0
                        else:
                            today_losses += 1
        except Exception as e:
            safe_print(f"WARNING: Error restoring state from {TRADES_LOG_PATH}: {e}")

    daily_pnl = today_pnl
    trades_today = today_trades
    consecutive_losses = today_losses

    restored = restore_open_trade()
    if restored is not None:
        trades_today += 1


# ============================================================
# PAPER TRADE ENGINE
# ============================================================

def place_real_order(*args, **kwargs):
    """
    NOT IMPLEMENTED. Deliberately.

    Real order placement needs to be built and tested against Upstox's
    specific order-placement API, wired through the broker-approved,
    SEBI-compliant access path (static IP whitelisting, OAuth, mandatory
    2FA, daily session expiry, unique algo order-ID tagging -- see the
    retail algo-trading framework that took full effect 1 April 2026),
    and validated with tiny size in a monitored live setting before it's
    trusted with real capital. None of that can be responsibly written
    and shipped sight-unseen in this file. Wire this in only after the
    paper-trading numbers above look solid across many weeks and
    multiple market regimes -- and after you've built it against the
    actual current Upstox order API docs.
    """
    raise NotImplementedError("Real order placement is not implemented in this script.")


def select_trade_option(signal, spot):
    atm = get_atm(spot)
    desired_type = "CE" if signal == "BUY CALL" else "PE" if signal == "BUY PUT" else None
    if not desired_type:
        return None

    candidates = []
    for item in selected_strikes:
        if item["type"] != desired_type:
            continue
        with data_lock:
            data = live_data.get(item["key"], {}).copy()
        vol = integer(data.get("volume")); oi = integer(data.get("oi")); ltp = num(data.get("ltp"))
        bid = num(data.get("bid")); ask = num(data.get("ask"))
        if ltp <= 0:
            continue
        # Liquidity/spread check -- V47.2 never looked at spread at all.
        if bid > 0 and ask > 0:
            spread_pct = (ask - bid) / ltp * 100.0 if ltp > 0 else 999
            if spread_pct > 8.0:   # skip strikes with an unreasonably wide quoted spread
                continue
            if MAX_SPREAD_PCT is not None and not core.is_spread_acceptable(bid, ask, ltp=ltp, spread_pct_max=MAX_SPREAD_PCT):
                continue
        distance = abs(item["strike"] - atm)
        score = (vol * 0.6 + oi * 0.3) - (distance * 2)
        candidates.append((score, distance, item))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1]))
    return candidates[0][2]


def open_paper_trade(signal, confidence, spot, technical):
    global paper_trade, trades_today

    allowed, reason = core.should_trade_now(
        daily_pnl=daily_pnl, max_daily_loss=MAX_DAILY_LOSS, daily_profit_lock=DAILY_PROFIT_LOCK,
        trades_today=trades_today, max_trades_per_day=MAX_TRADES_PER_DAY,
        consecutive_losses=consecutive_losses, max_consecutive_losses=MAX_CONSECUTIVE_LOSSES,
        cooldown_until=cooldown_until, now=time.time(),
    )
    if not allowed:
        return None, reason

    # Scalp re-entry cooldown & anti-whipsaw checks
    if ACTIVE_STRATEGY_PROFILE == "SCALP":
        if time.time() < scalp_reentry_cooldown_until:
            rem = int(scalp_reentry_cooldown_until - time.time())
            return None, f"Re-entry cooldown active ({rem}s remaining)"
        if not scalp_reentry_armed:
            return None, f"Anti-whipsaw filter: signal must change away from {scalp_last_closed_signal} or WAIT before re-arming"

    # Scalp expiry-day handling: requires confidence >= threshold + bonus
    is_expiry_day = (selected_expiry is not None and str(selected_expiry).strip() == today_string())
    if ACTIVE_STRATEGY_PROFILE == "SCALP" and is_expiry_day:
        req_conf = CONFIDENCE_THRESHOLD + EXPIRY_DAY_CONF_BONUS
        if confidence < req_conf:
            return None, f"Expiry day confidence requirement not met ({confidence:.1f}% < {req_conf:.1f}% required)"

    option = select_trade_option(signal, spot)
    if option is None:
        return None, "No liquid option candidate found"

    with data_lock:
        data = live_data.get(option["key"], {}).copy()

    ask = num(data.get("ask")); ltp = num(data.get("ltp"))
    entry_price = ask if ask > 0 else ltp
    if entry_price <= 0:
        return None, "No valid entry price (no ask/ltp)"
    used_ltp_fallback_entry = ask <= 0

    iv_now = num(data.get("iv"))
    with data_lock:
        hist = list(option_iv_history.get(option["key"], []))
    iv_pct = core.iv_percentile(iv_now, hist)
    if iv_pct is not None and iv_pct > IV_PERCENTILE_MAX:
        return None, f"Skipped: option IV percentile {iv_pct:.0f} > {IV_PERCENTILE_MAX} (premium looks rich right now)"

    atr = technical.get("atr")
    if atr is None or atr <= 0:
        atr = 8.0
    option_delta = num(data.get("delta"))
    stop_target = core.delta_adjusted_option_stop_target(
        atr, option_delta, sl_multiplier=ATR_SL_MULTIPLIER, target_multiplier=ATR_TARGET_MULTIPLIER,
    )
    sl = entry_price - stop_target["sl_distance"]
    target = entry_price + stop_target["target_distance"]
    if sl <= 0:
        sl = entry_price * 0.85

    lots = core.position_size(CAPITAL, RISK_PER_TRADE_PCT, entry_price, sl, LOT_SIZE, MAX_LOTS_PER_TRADE)
    if lots <= 0:
        if not REAL_ORDER:
            lots = 1
        else:
            return None, "Position sizing returned 0 lots (risk budget too small for this stop distance)"

    # Scalp expiry-day sizing: 50% lot size (min 1 lot)
    if ACTIVE_STRATEGY_PROFILE == "SCALP" and is_expiry_day:
        lots = max(1, int(lots * EXPIRY_DAY_SIZE_FACTOR))

    if REAL_ORDER:
        place_real_order(option, entry_price, lots)  # will raise -- see docstring

    sl_distance = stop_target["sl_distance"]
    risk = sl_distance

    paper_trade = {
        "signal": signal, "direction": "CALL" if signal == "BUY CALL" else "PUT",
        "strike": option["strike"], "type": option["type"], "key": option["key"],
        "entry": entry_price, "sl": sl, "target": target,
        "sl_initial": sl, "risk": risk,
        "atr_used": stop_target["option_atr"], "option_delta": option_delta,
        "lots": lots, "highest": entry_price, "trail_active": False,
        "confidence": confidence, "iv_percentile_at_entry": iv_pct,
        "used_ltp_fallback_entry": used_ltp_fallback_entry,
        "entry_time": time.strftime("%H:%M:%S"),
        "entry_timestamp": time.time(),
        "strategy_profile": ACTIVE_STRATEGY_PROFILE,
        "date": today_string(),
    }
    trades_today += 1
    save_open_trade(paper_trade)

    safe_print("\n======================================")
    safe_print("PAPER TRADE OPENED")
    safe_print("SIGNAL:", signal, "| CONFIDENCE:", round(confidence, 1), "%")
    safe_print("OPTION:", option["strike"], option["type"], "| LOTS:", lots)
    safe_print("ENTRY:", round(entry_price, 2), "(ask)" if not used_ltp_fallback_entry else "(ltp fallback)")
    safe_print("SL:", round(sl, 2), "TARGET:", round(target, 2), "| delta:", round(option_delta, 3))
    if iv_pct is not None:
        safe_print("IV PERCENTILE AT ENTRY:", round(iv_pct, 1))
    safe_print("======================================")
    return paper_trade, "OPENED"


def close_paper_trade(exit_price, exit_reason, used_ltp_fallback_exit):
    global paper_trade, daily_pnl, consecutive_losses, cooldown_until
    global scalp_reentry_cooldown_until, scalp_last_closed_signal, scalp_reentry_armed

    lots = paper_trade["lots"]
    gross_pnl = (exit_price - paper_trade["entry"]) * LOT_SIZE * lots
    cost, cost_breakdown = core.estimate_option_trade_cost(paper_trade["entry"], exit_price, LOT_SIZE, lots)
    net_pnl = gross_pnl - cost

    daily_pnl += net_pnl
    if net_pnl > 0:
        consecutive_losses = 0
        paper_trade_stats["wins"] += 1
    else:
        consecutive_losses += 1
        paper_trade_stats["losses"] += 1
        if consecutive_losses >= MAX_CONSECUTIVE_LOSSES:
            cooldown_until = time.time() + COOLDOWN_MINUTES_AFTER_STREAK * 60
            safe_print(f"RISK: {consecutive_losses} consecutive losses -- "
                       f"cooldown for {COOLDOWN_MINUTES_AFTER_STREAK} min")

    paper_trade_stats["closed"] += 1
    paper_trade_stats["gross_pnl"] += gross_pnl
    paper_trade_stats["net_pnl"] += net_pnl
    paper_trade_stats["total_cost"] += cost

    if ACTIVE_STRATEGY_PROFILE == "SCALP":
        scalp_reentry_cooldown_until = time.time() + REENTRY_COOLDOWN_SECONDS
        scalp_last_closed_signal = paper_trade.get("signal")
        scalp_reentry_armed = False

    held_seconds = max(0, int(time.time() - paper_trade.get("entry_timestamp", time.time())))
    record = dict(paper_trade)
    record.update({
        "date": today_string(),
        "exit": exit_price, "exit_reason": exit_reason, "reason": exit_reason,
        "gross": gross_pnl, "gross_pnl": gross_pnl,
        "cost": cost, "net": net_pnl, "net_pnl": net_pnl,
        "exit_time": time.strftime("%H:%M:%S"),
        "used_ltp_fallback_exit": used_ltp_fallback_exit,
        "sl_initial": paper_trade.get("sl_initial", paper_trade.get("sl")),
        "held_seconds": held_seconds,
    })
    paper_trades.append(record)
    log_trade_to_csv(record)
    clear_open_trade()

    safe_print("\n======================================")
    safe_print("PAPER TRADE CLOSED:", exit_reason)
    safe_print("ENTRY:", round(paper_trade["entry"], 2), "EXIT:", round(exit_price, 2), "LOTS:", lots)
    safe_print("GROSS P&L:", round(gross_pnl, 2), "| COST:", round(cost, 2), "| NET P&L:", round(net_pnl, 2))
    safe_print("DAILY P&L:", round(daily_pnl, 2), "| TRADES TODAY:", trades_today,
               "| CONSEC LOSSES:", consecutive_losses)
    safe_print("======================================")
    paper_trade = None


def paper_trade_engine(signal_data, spot, technical):
    reset_daily_state_if_new_day()

    signal = signal_data["signal"]
    confidence = signal_data.get("confidence", 0.0)
    ready, _ = live_signal_ready()

    if paper_trade is None and not ready:
        return

    if paper_trade is not None:
        key = paper_trade["key"]
        with data_lock:
            data = live_data.get(key, {}).copy()

        bid = num(data.get("bid")); ltp = num(data.get("ltp"))
        mark_price = ltp
        fallback_price = bid if bid > 0 else (ltp if ltp > 0 else (paper_trade.get("highest") or paper_trade.get("entry", 0.0)))
        exit_price_if_closing = fallback_price
        used_ltp_fallback_exit = bid <= 0

        # 1. SQUARE OFF: force-close Scalp position at/after 15:15 IST or if market closed
        # Note: Checked BEFORE the mark_price <= 0 guard so dead/stale feeds after hours still trigger square-off
        if ACTIVE_STRATEGY_PROFILE == "SCALP":
            now_ist = get_ist_now()
            current_ist_minutes = now_ist.hour * 60 + now_ist.minute
            if (SQUARE_OFF_MINUTES is not None and current_ist_minutes >= SQUARE_OFF_MINUTES) or (not nse_market_open_now()):
                close_paper_trade(exit_price_if_closing, "SQUARE OFF", used_ltp_fallback_exit)
                return

        if mark_price <= 0:
            return

        entry = paper_trade["entry"]; sl = paper_trade["sl"]; target = paper_trade["target"]
        atr_used = paper_trade.get("atr_used", 8.0)
        risk = paper_trade.get("risk")
        if risk is None or risk <= 0:
            risk = atr_used * (ATR_SL_MULTIPLIER if ACTIVE_STRATEGY_PROFILE == "SCALP" else 1.2)
            paper_trade["risk"] = risk
        highest = paper_trade.get("highest", entry)
        trail_active = paper_trade.get("trail_active", False)

        trade_updated = False
        if mark_price > highest:
            paper_trade["highest"] = mark_price
            highest = mark_price
            trade_updated = True

        # Trailing stop in R units
        r_value = risk if ACTIVE_STRATEGY_PROFILE == "SCALP" else (atr_used * ATR_SL_MULTIPLIER)
        if not trail_active and (mark_price - entry) >= (r_value * TRAIL_ACTIVATE_R):
            paper_trade["trail_active"] = True
            trail_active = True
            trade_updated = True
            safe_print("TRAILING ACTIVATED")

        if trail_active:
            trail_dist = (risk * TRAIL_DISTANCE_R) if ACTIVE_STRATEGY_PROFILE == "SCALP" else (atr_used * TRAIL_DISTANCE_R)
            new_sl = highest - trail_dist
            if new_sl > sl:
                paper_trade["sl"] = new_sl
                sl = new_sl
                trade_updated = True

        if trade_updated:
            save_open_trade(paper_trade)

        exit_reason = None
        if mark_price <= sl:
            exit_reason = "STOP LOSS" if not trail_active else "TRAILING STOP"
        elif mark_price >= target:
            exit_reason = "TARGET"

        # 2. TIME STOP: Scalp position open >= TIME_STOP_MINUTES (12) and unrealized profit < TIME_STOP_MIN_R (0.3) * risk
        if not exit_reason and ACTIVE_STRATEGY_PROFILE == "SCALP" and TIME_STOP_MINUTES is not None:
            open_dur = time.time() - paper_trade.get("entry_timestamp", time.time())
            unrealized_profit = mark_price - entry
            min_r = TIME_STOP_MIN_R if TIME_STOP_MIN_R is not None else 0.3
            if open_dur >= (TIME_STOP_MINUTES * 60) and unrealized_profit < (min_r * risk):
                exit_reason = "TIME STOP"

        if exit_reason:
            close_paper_trade(exit_price_if_closing, exit_reason, used_ltp_fallback_exit)
        return

    # When no paper trade is open:
    # Anti-whipsaw arming for Scalp: re-arms when signal transitions away from last closed signal or to WAIT
    global scalp_reentry_armed, signal_streak, last_seen_signal
    if ACTIVE_STRATEGY_PROFILE == "SCALP" and not scalp_reentry_armed:
        if signal == "WAIT" or (scalp_last_closed_signal and signal != scalp_last_closed_signal):
            scalp_reentry_armed = True
            safe_print(f"ANTI-WHIPSAW: Re-armed after signal switched to {signal}")

    # Track signal streak for confirmation gate (Part D #7)
    if signal == last_seen_signal:
        signal_streak += 1
    else:
        last_seen_signal = signal
        signal_streak = 1 if signal in ("BUY CALL", "BUY PUT") else 0

    if signal not in ("BUY CALL", "BUY PUT") or confidence < CONFIDENCE_THRESHOLD:
        return

    if ACTIVE_STRATEGY_PROFILE == "SCALP" and signal_streak < SIGNAL_CONFIRM_TICKS:
        safe_print(f"SIGNAL SEEN BUT NOT TAKEN: Awaiting signal confirmation ({signal_streak}/{SIGNAL_CONFIRM_TICKS} ticks)")
        return

    _, reason = open_paper_trade(signal, confidence, spot, technical)
    if reason != "OPENED":
        safe_print("SIGNAL SEEN BUT NOT TAKEN:", reason)


manage_open_trade = paper_trade_engine


# ============================================================
# STRIKE REBALANCING
# (V47.2 selected strikes once at startup and never revisited them)
# ============================================================

def rebalance_strikes_if_needed(spot):
    global selected_strikes, last_atm_used, _last_rebalance_check

    if full_chain is None or num(spot) <= 0:
        return

    now = time.time()
    if now - _last_rebalance_check < REBALANCE_CHECK_SECONDS:
        return
    _last_rebalance_check = now

    new_atm = get_atm(spot)
    if last_atm_used is not None and abs(new_atm - last_atm_used) < REBALANCE_THRESHOLD_POINTS:
        return

    safe_print(f"\nREBALANCING STRIKES: ATM {last_atm_used} -> {new_atm}")
    new_strikes = select_options(full_chain, new_atm)
    if not new_strikes:
        safe_print("REBALANCE ABORTED: could not select new strikes")
        return

    old_keys = {s["key"] for s in selected_strikes}
    new_keys = {s["key"] for s in new_strikes}
    protected_keys = {paper_trade["key"]} if paper_trade else set()

    to_add = new_keys - old_keys
    to_remove = (old_keys - new_keys) - protected_keys

    try:
        if to_add and streamer is not None:
            streamer.subscribe(list(to_add), "full")
        # NOTE: verify the exact unsubscribe method name/signature against
        # your installed upstox_client version -- this defends against it
        # not existing rather than assuming it does.
        if to_remove and streamer is not None and hasattr(streamer, "unsubscribe"):
            streamer.unsubscribe(list(to_remove), "full")
    except Exception as e:
        log_exception("REBALANCE SUBSCRIBE ERROR (keeping old strikes)", e)
        return

    kept_open_trade_strike = [s for s in selected_strikes if s["key"] in protected_keys and s["key"] not in new_keys]
    selected_strikes = new_strikes + kept_open_trade_strike
    last_atm_used = new_atm
    safe_print("REBALANCE DONE. Active instruments:", len(selected_strikes))


# ============================================================
# DISPLAY + LOOPS
# ============================================================

def data_quality():
    with data_lock:
        nifty = live_data.get(NIFTY_KEY, {}).copy()
        option_snapshot = [live_data.get(item["key"], {}).copy() for item in selected_strikes]
    nifty_live = num(nifty.get("ltp")) > 0
    live_options = sum(1 for d in option_snapshot if num(d.get("ltp")) > 0)
    total = max(1, len(selected_strikes))
    option_quality = (live_options / total) * 100
    if nifty_live and option_quality >= 80:
        status = "GOOD"
    elif nifty_live and option_quality >= 50:
        status = "PARTIAL"
    else:
        status = "LOW"
    return {"nifty_live": nifty_live, "live_options": live_options,
            "total_options": total, "option_quality": option_quality, "status": status}


def load_intraday_data():
    """
    Pulls today's 1-min candles from Upstox's intraday historical endpoint.
    """
    return refresh_today_intraday_history()


def refresh_history_if_gap(force=False):
    """
    Rate-limited historical refresh (15s cooldown) when a sequence gap is detected,
    or once forced at Scalp engine startup / profile switch.
    """
    global LAST_INTRADAY_REFRESH_TIME
    now = time.time()
    if not force:
        if now - LAST_INTRADAY_REFRESH_TIME < INTRADAY_REFRESH_COOLDOWN:
            return False
        with data_lock:
            c = dict(current_candle)
            hist_min = historical_last_minute
        live_min = c.get("minute")
        if live_min is None or hist_min is None or (int(live_min) - int(hist_min) <= 1):
            return False

    LAST_INTRADAY_REFRESH_TIME = now
    safe_print(f"INTRADAY GAP REFRESH: {'forced' if force else 'gap detected'}")
    return load_intraday_data()


def maybe_refresh_history_for_live_gap():
    return refresh_history_if_gap(force=False)


def get_state_snapshot():
    """
    Returns a plain dict snapshot mirroring what display() prints and what
    the API/WebSocket needs: spot, ATM, signal, confidence, reason,
    technical/momentum/option/HTF/EPM scores, candle status, ws status,
    risk state, open paper position, paper stats, recent candles.
    """
    with data_lock:
        nifty = live_data.get(NIFTY_KEY, {}).copy()
        forming = current_candle.copy()
        pt_copy = dict(paper_trade) if paper_trade else None
        stats_copy = dict(paper_trade_stats)
        closes_copy = list(close_history)[-300:]
        highs_copy = list(high_history)[-300:]
        lows_copy = list(low_history)[-300:]
        opens_copy = list(open_history)[-300:]
        times_copy = list(candle_time)[-300:]
        volumes_copy = list(volume_history)[-300:]
        last_sig = dict(last_signal_audit) if last_signal_audit else {}
        ws_conn = ws_connected
        ws_sub = ws_subscribed
        c_status = candle_status
        hist_last_min = historical_last_minute
        curr_daily_pnl = daily_pnl
        curr_trades_today = trades_today
        curr_consec_losses = consecutive_losses
        curr_cooldown = cooldown_until
        atm_used = last_atm_used

    spot = num(nifty.get("ltp"))
    quality = data_quality()
    snapshot_series = {
        "closes": closes_copy,
        "highs": highs_copy,
        "lows": lows_copy,
        "opens": opens_copy,
        "times": times_copy,
        "volumes": volumes_copy,
    }
    technical = compute_technical(s=snapshot_series)
    momentum = compute_momentum(s=snapshot_series)
    options = compute_option_pressure(update_prev_tick=False)
    htf = compute_htf_trend(factor=5, s=snapshot_series)
    htf_3m = compute_htf_trend(factor=3, s=snapshot_series) if HTF_VETO_MODE == "both_tf" else "NEUTRAL"
    epm = core.epm_score(
        volume_score=options.get("volume_score", 0.0),
        iv_skew=options.get("iv_skew", 0.0),
        underlying_trend_score=technical.get("score", 0.0),
    )

    if last_sig:
        signal_name = last_sig.get("signal") or "WAIT"
        confidence = last_sig.get("confidence", 0.0)
        reason = last_sig.get("reason") or ("Waiting for engine tick" if spot > 0 else "No spot price")
    else:
        live_dec = core.signal_decision(
            technical, momentum, options,
            min_direction_score=MIN_DIRECTION_SCORE,
            confidence_threshold=CONFIDENCE_THRESHOLD,
            min_adx_for_trend_signal=MIN_ADX_FOR_TREND_SIGNAL,
            require_htf_agreement=REQUIRE_HTF_AGREEMENT,
            htf_trend=htf,
            epm=epm,
            htf_trend_3m=htf_3m,
            htf_veto_mode=HTF_VETO_MODE,
        )
        signal_name = live_dec.get("signal", "WAIT")
        confidence = live_dec.get("confidence", 0.0)
        reason = live_dec.get("reason") or ("Waiting for engine tick" if spot > 0 else "No spot price")

    # If open paper trade exists, calculate live unrealized P&L
    open_position = None
    if pt_copy:
        opt_key = pt_copy.get("key")
        with data_lock:
            opt_data = live_data.get(opt_key, {}).copy()
        current_ltp = num(opt_data.get("ltp"), default=pt_copy["entry"])
        current_bid = num(opt_data.get("bid"), default=current_ltp)
        current_ask = num(opt_data.get("ask"), default=current_ltp)
        exit_est_price = current_bid if current_bid > 0 else current_ltp
        gross_pnl = (exit_est_price - pt_copy["entry"]) * pt_copy["lots"] * LOT_SIZE
        cost_est, _ = core.estimate_option_trade_cost(pt_copy["entry"], exit_est_price, LOT_SIZE, pt_copy["lots"])
        net_pnl = gross_pnl - cost_est
        open_position = {
            **pt_copy,
            "current_ltp": current_ltp,
            "current_bid": current_bid,
            "current_ask": current_ask,
            "unrealized_gross_pnl": round(gross_pnl, 2),
            "unrealized_cost": round(cost_est, 2),
            "unrealized_net_pnl": round(net_pnl, 2),
        }

    # Format candles for lightweight-charts (guarantee unix seconds)
    candles_list = []
    base_fallback_time = int(time.time() - len(closes_copy) * 60)
    for idx in range(len(closes_copy)):
        sub_c = closes_copy[: idx + 1]
        e20 = core.calculate_ema(sub_c, EMA_FAST)
        e50 = core.calculate_ema(sub_c, EMA_SLOW)
        t_raw = times_copy[idx] if idx < len(times_copy) else (base_fallback_time + idx * 60)
        t_sec = candle_epoch_seconds(t_raw) or (base_fallback_time + idx * 60)
        candles_list.append({
            "time": t_sec,
            "open": round(opens_copy[idx], 2) if idx < len(opens_copy) else round(closes_copy[idx], 2),
            "high": round(highs_copy[idx], 2) if idx < len(highs_copy) else round(closes_copy[idx], 2),
            "low": round(lows_copy[idx], 2) if idx < len(lows_copy) else round(closes_copy[idx], 2),
            "close": round(closes_copy[idx], 2),
            "volume": volumes_copy[idx] if idx < len(volumes_copy) else 0,
            "ema20": round(e20, 2) if e20 is not None else None,
            "ema50": round(e50, 2) if e50 is not None else None,
        })

    now_sec = time.time()
    cooldown_active = bool(curr_cooldown and now_sec < curr_cooldown)
    cooldown_rem = max(0, int(curr_cooldown - now_sec)) if cooldown_active else 0

    return {
        "timestamp": get_ist_now().strftime("%Y-%m-%d %H:%M:%S") + " IST",
        "timestamp_epoch": now_sec,
        "market_session": "OPEN" if nse_market_open_now() else "CLOSED",
        "trade_window": "YES" if is_trade_time() else "NO",
        "ws_subscribed": ws_sub,
        "ws_connected": ws_conn,
        "spot": round(spot, 2),
        "atm": atm_used,
        "data_quality": quality,
        "candle_status": c_status,
        "historical_last_minute": hist_last_min,
        "candles": candles_list,
        "technical": technical,
        "momentum": momentum,
        "options": options,
        "htf_trend": htf,
        "epm": epm,
        "signal": signal_name,
        "confidence": round(confidence, 1),
        "reason": reason,
        "confidence_threshold": CONFIDENCE_THRESHOLD,
        "weights": {
            "technical": 0.40,
            "momentum": 0.35,
            "options": 0.25,
        },
        "risk_state": {
            "daily_pnl": round(curr_daily_pnl, 2),
            "max_daily_loss": MAX_DAILY_LOSS,
            "daily_profit_lock": DAILY_PROFIT_LOCK,
            "trades_today": curr_trades_today,
            "max_trades_per_day": MAX_TRADES_PER_DAY,
            "consecutive_losses": curr_consec_losses,
            "max_consecutive_losses": MAX_CONSECUTIVE_LOSSES,
            "cooldown_active": cooldown_active,
            "cooldown_until": curr_cooldown,
            "cooldown_remaining_seconds": cooldown_rem,
            "capital": CAPITAL,
            "risk_per_trade_pct": RISK_PER_TRADE_PCT,
            "lot_size": LOT_SIZE,
            "max_lots_per_trade": MAX_LOTS_PER_TRADE,
        },
        "paper_stats": {
            "closed": stats_copy.get("closed", 0),
            "wins": stats_copy.get("wins", 0),
            "losses": stats_copy.get("losses", 0),
            "gross_pnl": round(stats_copy.get("gross_pnl", 0.0), 2),
            "total_cost": round(stats_copy.get("total_cost", 0.0), 2),
            "net_pnl": round(stats_copy.get("net_pnl", 0.0), 2),
            "win_rate_pct": round(100.0 * stats_copy.get("wins", 0) / max(1, stats_copy.get("closed", 0)), 2)
            if stats_copy.get("closed", 0) > 0 else 0.0,
        },
        "paper_position": open_position,
        "token_status": {
            "has_token": bool(ACCESS_TOKEN and len(ACCESS_TOKEN.strip()) > 10),
            "token_masked": f"••••••••{ACCESS_TOKEN.strip()[-4:]}" if (ACCESS_TOKEN and len(ACCESS_TOKEN.strip()) >= 8) else ("Not set"),
        },
        "strategy_profile": {
            "active": ACTIVE_STRATEGY_PROFILE,
            "label": STRATEGY_PROFILES.get(ACTIVE_STRATEGY_PROFILE, {}).get("label", ACTIVE_STRATEGY_PROFILE),
            "locked": pt_copy is not None,
            "parameters": STRATEGY_PROFILES.get(ACTIVE_STRATEGY_PROFILE, {}),
        },
        "real_order": REAL_ORDER,
        "banner": "PAPER TRADING ONLY — no real orders are placed by this system.",
    }


def display():
    with data_lock:
        nifty = live_data.get(NIFTY_KEY, {}).copy()
    spot = num(nifty.get("ltp"))

    maybe_refresh_history_for_live_gap()
    if num(spot) > 0:
        try:
            rebalance_strikes_if_needed(spot)
        except Exception as e:
            log_exception("REBALANCE ERROR", e)

    try:
        signal_data = generate_signal(spot=spot)
    except Exception as e:
        log_exception("SIGNAL ENGINE ERROR", e)
        tech = compute_technical()
        opts = compute_option_pressure()
        epm = core.epm_score(opts.get("volume_score", 0.0), opts.get("iv_skew", 0.0), tech.get("score", 0.0))
        signal_data = {
            "signal": "WAIT", "confidence": 0.0, "reason": "Signal engine error",
            "technical": tech, "momentum": compute_momentum(),
            "options": opts, "htf_trend": "NEUTRAL", "epm": epm,
        }

    technical = signal_data["technical"]
    if num(spot) > 0:
        try:
            paper_trade_engine(signal_data, spot, technical)
        except Exception as e:
            log_exception("PAPER ENGINE ERROR", e)

    momentum = signal_data["momentum"]
    options = signal_data["options"]
    epm = signal_data.get("epm") or {}
    quality = data_quality()

    safe_print("MARKET SESSION     :", "OPEN" if nse_market_open_now() else "CLOSED")
    safe_print("TRADE WINDOW       :", "YES" if is_trade_time() else "NO")
    safe_print("WS SUBSCRIBED      :", "YES" if ws_subscribed else "NO")
    safe_print("======================================================")
    safe_print(f"CHACHA ENGINE ({ACTIVE_STRATEGY_PROFILE} PROFILE)")
    safe_print("======================================================")
    safe_print("NIFTY             :", round(spot, 2), "| ATM:", last_atm_used)
    safe_print("WEBSOCKET         :", "CONNECTED" if ws_connected else "DISCONNECTED")
    safe_print("DATA QUALITY      :", quality["status"],
               f"({quality['live_options']}/{quality['total_options']} options live)")
    safe_print()
    safe_print("CANDLE STATUS     :", candle_status, "| HIST LAST MIN:", historical_last_minute)
    safe_print()
    safe_print("TECHNICAL")
    safe_print("CANDLES USED      :", technical.get("candles", 0))
    safe_print("EMA20/EMA50       :",
               "--" if technical.get("ema_fast") is None else round(technical["ema_fast"], 2),
               "/", "--" if technical.get("ema_slow") is None else round(technical["ema_slow"], 2))
    safe_print("RSI / ATR%        :",
               "--" if technical.get("rsi") is None else round(technical["rsi"], 2), "/",
               "--" if technical.get("atr_pct") is None else round(technical["atr_pct"], 4))
    safe_print("ADX / TREND       :",
               "--" if technical.get("adx") is None else round(technical["adx"], 1),
               "(" + technical.get("trend_strength", "?") + ")", "|", technical.get("trend", "?"))
    safe_print("TECHNICAL SCORE   :", round(technical.get("score", 0), 2))
    safe_print("HTF (5-min) TREND :", signal_data.get("htf_trend"))
    safe_print()
    safe_print("MOMENTUM SCORE    :", round(momentum.get("score", 0), 2))
    safe_print("OPTION PRESSURE   :", round(options.get("score", 0), 2), options.get("bias"))
    safe_print("EPM SCORE (BETA)  :", round(epm.get("score", 0), 2), epm.get("bias"),
               "| Skew:", epm.get("iv_skew"), "| Vol:", epm.get("volume_score"))
    safe_print()
    safe_print("FINAL SIGNAL      :", signal_data["signal"])
    safe_print("CONFIDENCE        :", round(signal_data.get("confidence", 0), 1), "%")
    safe_print("REASON            :", signal_data.get("reason"))
    safe_print()
    safe_print("RISK STATE        : Daily P&L", round(daily_pnl, 2),
               "| Trades today", trades_today, "/", MAX_TRADES_PER_DAY,
               "| Consec losses", consecutive_losses,
               "| Cooldown", "ACTIVE" if (cooldown_until and time.time() < cooldown_until) else "off")
    safe_print("PAPER STATS       : Closed", paper_trade_stats["closed"],
               "| Wins", paper_trade_stats["wins"], "| Losses", paper_trade_stats["losses"],
               "| Gross", round(paper_trade_stats["gross_pnl"], 2),
               "| Costs", round(paper_trade_stats["total_cost"], 2),
               "| Net", round(paper_trade_stats["net_pnl"], 2))
    if paper_trade:
        safe_print("PAPER POSITION    : OPEN", paper_trade["strike"], paper_trade["type"],
                   "x", paper_trade["lots"], "lots")
        safe_print("ENTRY/SL/TARGET   :", round(paper_trade["entry"], 2),
                   round(paper_trade["sl"], 2), round(paper_trade["target"], 2))
        safe_print("TRAIL ACTIVE      :", paper_trade.get("trail_active", False))
    else:
        safe_print("PAPER POSITION    : NONE")
    safe_print("REAL ORDER        :", REAL_ORDER, "(order placement not implemented -- paper only)")
    safe_print("======================================================")


def display_loop():
    while running:
        try:
            display()
        except Exception as e:
            log_exception("DISPLAY ERROR", e)
        time.sleep(DISPLAY_SECONDS)


_engine_lock = threading.Lock()
_engine_started = False
_rest_thread = None
_display_thread = None


def start_live_engine(token=None, force_restart=False):
    """
    Initializes and starts the live trading engine in background daemon threads.
    Thread-safe and idempotent.
    """
    global running, streamer, selected_expiry, full_chain, selected_strikes, last_atm_used
    global ws_connect_thread, _engine_started, _rest_thread, _display_thread

    with _engine_lock:
        if token:
            set_access_token(token)

        active_token = (ACCESS_TOKEN or os.environ.get("UPSTOX_ACCESS_TOKEN", "")).strip()
        if not active_token or active_token in ("PASTE_YOUR_ACCESS_TOKEN_HERE", "token"):
            safe_print("Live engine: Waiting for valid UPSTOX_ACCESS_TOKEN...")
            return False

        if _engine_started and not force_restart:
            safe_print("Live engine: Already running.")
            return True

        safe_print(f"Live engine: {'Restarting' if _engine_started else 'Starting'} with active token...")
        running = True

        # Stop old streamer if any
        if streamer is not None:
            try:
                if hasattr(streamer, "disconnect"):
                    streamer.disconnect()
            except Exception:
                pass
            streamer = None

        # 1. Discover Expiry
        try:
            selected_expiry = get_expiry()
        except Exception as e:
            log_exception("START ENGINE EXPIRY ERROR", e)
            selected_expiry = None

        # 2. Load Option Chain
        if selected_expiry:
            try:
                full_chain = get_option_chain(selected_expiry)
            except Exception as e:
                log_exception("START ENGINE CHAIN ERROR", e)
                full_chain = None

        # 3. Load initial spot & select strikes
        try:
            nifty = get_nifty_rest()
            if nifty and nifty.get("ltp", 0) > 0:
                spot = nifty["ltp"]
                with data_lock:
                    old = live_data.get(NIFTY_KEY, {}).copy()
                    old.update(nifty)
                    live_data[NIFTY_KEY] = old
                if full_chain:
                    atm = get_atm(spot)
                    last_atm_used = atm
                    selected_strikes = select_options(full_chain, atm)
        except Exception as e:
            log_exception("START ENGINE INITIAL SPOT ERROR", e)

        # 4. Load historical candles
        try:
            load_historical_data()
            refresh_today_intraday_history()
        except Exception as e:
            log_exception("START ENGINE HISTORY ERROR", e)

        # 4b. Restore state and open trade from persistent logs
        try:
            restore_today_state()
        except Exception as e:
            log_exception("START ENGINE RESTORE STATE ERROR", e)

        # 5. Initialize Upstox WebSocket Streamer if upstox_client is available
        try:
            import upstox_client
            configuration = upstox_client.Configuration()
            configuration.access_token = ACCESS_TOKEN
            api_client = upstox_client.ApiClient(configuration)

            streamer = upstox_client.MarketDataStreamerV3(api_client)
            try:
                streamer.auto_reconnect(True, 10, 20)
            except Exception:
                pass

            streamer.on("open", on_open)
            streamer.on("message", on_message)
            streamer.on("error", on_error)
            streamer.on("close", on_close)
            try:
                streamer.on("reconnecting", on_reconnecting)
            except Exception:
                pass
            try:
                streamer.on("autoReconnectStopped", on_auto_reconnect_stopped)
            except Exception:
                pass

            ws_connect_thread = threading.Thread(
                target=websocket_connect_worker,
                daemon=True,
                name="UpstoxWebSocketConnect",
            )
            ws_connect_thread.start()
        except ImportError:
            safe_print("NOTE: upstox_client module not found -- running in resilient REST polling fallback.")
        except Exception as e:
            log_exception("START ENGINE STREAMER INIT ERROR", e)

        # 6. Start REST and display loops if not already alive
        if _rest_thread is None or not _rest_thread.is_alive():
            _rest_thread = threading.Thread(target=rest_loop, daemon=True, name="RestLoopThread")
            _rest_thread.start()

        if _display_thread is None or not _display_thread.is_alive():
            _display_thread = threading.Thread(target=display_loop, daemon=True, name="DisplayLoopThread")
            _display_thread.start()

        _engine_started = True
        safe_print("Live engine started successfully.")
        return True


def stop_live_engine():
    global running, streamer, _engine_started
    running = False
    _engine_started = False
    if streamer is not None:
        try:
            if hasattr(streamer, "disconnect"):
                streamer.disconnect()
        except Exception:
            pass
        streamer = None


def main():
    safe_print("\n==============================================")
    safe_print("CHACHA TRADING ENGINE")
    safe_print("ADX chop filter + 5-min HTF confirm + IV filter + risk layer")
    safe_print("==============================================")
    safe_print("REAL ORDER:", REAL_ORDER)

    if REAL_ORDER:
        safe_print("\nREAL_ORDER=True, but place_real_order() is intentionally NOT implemented.")
        safe_print("This build is PAPER-TRADING ONLY. Set REAL_ORDER=False, or implement and")
        safe_print("thoroughly test place_real_order() first. Refusing to start.")
        return

    def start_api_server():
        try:
            import uvicorn
            from backend.app.main import app
            uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
        except Exception as e:
            log_exception("API SERVER START ERROR", e)

    threading.Thread(target=start_api_server, daemon=True, name="FastAPIServer").start()
    safe_print("FastAPI dashboard API running at http://localhost:8000")

    start_live_engine()

    global running
    try:
        while running:
            time.sleep(1)
    except KeyboardInterrupt:
        safe_print("\nStopping engine...")
        stop_live_engine()


if __name__ == "__main__":
    main()
