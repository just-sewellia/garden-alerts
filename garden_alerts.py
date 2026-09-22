#!/usr/bin/env python3
"""
Garden alerts for Upperco, MD.
Runs once a day (via GitHub Actions), checks the forecast, and emails you
ONLY when something needs doing. Each alert is sent once (tracked in state.json).

You should never need to edit this file. All the rules live in config.yaml.
"""
import csv
import io
import json
import os
import re
import smtplib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

HERE = Path(__file__).parent
CONFIG = yaml.safe_load((HERE / "config.yaml").read_text())
STATE_PATH = HERE / "state.json"


# ---------------------------------------------------------------- helpers
def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def md(mmdd, year):
    m, d = (int(x) for x in mmdd.split("-"))
    return date(year, m, d)


def in_window(today, start, end):
    s, e = md(start, today.year), md(end, today.year)
    if s <= e:
        return s <= today <= e
    return today >= s or today <= e  # window wraps past New Year


def season_year(today, start, end):
    """Year label for a window, so wrapping windows (Dec-Mar) get one key."""
    s, e = md(start, today.year), md(end, today.year)
    if s > e and today >= s:
        return today.year + 1
    return today.year


def nice(d):
    return d.strftime("%a %b %-d")


def to_int(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def parse_date(text):
    text = (text or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%m.%d.%y", "%m.%d.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


# ---------------------------------------------------------------- state
def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            pass
    return {"sent": {}}


def save_state(state, today):
    cutoff = (today - timedelta(days=400)).isoformat()
    state["sent"] = {k: v for k, v in state["sent"].items() if v >= cutoff}
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------- weather
def get_weather():
    loc = CONFIG["location"]
    params = {
        "latitude": loc["latitude"],
        "longitude": loc["longitude"],
        "timezone": loc["timezone"],
        "temperature_unit": "fahrenheit",
        "daily": "temperature_2m_min,temperature_2m_max",
        "hourly": "soil_temperature_6cm",
        "past_days": 7,
        "forecast_days": 10,
    }
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()

    days = {}
    daily = data["daily"]
    for d, lo, hi in zip(daily["time"], daily["temperature_2m_min"], daily["temperature_2m_max"]):
        if lo is not None and hi is not None:
            days[date.fromisoformat(d)] = {"low": round(lo), "high": round(hi)}

    soil = {}
    for t, v in zip(data["hourly"]["time"], data["hourly"]["soil_temperature_6cm"]):
        if v is not None:
            soil.setdefault(date.fromisoformat(t[:10]), []).append(v)
    for d, vals in soil.items():
        if d in days and len(vals) >= 12:
            days[d]["soil"] = round(sum(vals) / len(vals))
    return days


# ---------------------------------------------------------------- checks
FROST_LEVELS = [  # (rank, config key, label, advice)
    (3, "hard_freeze_f", "HARD FREEZE",
     "Kills tender plants even under light covers. Harvest ripe tomatoes, peppers, "
     "squash, and beans. Bring pots inside. Double-cover anything you want to save."),
    (2, "freeze_f", "Freeze",
     "Cover tender plants (sheets, row cover, milk-jug cloches). Pick anything tender that's ready."),
    (1, "frost_risk_f", "Frost possible",
     "Frost can form on clear, calm nights even above 32F. Cover tender plants to be safe."),
]


def check_frost(days, today, sent, alerts):
    cfg = CONFIG.get("frost", {})
    if not cfg.get("enabled"):
        return
    if not any(in_window(today, p["start"], p["end"]) for p in cfg["active_periods"]):
        return
    for i in range(cfg.get("lookahead_days", 3) + 1):
        d = today + timedelta(days=i)
        if d not in days:
            continue
        lo = days[d]["low"]
        for rank, key, label, advice in FROST_LEVELS:
            if lo <= cfg[key]:
                # skip if we already warned at this level or worse for this date
                if any(f"frost-{r}-{d}" in sent for r in range(rank, 4)):
                    break
                night = f"night of {nice(d - timedelta(days=1))} into {nice(d)}"
                alerts.append(("Frost / freeze",
                               f"{label}: low of {lo}F, {night}. {advice}",
                               f"frost-{rank}-{d}"))
                break


def check_planting(days, today, sent, alerts):
    for c in CONFIG.get("planting_windows", []) or []:
        if not in_window(today, c["start"], c["end"]):
            continue
        key = f"plant-{slug(c['name'])}-{season_year(today, c['start'], c['end'])}"
        if key in sent:
            continue
        n = c.get("days", 3)
        reasons = []

        if "soil_min_f" in c or "soil_max_f" in c:
            check_days = [today + timedelta(days=i) for i in range(-(n - 1), 4)]
            vals = [days[d]["soil"] for d in check_days if d in days and "soil" in days[d]]
            if len(vals) < n:
                continue
            if "soil_min_f" in c and min(vals) < c["soil_min_f"]:
                continue
            if "soil_max_f" in c and max(vals) > c["soil_max_f"]:
                continue
            reasons.append(f"soil (2 in deep) running {min(vals)}-{max(vals)}F")

        if "low_min_f" in c:
            ahead = [days[today + timedelta(days=i)]["low"]
                     for i in range(c.get("lookahead_days", 7))
                     if today + timedelta(days=i) in days]
            if not ahead or min(ahead) < c["low_min_f"]:
                continue
            reasons.append(f"lows stay {min(ahead)}F or warmer for the next {len(ahead)} days")

        why = "; ".join(reasons) if reasons else "window is open"
        alerts.append(("Planting window", f"{c['name']}: {c['action']} ({why}).", key))


def check_calendar(today, sent, alerts):
    for c in CONFIG.get("calendar_reminders", []) or []:
        if not in_window(today, c["start"], c["end"]):
            continue
        key = f"cal-{slug(c['name'])}-{season_year(today, c['start'], c['end'])}"
        if key in sent:
            continue
        end = md(c["end"], today.year)
        alerts.append(("Reminder", f"{c['name']}: {c['action']} (window closes {end.strftime('%b %-d')}).", key))


def check_sap(days, today, sent, alerts):
    cfg = CONFIG.get("sap", {})
    if not cfg.get("enabled") or not in_window(today, cfg["season_start"], cfg["season_end"]):
        return
    season = season_year(today, cfg["season_start"], cfg["season_end"])

    def is_run(d):
        return d in days and days[d]["low"] <= cfg["night_max_f"] and days[d]["high"] >= cfg["day_min_f"]

    upcoming = [today + timedelta(days=i) for i in range(8)]
    run_days = [d for d in upcoming if is_run(d)]

    tap_key = f"sap-tap-{season}"
    if tap_key not in sent and len(run_days) >= cfg["tap_alert_run_days"]:
        alerts.append(("Sap", f"Time to tap the {cfg['tree']} trees: {len(run_days)} freeze/thaw days "
                              f"in the next week ({', '.join(nice(d) for d in run_days)}).", tap_key))

    if tap_key in sent:  # only nag about collecting after you've been told to tap
        for d in (today, today + timedelta(days=1)):
            k = f"sap-run-{d}"
            if is_run(d) and k not in sent:
                alerts.append(("Sap", f"Sap run likely {nice(d)} (low {days[d]['low']}F, high "
                                      f"{days[d]['high']}F). Check and empty buckets that evening.", k))

    warm = [d for d in upcoming if d in days and days[d]["high"] >= cfg["spoil_warning_f"]]
    if tap_key in sent and len(warm) >= 2:
        k = f"sap-warm-{warm[0]}"
        if k not in sent:
            alerts.append(("Sap", f"Warm spell starting {nice(warm[0])} (highs {cfg['spoil_warning_f']}F+). "
                                  "Sap spoils fast when warm: collect daily, keep it cold, boil soon.", k))


def check_plantings_log(today, sent, alerts):
    url = (os.environ.get("PLANTINGS_CSV_URL") or "").strip()
    if not url:
        return
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    rows = csv.DictReader(io.StringIO(r.content.decode("utf-8-sig")))
    heads_up = CONFIG.get("harvest_heads_up_days", 3)
    latest = {}

    for raw in rows:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        crop, d = row.get("crop"), parse_date(row.get("date"))
        if not crop or not d:
            continue
        event = row.get("event") or "planted"

        dth = to_int(row.get("days to harvest"))
        if dth:
            ready = d + timedelta(days=dth)
            key = f"harvest-{slug(crop)}-{d}"
            if ready - timedelta(days=heads_up) <= today <= ready + timedelta(days=14) and key not in sent:
                alerts.append(("Harvest", f"{crop} ({event} {d.strftime('%b %-d')}) should be ready "
                                          f"around {nice(ready)}. Start checking.", key))

        rep = to_int(row.get("repeat every (days)") or row.get("repeat every"))
        if crop.lower() not in latest or d > latest[crop.lower()][1]:
            latest[crop.lower()] = (crop, d, rep)

    for crop, d, rep in latest.values():
        if not rep:
            continue
        due = d + timedelta(days=rep)
        key = f"succession-{slug(crop)}-{d}"
        if due <= today <= due + timedelta(days=21) and key not in sent:
            alerts.append(("Succession sowing", f"Sow another round of {crop} (last one {d.strftime('%b %-d')}). "
                                                "Log it in the sheet when you do.", key))


# ---------------------------------------------------------------- email
def forecast_table(days, today):
    lines = ["Next 7 days (low / high / soil):"]
    for i in range(7):
        d = today + timedelta(days=i)
        if d in days:
            s = days[d].get("soil")
            lines.append(f"  {nice(d):<11} {days[d]['low']:>3}F / {days[d]['high']:>3}F / "
                         f"{str(s) + 'F' if s is not None else '--':>4}")
    return "\n".join(lines)


def send_email(subject, body):
    if os.environ.get("DRY_RUN", "").lower() == "true":
        print(f"--- DRY RUN ---\nSubject: {subject}\n\n{body}")
        return
    user = os.environ["GMAIL_ADDRESS"].strip()
    pw = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
    to = (os.environ.get("ALERT_TO") or "").strip() or user
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)
    print(f"Email sent to {to}: {subject}")


def main():
    today = datetime.now(ZoneInfo(CONFIG["location"]["timezone"])).date()
    state = load_state()
    sent = state["sent"]
    days = get_weather()
    alerts = []

    check_frost(days, today, sent, alerts)
    check_planting(days, today, sent, alerts)
    check_calendar(today, sent, alerts)
    check_sap(days, today, sent, alerts)
    try:
        check_plantings_log(today, sent, alerts)
    except Exception as e:  # a broken sheet link shouldn't kill frost alerts
        alerts.append(("Setup problem", f"Couldn't read your planting log sheet: {e}", f"err-sheet-{today}"))

    prefix = CONFIG.get("email", {}).get("subject_prefix", "[Garden]")
    test = os.environ.get("SEND_TEST", "").lower() == "true"

    if alerts:
        sections = {}
        for section, text, _ in alerts:
            sections.setdefault(section, []).append(text)
        body = "\n\n".join(f"== {s} ==\n" + "\n".join(f"- {t}" for t in items)
                           for s, items in sections.items())
        body += "\n\n" + forecast_table(days, today)
        urgent = any(a[2].startswith("frost-") for a in alerts)
        subject = f"{prefix} {'FROST: ' if urgent else ''}{len(alerts)} thing(s) to do"
        send_email(subject, body)
        for _, _, key in alerts:
            sent[key] = today.isoformat()
    elif test:
        send_email(f"{prefix} Test email: setup works",
                   "Nothing needs doing right now. This is just a test.\n\n" + forecast_table(days, today))
    else:
        print("Nothing to do today.")

    save_state(state, today)


if __name__ == "__main__":
    main()
