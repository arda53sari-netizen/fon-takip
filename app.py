import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import requests
import yfinance as yf
from flask import Flask, jsonify, request

try:
    from tefas import Crawler
    TEFAS_AVAILABLE = True
except ImportError:
    TEFAS_AVAILABLE = False

BASE_DIR = Path(__file__).resolve().parent
HOLDINGS_FILE = BASE_DIR / "holdings.json"
HISTORY_PATH = BASE_DIR / "history.json"
CACHE_TTL_SECONDS = 180

GIST_ID = os.getenv("GITHUB_GIST_ID", "").strip()
GIST_TOKEN = os.getenv("GITHUB_GIST_TOKEN", "").strip()
GIST_FILES = ("holdings.json", "history.json")

_gist_lock = threading.Lock()
_initial_sync_done = False

FX_TICKERS = {
    "USD": "USDTRY=X",
    "EUR": "EURTRY=X",
    "DKK": "DKKTRY=X",
    "CAD": "CADTRY=X",
    "NOK": "NOKTRY=X",
}

CROSS_FALLBACKS = {
    "DKK": ("EUR", "EURDKK=X", 7.4604),
    "CAD": ("USD", "USDCAD=X", None),
    "NOK": ("USD", "USDNOK=X", None),
}

app = Flask(__name__, static_folder="static", static_url_path="")
_cache = {"timestamp": 0.0, "payload": None}


