"""The season pass: one price for every farmer, on any phone (UGX 500 per farm per season, MTN MoMo).

Fair access: a basic phone and a smartphone pay the same, once a season, and the pass belongs to the
phone NUMBER, so a household that has both pays once. Free on every phone: the best plan (USSD menu 1,
the app's top card), rain and soil. The pass adds, for the season it was bought for:

  smartphone app            basic phone (USSD menu 2, answers sent by SMS)
  full ranking              "Other good plans": the 2nd and 3rd best plans
  dry / wet / hot compare   "If rains are poor": the safest plan in a dry year
  plan updates (settings)   "What I planted last": a new plan for that previous crop
  farm map                  -- (a map cannot be sent by SMS)
  both: the plan by SMS when paid (a receipt), resent free any time, and a planting reminder

A pass covers one planting season: the first season slot the engine plans for (engine.next_slots),
for example Season A 2027. Once that season has started, slot 1 moves on and a new pass is needed.

Flow: start() asks MoMo to request the payment from the farmer's phone and records the pass as PENDING.
check() asks MoMo for the status; when paid it sends the welcome SMS (receipt + plan) exactly once, and
a basic-phone buyer whose payment failed gets an SMS saying no money was taken. check() is called by the
app's polling, the simulator, GET /api/payments/<ref> and (in sandbox mode) a background poller.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
import uuid

from .. import config, engine, i18n
from . import advice, momo, sms_gateway, store

STORE = "season_passes"
CHANNELS = ("app", "ussd", "sms")
PENDING_MINUTES = 5       # a payment request this recent is still on the farmer's phone: never ask twice
REMIND_DAYS = 14          # the planting reminder goes out this many days (or fewer) before the season starts


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def price_text() -> str:
    try:
        amount = f"{int(config.SEASON_PASS_AMOUNT):,}"
    except ValueError:
        amount = config.SEASON_PASS_AMOUNT
    return f"{config.SEASON_PASS_CURRENCY} {amount}"


def current_season(today: dt.date | None = None) -> dict:
    season, year = engine.next_slots(today)[0]
    return {"season": season, "year": year, "key": f"{season}-{year}"}


def season_start(season: dict) -> dt.date:
    return dt.date(season["year"], config.SEASONS[season["season"]]["months"][0], 1)


def info(today: dt.date | None = None) -> dict:
    return {"amount": config.SEASON_PASS_AMOUNT, "currency": config.SEASON_PASS_CURRENCY, "price": price_text(),
            "season": current_season(today), "momo_mode": config.MOMO_MODE, "ussd_code": config.USSD_CODE,
            "unlocks": ["full_ranking", "scenario_comparison", "map", "plan_updates"]}


def normalize_phone(phone: str) -> str:
    """The number a farmer types, in the form MoMo needs. Ugandan local numbers ('0772 123456') get the
    256 country code; a number with a country code is kept. Too short or too long is refused, so a typo
    never sends a payment request to someone else's phone (error prevention)."""
    digits = "".join(ch for ch in phone or "" if ch.isdigit())
    if len(digits) == 10 and digits.startswith("0"):
        digits = "256" + digits[1:]
    elif len(digits) == 9 and digits.startswith("7"):
        digits = "256" + digits
    if not 11 <= len(digits) <= 15 or digits.startswith("0"):
        raise ValueError("phone number not valid")
    return "+" + digits


def _public(p: dict) -> dict:
    return {k: p.get(k) for k in ("ref", "phone", "farm_id", "season", "channel", "amount", "currency", "status",
                                  "reason", "paid_at", "created_at")}


def start(phone: str, lang: str, channel: str = "app", farm_id: str | None = None, provider=None,
          today: dt.date | None = None) -> dict:
    if channel not in CHANNELS:
        raise ValueError(f"unknown channel {channel!r}")
    provider = provider or momo.get_provider()
    phone = normalize_phone(phone)
    farm_id = farm_id or config.PILOT_FARM["farm_id"]
    season = current_season(today)
    # Error prevention: never charge twice. Already paid (on any phone) -> that pass; a request still
    # waiting on the phone -> that request, not a second one.
    paid = active(phone, farm_id, today)
    if paid:
        return paid
    waiting = pending(phone, farm_id, today)
    if waiting:
        return waiting
    external_id = uuid.uuid4().hex[:16]
    ref = provider.request_to_pay(store.msisdn(phone), config.SEASON_PASS_AMOUNT, config.SEASON_PASS_CURRENCY,
                                  external_id, i18n.t(lang, "momo.pass_message", price=price_text()),
                                  f"ARAPAI FARM TWIN season pass {season['key']}")
    p = {"ref": ref, "phone": phone, "lang": lang, "farm_id": farm_id, "season": season, "channel": channel,
         "product": "season_pass", "provider": provider.name, "amount": config.SEASON_PASS_AMOUNT,
         "currency": config.SEASON_PASS_CURRENCY, "external_id": external_id, "status": "PENDING",
         "created_at": _now()}
    store.update(STORE, {}, lambda d: d.__setitem__(ref, p))
    if provider.name == "sandbox":
        threading.Thread(target=poll_until_final, args=(ref,), daemon=True).start()
    return _public(p)


