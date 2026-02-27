"""
╔══════════════════════════════════════════════════════════════════════╗
║           ORB AUTOMATION BOT — RAILWAY CLOUD READY                  ║
║                                                                      ║
║  ✅ No Selenium / No Chrome needed                                   ║
║  ✅ Runs 24/7 on Railway free tier                                   ║
║                                                                      ║
║  WHAT IT DOES:                                                       ║
║  → 9:21 AM  : First snapshot of Chartink scanner                    ║
║  → Every 5min: Detect stocks added / removed                        ║
║  → Every 1min: Check if price crossed 9:15 High (entry trigger)     ║
║  → 2:00 PM  : Full daily report                                     ║
║                                                                      ║
║  INSTALL:                                                            ║
║    pip install requests schedule pytz yfinance pandas               ║
╚══════════════════════════════════════════════════════════════════════╝
"""

import requests
import schedule
import time
import pytz
import re
import yfinance as yf
import pandas as pd
import datetime

# ══════════════════════════════════════════════════════════════════════
#  ⚙️  CONFIG
# ══════════════════════════════════════════════════════════════════════

BOT_TOKEN   = "8718048221:AAFER0lSSmMb2L8FUx-kZzCQfzl6QPQ3JXY"
CHAT_ID     = "1486940576"

CHARTINK_SCREENER_PAGE = "https://chartink.com/screener/gpt-intraday-11"
CHARTINK_PROCESS_URL   = "https://chartink.com/screener/process"

# Your exact 4-condition scan clause
SCAN_CLAUSE = """( {cash} ( [=1] 5 minute close > [=1] 5 minute open ) 
AND ( [=2] 5 minute high <= [=1] 5 minute high ) 
AND ( [=2] 5 minute low >= [=1] 5 minute low ) 
AND ( [=1] 5 minute volume >= 1 day ago volume * 0.015 ) )"""

IST = pytz.timezone("Asia/Kolkata")

# ══════════════════════════════════════════════════════════════════════
#  📦  STATE
# ══════════════════════════════════════════════════════════════════════

# { "SYMBOL": { high_915, low_915, entry_triggered, added_time } }
current_stocks  = {}
removed_stocks  = []    # [ { symbol, added_time, removed_time } ]
entry_triggered = []    # [ { symbol, price, time } ]
all_ever_added  = []    # ordered, for daily report
scan_count      = 0
entry_check_running = False

http_session = requests.Session()
http_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
})

# ══════════════════════════════════════════════════════════════════════
#  📲  TELEGRAM
# ══════════════════════════════════════════════════════════════════════

def send_message(text: str, parse_mode="HTML"):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, data={
            "chat_id":    CHAT_ID,
            "text":       text,
            "parse_mode": parse_mode
        }, timeout=10)
        if resp.ok:
            print(f"  [TG ✓] {text[:50].strip()}")
        else:
            print(f"  [TG ✗] {resp.text}")
    except Exception as e:
        print(f"  [TG Error] {e}")

# ══════════════════════════════════════════════════════════════════════
#  🕐  TIME HELPERS
# ══════════════════════════════════════════════════════════════════════

def now_ist():
    return datetime.datetime.now(IST)

def now_str():
    return now_ist().strftime("%H:%M:%S")

def is_market_hours():
    n = now_ist()
    if n.weekday() >= 5:
        return False
    start = n.replace(hour=9,  minute=21, second=0, microsecond=0)
    end   = n.replace(hour=14, minute=0,  second=0, microsecond=0)
    return start <= n <= end

def is_past_2pm():
    n = now_ist()
    return n.hour >= 14

def wait_until(hour, minute):
    """Block until IST time reaches hour:minute."""
    print(f"  ⏳ Waiting until {hour:02d}:{minute:02d} IST...")
    while True:
        n = now_ist()
        target = n.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if n >= target:
            break
        remaining = (target - n).total_seconds()
        time.sleep(30 if remaining > 60 else 5)

# ══════════════════════════════════════════════════════════════════════
#  🌐  CHARTINK SCRAPER (No Selenium — pure requests)
# ══════════════════════════════════════════════════════════════════════

