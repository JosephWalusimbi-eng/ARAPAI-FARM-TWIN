"""The season pass: UGX 500 per farm per season, the same on every phone. Offline: climate data is
SYNTHETIC, MoMo and SMS are simulated."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from farm_twin import config, i18n, power  # noqa: E402
from farm_twin.api import app  # noqa: E402
from farm_twin.channels import advice, momo, seasonpass, sms_gateway, store, ussd  # noqa: E402
from test_power_and_climate import synthetic_power_response  # noqa: E402

PHONE = "+256770000009"


@pytest.fixture(autouse=True)
def simulated(monkeypatch):
    monkeypatch.setattr(power, "fetch_daily", lambda *a, **k: synthetic_power_response(rain=4.0))
    monkeypatch.setattr(config, "MOMO_MODE", "simulated")
    monkeypatch.setattr(config, "SMS_GATEWAY", "simulated")
    monkeypatch.setattr(config, "SIMULATOR_ENABLED", True)
    advice.clear()
    yield
    advice.clear()


def dial(text="", phone=PHONE):
    return ussd.handle("sess-1", config.USSD_CODE, phone, text)


def buy(phone=PHONE, channel="app", approve=True, today=None):
    p = seasonpass.start(phone, "en", channel=channel, today=today)
    momo.SimulatedMomo().decide(p["ref"], approve)
    return seasonpass.check(p["ref"])


def test_one_price_for_every_phone():
    assert seasonpass.price_text() == "UGX 500"
    assert "2. Full season advice (UGX 500)" in dial("")
    assert seasonpass.info()["price"] == "UGX 500"


def test_season_the_pass_covers():
    # in December the next planting season is Season A of the next year
    assert seasonpass.current_season(dt.date(2026, 12, 8)) == {"season": "A", "year": 2027, "key": "A-2027"}
    # once Season A has started, a pass covers Season B
    assert seasonpass.current_season(dt.date(2027, 3, 15))["key"] == "B-2027"


def test_local_numbers_are_charged_on_the_right_phone():
    assert seasonpass.normalize_phone("0772 123 456") == "+256772123456"
    assert seasonpass.normalize_phone("772123456") == "+256772123456"
    assert seasonpass.normalize_phone("+256 772-123456") == "+256772123456"
    for bad in ("", "0772 123", "12345", "0772 123 456 789 0"):
        with pytest.raises(ValueError):
            seasonpass.normalize_phone(bad)


def test_paid_on_the_app_sends_a_receipt_once_and_restores_by_number():
    p = seasonpass.start(PHONE, "en", channel="app", today=dt.date(2026, 12, 8))
    assert p["status"] == "PENDING" and p["amount"] == "500" and p["season"]["key"] == "A-2027"
    assert seasonpass.check(p["ref"])["status"] == "PENDING" and not sms_gateway.inbox(PHONE)
    momo.SimulatedMomo().decide(p["ref"], True)
    assert seasonpass.check(p["ref"])["paid_at"]
    seasonpass.check(p["ref"])                                     # checking again must not send again
    inbox = sms_gateway.inbox(PHONE)
    assert len(inbox) == 1 and inbox[0]["text"].startswith("Full season advice ") and "UGX 500" in inbox[0]["text"]
    assert "ARAPAI FARM TWIN plan" in inbox[0]["text"] and "choose 2" in inbox[0]["text"]
    assert seasonpass.active("0770 000009", today=dt.date(2026, 12, 20))["ref"] == p["ref"]   # typed the local way
    assert seasonpass.active(PHONE, today=dt.date(2027, 3, 15)) is None                        # next season: new pass
    assert seasonpass.active("+256770000010", today=dt.date(2026, 12, 20)) is None


def test_rejected_on_a_basic_phone_gets_a_no_charge_sms():
    assert dial("2").startswith("CON Full season advice ") and "UGX 500" in dial("2")
    assert dial("2*1").startswith("END Approve the UGX 500")
    ref = momo.SimulatedMomo().pending(store.msisdn(PHONE))[0]["ref"]
    momo.SimulatedMomo().decide(ref, False)
    assert seasonpass.check(ref)["status"] == "REJECTED"
    assert "No money was taken" in sms_gateway.inbox(PHONE)[0]["text"]
    assert seasonpass.active(PHONE) is None and dial("2").startswith("CON Full season advice ")
    assert dial("2*2").startswith("END Cancelled")


def test_a_pass_bought_on_the_app_works_on_the_basic_phone():
    buy(channel="app")
    assert dial("2").startswith("CON Full season advice") and "1. My plan by SMS" in dial("2")
    n = len(sms_gateway.inbox(PHONE))
    assert dial("2*1") == "END " + i18n.t("en", "ussd.pass_sent")
    assert dial("2*2") == "END " + i18n.t("en", "ussd.pass_sent")
    assert dial("2*3") == "END " + i18n.t("en", "ussd.pass_sent")
    texts = [m["text"] for m in reversed(sms_gateway.inbox(PHONE))][n:]   # oldest first
    assert texts[0].startswith("ARAPAI FARM TWIN plan")
    assert texts[1].startswith("ARAPAI FARM TWIN: other good plans") and "2) " in texts[1] and "3) " in texts[1]
    assert "rains are poor" in texts[2]
    assert dial("2*0").startswith("CON ARAPAI FARM TWIN\n1.")


def test_plan_update_from_a_basic_phone():
    buy(channel="ussd")
    assert dial("2*4").startswith("CON Last season you planted:\n1. Maize")
    out = dial("2*4*4")                                           # 4 = beans
    assert out.startswith("END Saved: last season beans")
    assert store.phone_profile(PHONE)["previous_crop"] == "beans"
    assert sms_gateway.inbox(PHONE)[0]["text"].startswith("ARAPAI FARM TWIN plan, after beans")   # newest first
    assert dial("2*4*99") == "END " + i18n.t("en", "ussd.invalid")
    assert dial("2*4").rstrip().endswith("0. Back") and dial("2*4*0").startswith("CON Full season advice")


def test_never_charged_twice():
    first = seasonpass.start(PHONE, "en", channel="ussd")
    # dialling again while the request is on the phone says so, and starts nothing new
    assert dial("2").startswith("END Your UGX 500 payment is waiting")
    assert seasonpass.start(PHONE, "en", channel="app")["ref"] == first["ref"]
    assert len(momo.SimulatedMomo().pending(store.msisdn(PHONE))) == 1
    momo.SimulatedMomo().decide(first["ref"], True)
    seasonpass.check(first["ref"])
    # paid on the basic phone: pressing Pay in the app gives the same pass, no new charge
    again = seasonpass.start(PHONE, "en", channel="app")
    assert again["ref"] == first["ref"] and again["status"] == "SUCCESSFUL"
    assert momo.SimulatedMomo().pending(store.msisdn(PHONE)) == []


def test_sms_keyword_plan_buys_or_resends():
    assert ussd.handle_sms(PHONE, "PLAN").startswith("Approve the UGX 500")
    buy()
    assert ussd.handle_sms(PHONE, "PLAN").startswith("ARAPAI FARM TWIN plan")


def test_planting_reminder_goes_once_and_only_close_to_the_season():
    buy(channel="ussd", today=dt.date(2027, 2, 1))
    n = len(sms_gateway.inbox(PHONE))
    assert seasonpass.send_reminders(dt.date(2027, 2, 1)) == 0          # 28 days before Season A: too early
    assert seasonpass.send_reminders(dt.date(2027, 2, 20)) == 1
    assert seasonpass.send_reminders(dt.date(2027, 2, 21)) == 0          # already reminded
    assert len(sms_gateway.inbox(PHONE)) == n + 1
    msg = sms_gateway.inbox(PHONE)[0]["text"]
    assert "starts in 9 days" in msg and "plant " in msg


@pytest.mark.parametrize("lang", ["en", "lg", "sw", "teo"])
def test_pass_screens_fit_the_ussd_limit(lang):
    store.set_phone_lang(PHONE, lang)
    for text in ["2", "2*2", "2*1", "2"]:      # the last one: a payment is waiting
        out = dial(text, phone="+256770000020")
        assert len(out) - 4 <= ussd.MAX_CHARS and "{" not in out, (lang, text, out)
    buy()
    store.set_phone_lang(PHONE, lang)
    for text in ["2", "2*1", "2*2", "2*3", "2*4", "2*4*1", "2*4*0", "2*0"]:
        out = dial(text)
        assert out[:4] in ("CON ", "END ") and len(out) - 4 <= ussd.MAX_CHARS and "{" not in out, (lang, text, out)


def test_pass_over_http():
    c = TestClient(app)
    info = c.get("/api/app/pass/info").json()
    assert info["price"] == "UGX 500" and set(info["unlocks"]) == {"full_ranking", "scenario_comparison", "map", "plan_updates"}
    assert c.post("/api/app/pass", json={"phone": ""}).status_code == 422
    p = c.post("/api/app/pass", json={"phone": PHONE, "lang": "lg"}).json()
    assert p["channel"] == "app" and c.get("/api/app/pass/active", params={"phone": PHONE}).json()["pass"] is None
    # the simulator's MoMo PIN prompt settles the pass, whichever phone bought it
    assert c.post(f"/api/sim/momo/{p['ref']}", json={"approve": True}).json()["status"] == "SUCCESSFUL"
    assert c.get(f"/api/app/pass/{p['ref']}").json()["status"] == "SUCCESSFUL"
    assert c.get(f"/api/payments/{p['ref']}").json()["status"] == "SUCCESSFUL"
    assert c.get("/api/app/pass/active", params={"phone": PHONE}).json()["pass"]["ref"] == p["ref"]
    assert c.get("/api/app/pass/unknown-ref").status_code == 404
