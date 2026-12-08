#!/usr/bin/env python3
"""Timetable-slot estimate of the next 3100 arrival at 07511 when no vehicle is visible.

Shadow only: build_summary.py publishes the slots as summary.json `schedule_eta`; nothing
reads them yet. Arrival times are GBIS-reported pass intervals or arrival_log estimates,
not measured arrivals. Stdlib only, no side effects beyond reading the paths it is given.
"""
import csv
import datetime as dt
import math
import os
import statistics

KST = dt.timezone(dt.timedelta(hours=9))
VERSION = 1
BASIS = 'pooled_weekday_arrivals'

TRUSTED_REASONS = ('observed_arrival', 'estimated_arrival')
PASS_STA_ORDER = 6                 # 07511 on route 3100 (route_pass_log sta_order)
PASS_MAX_WIDTH_SEC = 200           # pass interval wider than this is not used
PASS_MAX_OFFSET_SEC = 600          # pass midpoint must be this close to est_arrival_ts

WINDOW_DAYS = 28                   # calendar days before today
CLUSTER_GAP_SEC = 420              # a larger gap between sorted points starts a new slot
MIN_SLOT_DAYS = 3                  # a slot needs at least this many distinct days ...
MIN_SLOT_DAY_SHARE = 0.5           # ... and at least this share of observed days
EARLY_QUANTILE = 0.05
LATE_QUANTILE = 0.95
SERVED_MARGIN_SEC = 300            # an arrival within [early - m, late + m] serves the slot
OVERDUE_GRACE_SEC = 300            # after late + grace with no arrival the slot is missed


def parse_ts(value):
    """Timezone-aware datetime in KST, or None."""
    try:
        t = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return t.astimezone(KST) if t.tzinfo else None


def seconds_of_day(t):
    return t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6


def as_date(value):
    return value if isinstance(value, dt.date) and not isinstance(value, dt.datetime) else dt.date.fromisoformat(str(value))


