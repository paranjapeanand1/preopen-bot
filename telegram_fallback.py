"""Telegram fallback for the pre-open card workflow.

When the NSE fetch fails (e.g. 403 on GitHub's servers), this asks you on Telegram
for today's F&O pre-open CSV, waits for you to send it to the bot, checks it, and
returns it as a DataFrame with the same columns as NSE's CSV. Your card code then
continues exactly as if the fetch had worked.

Use inside your card script (replace the block that sends "Pre-open card failed"):

    except Exception as e:
        from telegram_fallback import wait_for_preopen_csv
        df = wait_for_preopen_csv(reason=type(e).__name__)
        if df is None:
            sys.exit(1)

Or from the command line (handy for a test run):
    python telegram_fallback.py --out fallback [--minutes 10] [--any-date]

Needs: requests, pandas. Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the
environment (already set in your workflow). Optional: FALLBACK_WAIT_MIN (default 10).
The bot must not have a webhook set (yours only sends messages, so it doesn't).
"""
import argparse, io, os, re, sys, time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
API = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")
NSE_PAGE = "https://www.nseindia.com/market-data/pre-open-market-cm-and-emerge-market"
# Columns the card code reads (same as preopen_project.py). FINAL VOLUME is optional.
REQUIRED = ["SYMBOL", "FINAL PRICE", "%CHANGE", "BEST BID QTY", "BEST ASK QTY",
            "BEST BID PRICE", "BEST ASK PRICE"]
OPTIONAL = ["FINAL VOLUME"]
MIN_ROWS = 100          # the F&O list has ~210 stocks; Nifty 50 would be rejected


def _norm(c):
    return " ".join(str(c).split()).upper()


class Bot:
    def __init__(self, token, chat_id):
        self.base = f"{API}/bot{token}"
        self.file_base = f"{API}/file/bot{token}"
        self.chat_id = str(chat_id).strip()

    def call(self, method, http_timeout=30, **params):
        r = requests.post(f"{self.base}/{method}", json=params, timeout=http_timeout)
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError(f"Telegram {method}: HTTP {r.status_code}")
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method}: {data.get('description', r.status_code)}")
        return data["result"]

    def send(self, text):
        try:
            self.call("sendMessage", chat_id=self.chat_id, text=text, disable_web_page_preview=True)
        except Exception as e:
            print("Telegram send failed:", e)

    def download(self, file_id):
        path = self.call("getFile", file_id=file_id)["file_path"]
        r = requests.get(f"{self.file_base}/{path}", timeout=30)
        r.raise_for_status()
        return r.content


def check_csv(content, filename, today, any_date=False):
    """Returns (DataFrame, None) if this is a usable F&O pre-open CSV, else (None, reason)."""
    m = re.search(r"(\d{1,2}-[A-Za-z]{3}-\d{4})", filename)
    if m and not any_date:
        try:
            d = datetime.strptime(m.group(1), "%d-%b-%Y").date()
        except ValueError:
            d = None
        if d and d != today:
            return None, f"That file is for {d:%d-%b-%Y}. I need today's ({today:%d-%b-%Y})."
    try:
        df = pd.read_csv(io.BytesIO(content), dtype=str, encoding="utf-8-sig")
    except Exception as e:
        return None, f"I couldn't read that file as a CSV ({type(e).__name__})."
    df.columns = [str(c).strip() for c in df.columns]
    by_norm = {_norm(c): c for c in df.columns}
    missing = [c for c in REQUIRED if c not in by_norm]
    if missing:
        return None, "That isn't the F&O pre-open CSV (missing columns: " + ", ".join(missing) + ")."
    df = df.rename(columns={by_norm[c]: c for c in REQUIRED + OPTIONAL if c in by_norm})
    price = pd.to_numeric(df["FINAL PRICE"].astype(str).str.replace(",", "").str.strip(), errors="coerce")
    n = int(price.notna().sum())
    if n < MIN_ROWS:
        return None, f"That file has only {n} stocks with a price. Pick F&O (not Nifty 50) before downloading."
    df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
    return df, None


