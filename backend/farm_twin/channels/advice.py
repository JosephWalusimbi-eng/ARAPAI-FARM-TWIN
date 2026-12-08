"""Hosted engine results for USSD and SMS, cached so a menu answers within a second.

USSD sessions time out after a few seconds, so the ranking for each language (and previous crop, which
a season-pass holder can set from the phone) is computed once and reused for ADVICE_TTL seconds.
"""
from __future__ import annotations

import time

from .. import climate, engine, i18n, sms, soil
from ..crops import CROPS
from ..sources import farm_table

ADVICE_TTL = 600
_CACHE: dict[tuple, tuple[float, tuple]] = {}


def clear() -> None:
    _CACHE.clear()


def _farm(previous_crop: str | None) -> dict:
    """The pilot farm, with last season's crop as the farmer reported it (same rule as the app's settings)."""
    farm = soil.pilot_farm()
    if previous_crop in CROPS:
        farm = {**farm, "farming_history": dict(farm.get("farming_history") or {})}
        hist = list(farm["farming_history"].get("previous_crops") or [])
        if hist:
            hist[-1] = previous_crop
        else:
            hist.append(previous_crop)
        farm["farming_history"]["previous_crops"] = hist
    return farm


def advice(lang: str, previous_crop: str | None = None):
    """(engine result, climate profile, farm) for the pilot farm in a language."""
    key = (lang, previous_crop if previous_crop in CROPS else None)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ADVICE_TTL:
        return hit[1]
    farm = _farm(key[1])
    loc = farm["location"]
    df, _ = farm_table(loc["latitude"], loc["longitude"], include=("power", "era5"), cache_only=("era5",))
    profile = climate.climate_profile(df)
    res = engine.rank_rotations(profile, farm, lang=lang)
    out = (res, profile, farm)
    _CACHE[key] = (time.time(), out)
    return out


def plan_sms(lang: str, previous_crop: str | None = None) -> dict:
    """The top plan as SMS text and segments."""
    res, profile, farm = advice(lang, previous_crop)
    return sms.plan_sms(res.rows[0], res.meta, farm, lang, profile["period"]["end"])


def others_text(lang: str, previous_crop: str | None = None) -> str:
    """Season pass, basic phone: the 2nd and 3rd best plans (the app's full ranking, by SMS)."""
    res, _, _ = advice(lang, previous_crop)
    lines = [i18n.t(lang, "sms.others_head", n=res.meta["rotations_feasible"])]
    for r in res.rows[1:3]:
        lines.append(f"{r['rank']}) {r['display']}")
    return sms.sanitize("\n".join(lines))


def dry_text(lang: str, previous_crop: str | None = None) -> str:
    """Season pass, basic phone: what to plant if the rains are poor (the app's scenario comparison, by SMS)."""
    res, _, _ = advice(lang, previous_crop)
    top = res.rows[0]
    safest = min(res.rows, key=lambda r: r["ranks"]["dry"])
    if safest is top:
        text = i18n.t(lang, "sms.dry_same", plan=top["display"])
    else:
        text = i18n.t(lang, "sms.dry_other", plan=top["display"], dry=top["ranks"]["dry"], safest=safest["display"])
    return sms.sanitize(text)