def read_csv(path):
    """Rows of a CSV file; [] when the path is empty, missing or unreadable."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, newline='', encoding='utf-8') as f:
            return list(csv.DictReader(f))
    except (OSError, UnicodeDecodeError, csv.Error):
        return []


def quantile(values, p):
    """Linear interpolation between order statistics (numpy 'linear')."""
    vals = sorted(values)
    if not vals:
        return None
    k = (len(vals) - 1) * p
    lo = math.floor(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def pass_midpoints(pass_rows):
    """vehId -> sorted midpoints of 07511 pass intervals no wider than PASS_MAX_WIDTH_SEC."""
    out = {}
    for r in pass_rows or ():
        if not isinstance(r, dict):
            continue
        try:
            if int(str(r.get('sta_order', '')).strip()) != PASS_STA_ORDER:
                continue
        except ValueError:
            continue
        lo, up, veh = parse_ts(r.get('lower_ts')), parse_ts(r.get('upper_ts')), (r.get('veh_id') or '').strip()
        if lo is None or up is None or not veh:
            continue
        width = (up - lo).total_seconds()
        if not 0 <= width <= PASS_MAX_WIDTH_SEC:
            continue
        out.setdefault(veh, []).append(lo + (up - lo) / 2)
    for v in out.values():
        v.sort()
    return out


def arrival_events(arrival_rows, pass_rows=()):
    """Trusted closed trips, each with one arrival time.

    Trusted = departure_reason in TRUSTED_REASONS, parseable est_arrival_ts, non-empty vehId.
    Arrival = the nearest pass midpoint of the same vehicle within PASS_MAX_OFFSET_SEC of
    est_arrival_ts, otherwise est_arrival_ts. Duplicate trips (vehId + first_seen_ts) collapse.
    """
    mids = pass_midpoints(pass_rows)
    events, seen = [], set()
    for r in arrival_rows or ():
        if not isinstance(r, dict) or r.get('departure_reason') not in TRUSTED_REASONS:
            continue
        est, veh = parse_ts(r.get('est_arrival_ts')), (r.get('vehId') or '').strip()
        if est is None or not veh:
            continue
        key = (veh, r.get('first_seen_ts') or est.isoformat())
        if key in seen:
            continue
        seen.add(key)
        best = min(mids.get(veh, ()), key=lambda m: abs((m - est).total_seconds()), default=None)
        if best is not None and abs((best - est).total_seconds()) <= PASS_MAX_OFFSET_SEC:
            at, source = best, 'pass_midpoint'
        else:
            at, source = est, 'est_arrival_ts'
        events.append({'at': at, 'date': at.date(), 'sec': seconds_of_day(at), 'vehId': veh,
                       'est': est, 'source': source})
    events.sort(key=lambda e: e['at'])
    return events


def calendar_status(today, holidays):
    """'open', or why no slot may be produced for `today` (fail closed like historical_slots)."""
    holidays = holidays if isinstance(holidays, dict) else {}
    years, dates = holidays.get('years') or [], holidays.get('dates') or {}
    date = as_date(today)
    if date.isoweekday() > 5:
        return 'weekend'
    if date.year not in years:
        return 'calendar_unknown'
    if date.isoformat() in dates:
        return 'holiday'
    return 'open'


def history_points(events, holidays, today, same_weekday=False):
    """(seconds of day, date) of arrivals in the WINDOW_DAYS before today, Mon-Fri, not holidays."""
    date = as_date(today)
    dates = (holidays if isinstance(holidays, dict) else {}).get('dates') or {}
    points = []
    for e in events:
        d = e['date']
        if not 0 < (date - d).days <= WINDOW_DAYS or d.isoweekday() > 5 or d.isoformat() in dates:
            continue
        if same_weekday and d.weekday() != date.weekday():
            continue
        points.append((e['sec'], d))
    return sorted(points, key=lambda p: (p[0], p[1]))


def cluster(points):
    groups = []
    for point in points:
        if not groups or point[0] - groups[-1][-1][0] > CLUSTER_GAP_SEC:
            groups.append([])
        groups[-1].append(point)
    return groups


def min_slot_days(observed_days, floor=None):
    return max(MIN_SLOT_DAYS if floor is None else floor, math.ceil(MIN_SLOT_DAY_SHARE * observed_days))


def build_slots(events, holidays, today, same_weekday=False, min_days_floor=None):
    """Today's slots from prior arrivals. Rows dated today or later are never used.

    min_days_floor replaces MIN_SLOT_DAYS; only the backtest sensitivity row uses it.
    """
    date = as_date(today)
    result = {'date': date.isoformat(), 'status': calendar_status(date, holidays),
              'observed_days': 0, 'min_days': None, 'slots': []}
    if result['status'] != 'open':
        return result
    points = history_points(events, holidays, date, same_weekday)
    observed = len({d for _, d in points})
    need = min_slot_days(observed, min_days_floor)
    result.update(observed_days=observed, min_days=need)
    for group in cluster(points):
        days = {d for _, d in group}
        if len(days) < need:
            continue
        secs = [s for s, _ in group]
        result['slots'].append({'expected': statistics.median(secs), 'early': quantile(secs, EARLY_QUANTILE),
                                'late': quantile(secs, LATE_QUANTILE), 'earliest': min(secs),
                                'latest': max(secs), 'days': len(days), 'runs': len(secs)})
    result['status'] = 'ready' if result['slots'] else 'no_history' if not points else 'no_slot'
    return result


def choose_slot(slots, now_sec, arrived_secs=()):
    """First slot not yet served whose overdue grace has not passed.

    `arrived_secs` are today's arrival times (seconds of day); only those at or before
    now_sec count. Returns {'slot', 'index', 'state', 'shown'} or None.
    """
    done = [a for a in arrived_secs if a <= now_sec]
    for index, slot in enumerate(slots):
        if any(slot['early'] - SERVED_MARGIN_SEC <= a <= slot['late'] + SERVED_MARGIN_SEC for a in done):
            continue
        if slot['late'] + OVERDUE_GRACE_SEC >= now_sec:
            return {'slot': slot, 'index': index, 'state': 'scheduled' if now_sec <= slot['late'] else 'overdue',
                    'shown': max(slot['expected'], now_sec)}
    return None


def next_estimate(model, now, events):
    """choose_slot for an aware datetime `now`, given the arrival events (any dates)."""
    now = now.astimezone(KST)
    if model.get('date') != now.date().isoformat():
        return None
    arrived = [e['sec'] for e in events if e['date'] == now.date() and e['at'] <= now]
    return choose_slot(model.get('slots', []), seconds_of_day(now), arrived)


def clock_ts(date, sec):
    midnight = dt.datetime.combine(as_date(date), dt.time(), KST)
    return (midnight + dt.timedelta(seconds=round(sec))).isoformat()


def summary_block(arrival_rows, pass_rows, holidays, today):
    """JSON-ready `schedule_eta` for summary.json."""
    model = build_slots(arrival_events(arrival_rows, pass_rows), holidays, today)
    return {'version': VERSION, 'date': model['date'], 'basis': BASIS, 'window_days': WINDOW_DAYS,
            'observed_days': model['observed_days'], 'min_days': model['min_days'], 'status': model['status'],
            'use': 'shadow_not_consumed', 'truth': 'gbis_pass_interval_or_estimate_not_measured',
            'slots': [{'id': f"{model['date']}:{i}",
                       'expected_arrival_ts': clock_ts(model['date'], s['expected']),
                       'early_arrival_ts': clock_ts(model['date'], s['early']),
                       'late_arrival_ts': clock_ts(model['date'], s['late']),
                       'sample_days': s['days'], 'runs': s['runs']} for i, s in enumerate(model['slots'])]}