def _gist_headers() -> dict:
    return {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def sync_from_gist(force: bool = False) -> None:
    global _initial_sync_done
    if not (GIST_ID and GIST_TOKEN):
        return
    with _gist_lock:
        if _initial_sync_done and not force:
            return
        try:
            resp = requests.get(
                f"https://api.github.com/gists/{GIST_ID}",
                headers=_gist_headers(),
                timeout=15,
            )
            if resp.status_code != 200:
                return
            files = resp.json().get("files", {})
            for name in GIST_FILES:
                info = files.get(name)
                if not info:
                    continue
                content = info.get("content")
                if content is None and info.get("raw_url"):
                    raw_resp = requests.get(info["raw_url"], timeout=15)
                    if raw_resp.status_code == 200:
                        content = raw_resp.text
                if content is not None:
                    target = BASE_DIR / name
                    tmp = target.with_suffix(".json.tmp")
                    tmp.write_text(content, encoding="utf-8")
                    tmp.replace(target)
            _initial_sync_done = True
        except Exception:
            pass


def push_to_gist(names: tuple[str, ...] = GIST_FILES) -> None:
    if not (GIST_ID and GIST_TOKEN):
        return
    payload_files = {}
    for name in names:
        path = BASE_DIR / name
        if path.exists():
            payload_files[name] = {"content": path.read_text(encoding="utf-8")}
    if not payload_files:
        return
    with _gist_lock:
        try:
            requests.patch(
                f"https://api.github.com/gists/{GIST_ID}",
                headers=_gist_headers(),
                json={"files": payload_files},
                timeout=15,
            )
        except Exception:
            pass


def fetch_quote(symbol: str):
    try:
        hist = yf.Ticker(symbol).history(period="5d", auto_adjust=False)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return None
        closes = hist["Close"].dropna()
        if len(closes) < 2:
            return None
        prev_c, last_c = float(closes.iloc[-2]), float(closes.iloc[-1])
        if prev_c == 0:
            return None
        return {
            "symbol": symbol,
            "price": round(last_c, 4),
            "prev_close": round(prev_c, 4),
            "pct": round(((last_c - prev_c) / prev_c) * 100.0, 2),
        }
    except Exception:
        return None


def fetch_tefas(fund_code: str, fallback_price: float):
    if not TEFAS_AVAILABLE:
        return fallback_price, "holdings.json"
    try:
        crawler = Crawler()
        end_dt = datetime.now()
        start_dt = end_dt - timedelta(days=7)
        df = crawler.fetch(
            start=start_dt.strftime("%Y-%m-%d"),
            end=end_dt.strftime("%Y-%m-%d"),
            name=fund_code,
            kind="YAT",
        )
        if df is not None and not df.empty and "price" in df.columns:
            if "date" in df.columns:
                df = df.sort_values("date")
            dt = str(df.iloc[-1]["date"])[:10] if "date" in df.columns else "TEFAS"
            return float(df.iloc[-1]["price"]), dt
    except Exception:
        pass
    return fallback_price, "holdings.json"


def resolve_fx(quotes: dict):
    fx_map = {}
    for cur in ("USD", "EUR"):
        q = quotes.get(FX_TICKERS[cur])
        if q:
            fx_map[cur] = q
    for cur, (base_cur, div_sym, fixed_peg) in CROSS_FALLBACKS.items():
        direct = quotes.get(FX_TICKERS[cur])
        if direct:
            fx_map[cur] = direct
            continue
        base = fx_map.get(base_cur)
        div = quotes.get(div_sym)
        if base and div and div["price"] and div["prev_close"]:
            p = base["price"] / div["price"]
            prev = base["prev_close"] / div["prev_close"]
            fx_map[cur] = {
                "symbol": f"{cur}TRY*",
                "price": round(p, 4),
                "prev_close": round(prev, 4),
                "pct": round(((p - prev) / prev) * 100.0, 2),
            }
        elif base and fixed_peg:
            fx_map[cur] = {
                "symbol": f"{cur}TRY~",
                "price": round(base["price"] / fixed_peg, 4),
                "prev_close": round(base["prev_close"] / fixed_peg, 4),
                "pct": base["pct"],
            }
    return fx_map


def build_dashboard():
    sync_from_gist()
    config = json.loads(HOLDINGS_FILE.read_text(encoding="utf-8-sig"))
    funds_cfg = config["funds"]

    symbols = set(FX_TICKERS.values()) | {x[1] for x in CROSS_FALLBACKS.values()}
    for fund in funds_cfg.values():
        for h in fund["holdings"]:
            symbols.add(h["symbol"])

    quotes = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        for res in pool.map(fetch_quote, sorted(symbols)):
            if res:
                quotes[res["symbol"]] = res

    fx_map = resolve_fx(quotes)
    total_tl = sum(f.get("my_amount_tl", 0) for f in funds_cfg.values())
    funds_out, overlap_map = [], {}

    for code, fund in funds_cfg.items():
        tefas_price, tefas_date = fetch_tefas(code, fund["fallback_price"])
        my_tl = float(fund.get("my_amount_tl", 0))
        fund_share = (my_tl / total_tl) if total_tl > 0 else 0.0
        eq_target = float(fund.get("total_equity_weight", 98.0))
        cash_w = float(fund.get("cash_weight", 2.0))
        daily_cash = float(fund.get("daily_cash_pct", 0.11))
        daily_fee = float(fund.get("daily_fee_pct", 0.008))

        covered_w, raw_eq_contrib, items = 0.0, 0.0, []
        for h in fund["holdings"]:
            sym, cur, w = h["symbol"], h.get("currency", "USD"), float(h["weight"])
            q = quotes.get(sym)
            if q:
                fx_pct = (fx_map.get(cur) or {}).get("pct", 0.0) if cur != "TRY" else 0.0
                tl_pct = ((1 + q["pct"] / 100.0) * (1 + fx_pct / 100.0) - 1) * 100.0
                covered_w += w
                raw_eq_contrib += (w / 100.0) * tl_pct
                items.append({
                    "symbol": sym, "name": h["name"], "currency": cur, "weight": w,
                    "price": q["price"], "stock_pct": q["pct"], "tl_pct": round(tl_pct, 2),
                })
            else:
                items.append({
                    "symbol": sym, "name": h["name"], "currency": cur, "weight": w,
                    "price": None, "stock_pct": None, "tl_pct": None,
                })
            entry = overlap_map.setdefault(sym, {
                "symbol": sym, "name": h["name"], "currency": cur,
                "funds": [], "effective_weight": 0.0,
            })
            entry["funds"].append({"code": code, "weight": w})
            entry["effective_weight"] += fund_share * w

        items.sort(key=lambda x: x["weight"], reverse=True)
        if covered_w > 0:
            avg_eq_pct = raw_eq_contrib / (covered_w / 100.0)
            eq_contrib = (eq_target / 100.0) * avg_eq_pct
            cash_contrib = (cash_w / 100.0) * daily_cash
            est_pct = eq_contrib + cash_contrib - daily_fee
            est_price = tefas_price * (1 + est_pct / 100.0)
            est_tl_diff = my_tl * (est_pct / 100.0)
            band = round(0.25 + max(0.0, eq_target - covered_w) * 0.025, 2)
        else:
            avg_eq_pct = eq_contrib = cash_contrib = est_pct = est_price = est_tl_diff = band = None

        funds_out.append({
            "code": code, "name": fund["name"],
            "report_date": fund.get("report_date", ""),
            "tefas_price": round(tefas_price, 4), "tefas_date": tefas_date,
            "my_amount_tl": my_tl,
            "total_equity_weight": eq_target,
            "covered_weight": round(covered_w, 2),
            "cash_weight": cash_w,
            "cash_contrib_pct": round(cash_contrib, 3) if cash_contrib is not None else None,
            "daily_fee_pct": daily_fee,
            "estimated_tl_pct": round(est_pct, 2) if est_pct is not None else None,
            "estimated_price": round(est_price, 4) if est_price is not None else None,
            "estimated_tl_diff": round(est_tl_diff, 2) if est_tl_diff is not None else None,
            "band_pct": band,
            "holdings": items,
            "unweighted_holdings": fund.get("unweighted_holdings", []),
        })

    overlaps = sorted(
        ({**e, "effective_weight": round(e["effective_weight"], 2)} for e in overlap_map.values()),
        key=lambda x: (len(x["funds"]) > 1, x["effective_weight"]),
        reverse=True,
    )
    return {"updated_at": datetime.now().strftime("%H:%M:%S"), "fx": fx_map, "funds": funds_out, "overlaps": overlaps}


@app.route("/")
def index():
    return app.send_static_file("index.html")


def _load_history() -> dict:
    if not HISTORY_PATH.exists():
        return {"records": []}
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data
    except Exception:
        pass
    return {"records": []}


def _save_history(data: dict) -> None:
    tmp = HISTORY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(HISTORY_PATH)
    push_to_gist(("history.json",))


def update_accuracy_history(funds: list[dict], as_of_date: str | None = None) -> dict:
    day = as_of_date or datetime.now().strftime("%Y-%m-%d")
    hist = _load_history()
    records = hist["records"]
    by_key = {(r.get("date"), r.get("code")): r for r in records}

    for f in funds:
        code = f.get("code")
        if not code:
            continue
        key = (day, code)
        rec = by_key.get(key)
        if rec is None:
            rec = {
                "date": day,
                "code": code,
                "report_date": f.get("report_date"),
                "estimated_tl_pct": f.get("estimated_tl_pct"),
                "estimated_price": f.get("estimated_price"),
                "actual_price": f.get("tefas_price"),
                "actual_pct": None,
                "error_pct": None,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            records.append(rec)
            by_key[key] = rec
        else:
            rec["estimated_tl_pct"] = f.get("estimated_tl_pct")
            rec["estimated_price"] = f.get("estimated_price")
            if f.get("tefas_price") is not None:
                rec["actual_price"] = f.get("tefas_price")
            rec["updated_at"] = datetime.now().isoformat(timespec="seconds")

    records.sort(key=lambda x: (x.get("date", ""), x.get("code", "")))
    prev_actual = {}
    for r in records:
        code = r.get("code")
        cur_actual = r.get("actual_price")
        est_pct = r.get("estimated_tl_pct")
        if code in prev_actual and prev_actual[code] and cur_actual:
            real_pct = ((cur_actual - prev_actual[code]) / prev_actual[code]) * 100.0
            r["actual_pct"] = round(real_pct, 4)
            if est_pct is not None:
                r["error_pct"] = round(est_pct - real_pct, 4)
        if cur_actual:
            prev_actual[code] = cur_actual

    hist["records"] = records[-180:]
    _save_history(hist)

    summary = {}
    for code in ("YAY", "AOY", "IJC"):
        rows = [r for r in hist["records"] if r.get("code") == code]
        errs = [abs(r["error_pct"]) for r in rows if r.get("error_pct") is not None]
        summary[code] = {
            "mae_pct": round(sum(errs) / len(errs), 3) if errs else None,
            "samples": len(errs),
            "recent": rows[-7:][::-1],
        }
    return summary


@app.route("/api/dashboard")
def api_dashboard():
    force = request.args.get("refresh") == "1"
    now = time.time()
    if not force and _cache["payload"] and (now - _cache["timestamp"] < CACHE_TTL_SECONDS):
        return jsonify(_cache["payload"])
    payload = build_dashboard()
    payload["accuracy"] = update_accuracy_history(payload.get("funds", []))
    _cache["timestamp"] = now
    _cache["payload"] = payload
    return jsonify(payload)


sync_from_gist()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
    @app.route("/api/update-amount", methods=["POST"])
def api_update_amount():
    body = request.get_json(silent=True) or {}
    code = str(body.get("code", "")).upper().strip()
    raw_amount = body.get("amount")

    if not code or raw_amount is None:
        return jsonify({"ok": False, "error": "Eksik parametre"}), 400

    try:
        amount = float(str(raw_amount).replace(",", "."))
        if amount < 0:
            raise ValueError()
    except ValueError:
        return jsonify({"ok": False, "error": "Geçersiz tutar"}), 400

    with _gist_lock:
        if not HOLDINGS_FILE.exists():
            return jsonify({"ok": False, "error": "holdings.json bulunamadı"}), 500
        config = json.loads(HOLDINGS_FILE.read_text(encoding="utf-8-sig"))
        funds = config.get("funds", {})
        if code not in funds:
            return jsonify({"ok": False, "error": f"{code} fonu bulunamadı"}), 404

        funds[code]["my_amount_tl"] = round(amount, 2)
        tmp = HOLDINGS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(HOLDINGS_FILE)

    push_to_gist(("holdings.json",))
    _cache["timestamp"] = 0.0
    _cache["payload"] = None
    return jsonify({"ok": True, "code": code, "my_amount_tl": round(amount, 2)})