def get_csrf_token():
    try:
        resp  = http_session.get(CHARTINK_SCREENER_PAGE, timeout=15)
        match = re.search(r'<meta name="csrf-token" content="([^"]+)"', resp.text)
        if match:
            return match.group(1)
        print(f"  [{now_str()}] CSRF not found")
        return None
    except Exception as e:
        print(f"  [{now_str()}] CSRF error: {e}")
        return None

def fetch_chartink_stocks():
    """Returns set of NSE symbols from Chartink scanner."""
    csrf = get_csrf_token()
    if not csrf:
        return None
    try:
        headers = {
            "X-CSRF-TOKEN":     csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type":     "application/x-www-form-urlencoded",
            "Referer":          CHARTINK_SCREENER_PAGE,
        }
        resp = http_session.post(
            CHARTINK_PROCESS_URL,
            headers=headers,
            data={"scan_clause": SCAN_CLAUSE},
            timeout=20
        )
        if resp.status_code != 200:
            print(f"  [{now_str()}] Chartink bad status: {resp.status_code}")
            return None

        data   = resp.json()
        stocks = set()
        for item in data.get("data", []):
            sym = item.get("nsecode", item.get("symbol", "")).strip().upper()
            if sym:
                stocks.add(sym)

        print(f"  [{now_str()}] Chartink: {len(stocks)} stocks")
        return stocks

    except Exception as e:
        print(f"  [{now_str()}] Chartink error: {e}")
        return None

# ══════════════════════════════════════════════════════════════════════
#  📈  PRICE DATA (yfinance)
# ══════════════════════════════════════════════════════════════════════

def get_915_candle(symbol: str):
    """Returns (high_915, low_915) tuple."""
    try:
        ticker   = yf.Ticker(f"{symbol}.NS")
        df       = ticker.history(period="1d", interval="5m")
        if df.empty:
            return None, None
        df.index = df.index.tz_convert(IST)
        today    = now_ist().date()
        df_today = df[df.index.date == today]
        c915     = df_today[df_today.index.time == pd.Timestamp("09:15").time()]
        if c915.empty:
            return None, None
        return round(float(c915.iloc[0]["High"]), 2), round(float(c915.iloc[0]["Low"]), 2)
    except:
        return None, None

def get_live_price(symbol: str):
    try:
        df = yf.Ticker(f"{symbol}.NS").history(period="1d", interval="1m")
        if df.empty:
            return None
        return round(float(df.iloc[-1]["Close"]), 2)
    except:
        return None

# ══════════════════════════════════════════════════════════════════════
#  🧮  TARGETS
# ══════════════════════════════════════════════════════════════════════

def calc_targets(entry: float):
    return (
        round(entry * 1.02, 2),
        round(entry * 1.04, 2),
        round(entry * 1.06, 2)
    )

# ══════════════════════════════════════════════════════════════════════
#  🔍  SCAN JOB — every 5 min
# ══════════════════════════════════════════════════════════════════════

def run_scan():
    global scan_count
    if not is_market_hours():
        return

    scan_count += 1
    print(f"\n{'─'*50}")
    print(f"  Scan #{scan_count} | {now_str()}")
    print(f"{'─'*50}")

    new_symbols = fetch_chartink_stocks()
    if new_symbols is None:
        print(f"  [{now_str()}] Scan failed, skipping...")
        return

    old_symbols = set(current_stocks.keys())
    added       = new_symbols - old_symbols
    removed     = old_symbols - new_symbols

    # ── ADDED ──────────────────────────────────────────────────────
    for sym in sorted(added):
        high, low = get_915_candle(sym)
        current_stocks[sym] = {
            "high_915":        high,
            "low_915":         low,
            "entry_triggered": False,
            "added_time":      now_ist().strftime("%H:%M")
        }
        all_ever_added.append(sym)
        send_message(f"🟢 Added : <b>{sym}</b>")
        print(f"  ✅ ADDED: {sym} | High: ₹{high} | Low: ₹{low}")

    # ── REMOVED ────────────────────────────────────────────────────
    for sym in sorted(removed):
        info = current_stocks.pop(sym, {})
        removed_stocks.append({
            "symbol":       sym,
            "added_time":   info.get("added_time", "?"),
            "removed_time": now_ist().strftime("%H:%M")
        })
        send_message(f"🔴 Removed : <b>{sym}</b>")
        print(f"  ❌ REMOVED: {sym}")

    if not added and not removed:
        print(f"  ↔️  No change | {len(current_stocks)} active")

