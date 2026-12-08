"""Send the season-pass planting reminder by SMS.

    python scripts/send_reminders.py

Run it once a day (a cron job, or a Render cron job). Every farmer with a paid pass for the coming season
gets one SMS in their language, 14 days or fewer before the season starts; each pass is reminded only once,
so running it again sends nothing new. SMS go through the configured gateway (simulated by default).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from farm_twin.channels import seasonpass  # noqa: E402


def main() -> int:
    n = seasonpass.send_reminders()
    print(f"Planting reminders sent: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