def wait_for_preopen_csv(reason="", minutes=None, token=None, chat_id=None,
                         save_dir=None, any_date=False):
    """Asks for the CSV on Telegram and waits for it. Returns a DataFrame, or None on timeout."""
    token = token or os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = chat_id or os.environ["TELEGRAM_CHAT_ID"]
    minutes = float(minutes or os.environ.get("FALLBACK_WAIT_MIN", 10))
    bot = Bot(token, chat_id)
    start = time.time()
    deadline = start + minutes * 60
    today = datetime.now(IST).date()
    dl_txt = datetime.fromtimestamp(deadline, IST).strftime("%H:%M")

    # Skip anything sent before now, so old files are never picked up.
    try:
        old = bot.call("getUpdates", offset=-1, timeout=0)
        offset = old[-1]["update_id"] + 1 if old else None
    except Exception as e:
        print("Can't read Telegram updates:", e)
        bot.send(f"Pre-open card failed: NSE fetch blocked ({reason}) and I can't receive files "
                 f"({e}). Download the F&O pre-open CSV and send it to Claude manually: {NSE_PAGE}")
        return None

    bot.send(f"NSE blocked the pre-open fetch ({reason or 'error'}).\n"
             f"Send me today's F&O pre-open CSV here by {dl_txt} and I'll make the cards.\n\n"
             f"1. Open {NSE_PAGE}\n2. Select F&O, tap Download (.csv)\n3. Share the file to this chat")
    print(f"Waiting for the CSV on Telegram until {dl_txt} IST")

    while True:
        left = deadline - time.time()
        if left < 1:
            break
        poll = int(min(25, max(1, left)))
        try:
            params = {"timeout": poll, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            updates = bot.call("getUpdates", http_timeout=poll + 15, **params)
        except Exception as e:
            print("getUpdates error:", e)
            time.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != bot.chat_id or msg.get("date", 0) < start - 5:
                continue
            doc = msg.get("document")
            if not doc:
                if msg.get("photo"):
                    bot.send("That's a picture. Please send the CSV file itself.")
                continue
            name = doc.get("file_name") or "file"
            if not name.lower().endswith(".csv"):
                bot.send(f"{name} isn't a .csv file. Please send the F&O pre-open CSV.")
                continue
            try:
                content = bot.download(doc["file_id"])
            except Exception as e:
                bot.send(f"Couldn't download {name} ({e}). Please send it again.")
                continue
            df, err = check_csv(content, name, today, any_date)
            if err:
                bot.send(err + " Send the right file and I'll try again.")
                continue
            if save_dir:
                os.makedirs(save_dir, exist_ok=True)
                if not re.search(r"\d{1,2}-[A-Za-z]{3}-\d{4}", name):
                    name = f"MW-Pre-Open-Market-FO-{today:%d-%b-%Y}.csv"
                path = os.path.join(save_dir, os.path.basename(name))
                with open(path, "wb") as f:
                    f.write(content)
                df.attrs["path"] = path
            df.attrs["source_file"] = name
            _ack(bot, offset)
            bot.send(f"Got it: {len(df)} stocks from {name}. Building the cards…")
            print(f"Received {name}: {len(df)} rows")
            return df

    _ack(bot, offset)
    bot.send(f"No CSV received by {dl_txt}, so no cards from the bot today. "
             f"You can still send the CSV to Claude.")
    print("Timed out waiting for the CSV.")
    return None


def _ack(bot, offset):
    """Marks processed messages as read so tomorrow's run starts clean."""
    if offset is not None:
        try:
            bot.call("getUpdates", offset=offset, timeout=0)
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="fallback", help="Folder to save the received CSV")
    ap.add_argument("--minutes", type=float, help="How long to wait (default 10)")
    ap.add_argument("--reason", default="test run")
    ap.add_argument("--any-date", action="store_true", help="Accept a CSV from another day (for testing)")
    a = ap.parse_args()
    df = wait_for_preopen_csv(a.reason, a.minutes, save_dir=a.out, any_date=a.any_date)
    if df is None:
        sys.exit(1)
    path = df.attrs.get("path", "")
    print("Saved:", path)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"csv={path}\n")


if __name__ == "__main__":
    main()