def known(ref: str) -> bool:
    return ref in store.load(STORE, {})


def check(ref: str, provider=None, gateway=None) -> dict:
    # One check at a time, so the app, the simulator and the poller can never all send the welcome SMS.
    with store.LOCK:
        p = store.load(STORE, {}).get(ref)
        if not p:
            raise momo.PaymentError(f"unknown season pass {ref}")
        if p["status"] in momo.FINAL_OK | momo.FINAL_FAIL:
            return _public(p)  # settled: never changes, never sends again
        st = (provider or momo.get_provider()).status(ref)
        changes = {"status": st["status"], "reason": st.get("reason"), "checked_at": _now()}
        gateway = gateway or sms_gateway.get_gateway()
        lang = p["lang"]
        if st["status"] in momo.FINAL_OK:
            changes["paid_at"] = _now()
            # Closure on every phone: a receipt, the plan, and where the rest of the pass is.
            plan = advice.plan_sms(lang, store.phone_profile(p["phone"]).get("previous_crop"))
            gateway.send(p["phone"], i18n.t(lang, "sms.pass_receipt", price=price_text(),
                                            season=season_label(lang, p["season"])) + " " + plan["text"]
                         + "\n" + i18n.t(lang, "sms.pass_more", code=config.USSD_CODE))
        elif st["status"] in momo.FINAL_FAIL and p["channel"] != "app":
            # the app says so on screen; a basic phone needs the SMS
            gateway.send(p["phone"], i18n.t(lang, "sms.payment_failed", code=config.USSD_CODE))

        def put(d):
            d[ref].update(changes)
            return _public(d[ref])
        return store.update(STORE, {}, put)


def active(phone: str, farm_id: str | None = None, today: dt.date | None = None) -> dict | None:
    """The paid pass for this phone, farm and the current season, if there is one."""
    phone = normalize_phone(phone)
    farm_id = farm_id or config.PILOT_FARM["farm_id"]
    key = current_season(today)["key"]
    for p in store.load(STORE, {}).values():
        if (p["phone"] == phone and p["farm_id"] == farm_id and p["season"]["key"] == key
                and p["status"] in momo.FINAL_OK):
            return _public(p)
    return None


def pending(phone: str, farm_id: str | None = None, today: dt.date | None = None) -> dict | None:
    """A payment request for this number and season made in the last PENDING_MINUTES, still unanswered."""
    phone = normalize_phone(phone)
    farm_id = farm_id or config.PILOT_FARM["farm_id"]
    key = current_season(today)["key"]
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=PENDING_MINUTES)
    for ref, p in store.load(STORE, {}).items():
        if (p["phone"] == phone and p["farm_id"] == farm_id and p["season"]["key"] == key
                and p["status"] not in momo.FINAL_OK | momo.FINAL_FAIL
                and dt.datetime.fromisoformat(p["created_at"]) >= since):
            p = check(ref)              # it may have been answered meanwhile
            if p["status"] in momo.FINAL_OK:
                return p
            if p["status"] not in momo.FINAL_FAIL:
                return p
    return None


def season_label(lang: str, season: dict) -> str:
    from .. import sms
    return sms.season_label(lang, season["season"], season["year"])


def send_reminders(today: dt.date | None = None, gateway=None) -> int:
    """Planting reminder: one SMS to every pass holder of the coming season, REMIND_DAYS or fewer
    days before it starts. Safe to run every day (each pass is reminded once). Returns how many were sent."""
    today = today or dt.date.today()
    season = current_season(today)
    days = (season_start(season) - today).days
    if days > REMIND_DAYS:
        return 0
    gateway = gateway or sms_gateway.get_gateway()
    sent = 0
    with store.LOCK:
        passes = store.load(STORE, {})
        for p in passes.values():
            if (p["season"]["key"] != season["key"] or p["status"] not in momo.FINAL_OK
                    or p.get("reminded_at")):
                continue
            lang = p["lang"]
            res, _, _ = advice.advice(lang, store.phone_profile(p["phone"]).get("previous_crop"))
            crop = i18n.t(lang, f"crop.{res.rows[0]['rotation'][0]}")
            gateway.send(p["phone"], i18n.t(lang, "sms.pass_reminder", season=season_label(lang, season),
                                            days=days, crop=crop, code=config.USSD_CODE))
            p["reminded_at"] = _now()
            sent += 1
        store.save(STORE, passes)
    return sent


def poll_until_final(ref: str, tries: int = 24, wait: float = 5.0) -> dict | None:
    """Sandbox mode: check every few seconds until the payment settles (about 2 minutes)."""
    p = None
    for _ in range(tries):
        try:
            p = check(ref)
        except Exception:  # network trouble: try again on the next round
            pass
        if p and p["status"] in momo.FINAL_OK | momo.FINAL_FAIL:
            break
        time.sleep(wait)
    return p