# ══════════════════════════════════════════════════════════════════════
#  💥  ENTRY MONITOR — every 1 min
# ══════════════════════════════════════════════════════════════════════

def monitor_entries():
    if not is_market_hours():
        return

    for sym, info in list(current_stocks.items()):
        if info["entry_triggered"]:
            continue

        high_915 = info.get("high_915")
        low_915  = info.get("low_915")
        if not high_915:
            continue

        price = get_live_price(sym)
        if price is None:
            continue

        if price > high_915:
            current_stocks[sym]["entry_triggered"] = True
            t = now_ist().strftime("%H:%M")
            entry_triggered.append({"symbol": sym, "price": price, "time": t})

            t1, t2, t3 = calc_targets(price)
            sl = low_915 if low_915 else round(price * 0.98, 2)

            msg = (
                f"🥇 <b>{sym}</b> | Buy Near ₹{price}\n\n"
                f"🏆 Target 1 : ₹{t1}\n"
                f"    Target 2 : ₹{t2}\n"
                f"    Target 3 : ₹{t3}\n\n"
                f"❗️ Stoploss : ₹{sl}"
            )
            send_message(msg)
            print(f"  🚀 ENTRY: {sym} @ ₹{price} | SL:{sl} | T1:{t1} T2:{t2} T3:{t3}")

# ══════════════════════════════════════════════════════════════════════
#  📋  DAILY REPORT — 2:00 PM
# ══════════════════════════════════════════════════════════════════════

def send_daily_report():
    n = now_ist()
    if n.weekday() >= 5:
        return

    print(f"\n{'═'*50}")
    print(f"  Daily Report | {now_str()}")
    print(f"{'═'*50}")

    added_names   = ", ".join(all_ever_added) if all_ever_added else "None"
    removed_names = ", ".join([r["symbol"] for r in removed_stocks]) if removed_stocks else "None"
    entry_names   = ", ".join([e["symbol"] for e in entry_triggered]) if entry_triggered else "None"

    msg = (
        f"📋 <b>Daily Report — {n.strftime('%d %b %Y')}</b>\n\n"
        f"🟢 Added : {added_names}\n"
        f"    Total : {len(all_ever_added)}\n\n"
        f"🔴 Removed : {removed_names}\n"
        f"    Total : {len(removed_stocks)}\n\n"
        f"🚀 Entry Triggered : {entry_names}\n"
        f"    Total : {len(entry_triggered)}"
    )
    send_message(msg)
    print("  ✅ Daily report sent!")

# ══════════════════════════════════════════════════════════════════════
#  🚀  MAIN
# ══════════════════════════════════════════════════════════════════════

def main():
    print("""
╔══════════════════════════════════════════════════════╗
║         ORB BOT — STARTING UP (Railway Ready)        ║
╠══════════════════════════════════════════════════════╣
║  📡 Chartink scan  : every 5 min (9:21 AM–2:00 PM)  ║
║  💥 Entry monitor  : every 1 min (9:21 AM–2:00 PM)  ║
║  📋 Daily report   : 2:00 PM                         ║
║  📲 Telegram alerts: enabled                         ║
╚══════════════════════════════════════════════════════╝
    """)

    n = now_ist()
    send_message(
        f"🤖 <b>ORB Bot Started</b>\n"
        f"🕐 {n.strftime('%H:%M IST')} | {n.strftime('%A, %d %b %Y')}\n"
        f"📡 First scan at 9:21 AM\n"
        f"📋 Daily report at 2:00 PM"
    )

    # Wait until 9:21 AM if before market
    if not is_market_hours():
        wait_until(9, 21)

    # First snapshot
    print(f"\n  [{now_str()}] Running first snapshot...")
    run_scan()

    # Schedule every 5 min scan
    schedule.every(5).minutes.do(run_scan)

    # Schedule every 1 min entry monitor
    schedule.every(1).minutes.do(monitor_entries)

    # Schedule 2 PM report
    for day in ["monday", "tuesday", "wednesday", "thursday", "friday"]:
        getattr(schedule.every(), day).at("14:00").do(send_daily_report)

    print(f"\n  ✅ Bot running. Ctrl+C to stop.\n")

    while True:
        schedule.run_pending()
        time.sleep(20)

if __name__ == "__main__":
    main()
