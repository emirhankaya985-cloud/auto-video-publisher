#!/usr/bin/env python3
"""Daily Meta & Threads API Token Expiry Watchdog (0 TL, Telegram <=7 day alert)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

WARN_DAYS = 3

# Known last-updated dates (UTC) for 60-day Threads long-lived tokens (fallback countdown)
THREADS_TOKENS = [
    ("PENGUEN_THREADS_ACCESS_TOKEN", "2026-11-25"),
    ("THREADS_ACCESS_TOKEN", "2026-11-02"),
    ("THREADS_DAILY_LAUGH_LAB_ACCESS_TOKEN", "2026-11-02"),
    ("THREADS_FILM_MAGARASI_ACCESS_TOKEN", "2026-11-02"),
    ("THREADS_GONLE_DUSEN_ACCESS_TOKEN", "2026-11-02"),
    ("THREADS_TARLADAKI_FASULYE_ACCESS_TOKEN", "2026-11-02"),
    ("THREADS_TOONZONE_ACCESS_TOKEN", "2026-11-02"),
]


def _http_get_json(url: str) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "AutoVideoPublisher-TokenWatch/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": {"message": raw[:120]}}
    except Exception as e:
        return 0, {"error": {"message": str(e)[:120]}}


def check_meta_token(token: str, now: datetime) -> dict:
    if not token:
        return {"name": "META_ACCESS_TOKEN", "valid": False, "days_left": 0, "note": "secret missing"}
    url = (
        "https://graph.facebook.com/v21.0/debug_token?"
        + urllib.parse.urlencode({"input_token": token, "access_token": token})
    )
    code, body = _http_get_json(url)
    data = body.get("data") if isinstance(body, dict) else None
    if code == 200 and isinstance(data, dict):
        is_valid = bool(data.get("is_valid"))
        exp = int(data.get("expires_at") or data.get("data_access_expires_at") or 0)
        if exp == 0:
            return {"name": "META_ACCESS_TOKEN", "valid": is_valid, "days_left": 999, "note": "never_expires" if is_valid else "invalid"}
        days_left = int((datetime.fromtimestamp(exp, tz=timezone.utc) - now).total_seconds() // 86400)
        return {"name": "META_ACCESS_TOKEN", "valid": is_valid, "days_left": days_left, "note": f"expires_at={exp}"}
    err = (body.get("error") or {}).get("message", f"HTTP {code}") if isinstance(body, dict) else f"HTTP {code}"
    return {"name": "META_ACCESS_TOKEN", "valid": False, "days_left": 0, "note": str(err)[:100]}


def check_threads_token(name: str, token: str, updated_ymd: str, now: datetime) -> dict:
    if not token:
        return {"name": name, "valid": False, "days_left": 0, "note": "secret missing"}
    url = "https://graph.threads.net/v1.0/me?" + urllib.parse.urlencode({"fields": "id,username", "access_token": token})
    code, body = _http_get_json(url)
    updated_dt = datetime.strptime(updated_ymd, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    est_days_left = 60 - int((now - updated_dt).total_seconds() // 86400)
    if code == 200 and isinstance(body, dict) and body.get("id"):
        return {
            "name": name,
            "valid": True,
            "days_left": est_days_left,
            "note": f"user=@{body.get('username', '?')} (est 60d from {updated_ymd})",
        }
    err = (body.get("error") or {}).get("message", f"HTTP {code}") if isinstance(body, dict) else f"HTTP {code}"
    return {"name": name, "valid": False, "days_left": 0, "note": str(err)[:100]}


def send_telegram(text: str) -> bool:
    bot = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not bot or not chat:
        print("Telegram credentials missing; skipping alert.")
        return False
    url = f"https://api.telegram.org/bot{bot}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML"}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status == 200


def main() -> None:
    now = datetime.now(timezone.utc)
    results = [check_meta_token(os.getenv("META_ACCESS_TOKEN", "").strip(), now)]
    for name, ymd in THREADS_TOKENS:
        results.append(check_threads_token(name, os.getenv(name, "").strip(), ymd, now))

    alerts = [r for r in results if (not r["valid"]) or (r["days_left"] <= WARN_DAYS)]
    summary = {
        "checked_at_utc": now.isoformat(),
        "total_tokens": len(results),
        "alerts_count": len(alerts),
        "results": results,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if alerts:
        header = "<b>⚠️ Auto Video Publisher — Token Süre Tablosu (Son 3-2-1 Gün)</b>\n<pre>"
        rows = [f"{'TOKEN':<22} | {'DURUM':<7} | {'GÜN':>4}"]
        rows.append("-" * 39)
        for r in results:
            short_name = r["name"].replace("_ACCESS_TOKEN", "").replace("THREADS_", "TH_")[:22]
            st = "OK" if r["valid"] else "BOZUK"
            days = f"{r['days_left']}g" if r["valid"] else "0g"
            rows.append(f"{short_name:<22} | {st:<7} | {days:>4}")
        msg = header + "\n".join(rows) + "</pre>"
        sent = send_telegram(msg)
        print("TELEGRAM_ALERT_SENT:", sent)
    else:
        print("ALL_TOKENS_HEALTHY_OVER_3_DAYS")


if __name__ == "__main__":
    main()
