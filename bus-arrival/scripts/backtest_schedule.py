#!/usr/bin/env python3
"""Score "next 3100 arrival" estimates during no-vehicle polls (on demand, not in session.sh).

Truth = the next trusted arrival the same day (pass-interval midpoint when matched, else
est_arrival_ts): a GBIS-reported or estimated time, not a measured arrival.
"""
import argparse
import datetime as dt
import hashlib
import json
from collections import defaultdict
from pathlib import Path

import schedule_model as sm

EVAL_START = dt.date(2026, 11, 10)     # route_pass_log starts here
WINDOW_START_SEC = 16 * 3600
WINDOW_END_SEC = 22 * 3600             # collection window [16:00, 22:00)
EVAL_LAST_SEC = 21 * 3600 + 45 * 60    # evaluation polls up to 21:45
MIN_DAY_POLLS = 300                    # an evaluation day needs more than this many window polls
POLL_WEIGHT_CAP_SEC = 180              # time weight of one poll for the no-vehicle share
SENSITIVITY_MIN_DAYS = 2               # same-weekday row with a looser minimum (<=4 same weekdays in 28 days)

PAGE_WINDOW_DAYS = 28                  # dashboard.js historyPoints
PAGE_SLOT_GAP_MIN = 10                 # dashboard.js SLOT_GAP_MIN


def has_vehicle(row):
    return (row.get('vehId') or '') not in ('', '0')


# ---------- (a) port of dashboard.js historyPoints + historicalNext ----------
def page_rows(arrival_rows):
    """Rows historyPoints can use regardless of `now`: trusted reason, parseable time, numeric vehId != 0."""
    out = []
    for r in arrival_rows:
        if r.get('departure_reason') not in sm.TRUSTED_REASONS:
            continue
        at = sm.parse_ts(r.get('est_arrival_ts'))
        try:
            veh = float(r.get('vehId') or '')
        except ValueError:
            continue
        if at is None or not veh:
            continue
        first = sm.parse_ts(r.get('first_seen_ts'))
        out.append({'at': at, 'date': at.date(), 'minute': at.hour * 60 + at.minute,
                    'key': (str(r.get('vehId')), (first or at).timestamp())})
    return out


def page_points(rows, now):
    today = now.date()
    cutoff = today - dt.timedelta(days=PAGE_WINDOW_DAYS)
    seen, points = set(), []
    for r in rows:
        if r['at'] >= now or r['date'] < cutoff or r['date'] >= today or r['date'].weekday() != today.weekday():
            continue
        if r['key'] in seen:
            continue
        seen.add(r['key'])
        points.append(r)
    return sorted(points, key=lambda p: p['at'])


def page_next(points, now):
    """Seconds of day shown by historicalNext, or None."""
    if not points:
        return None
    total_days = len({p['date'] for p in points})
    slots = []
    for p in sorted(points, key=lambda p: p['minute']):
        if not slots or p['minute'] - slots[-1]['minutes'][-1] > PAGE_SLOT_GAP_MIN:
            slots.append({'minutes': [p['minute']], 'dates': {p['date']}})
        else:
            slots[-1]['minutes'].append(p['minute'])
            slots[-1]['dates'].add(p['date'])
    now_sec = sm.seconds_of_day(now)
    for s in slots:
        if total_days >= 2 and len(s['dates']) < 2:
            continue
        median = s['minutes'][(len(s['minutes']) - 1) // 2]   # lower median
        if median * 60 < now_sec:
            continue
        return median * 60
    return None


# ---------- evaluation ----------
def window_polls(predict_rows):
    polls = defaultdict(list)
    for r in predict_rows:
        t = sm.parse_ts(r.get('ts_kst'))
        if t is not None and WINDOW_START_SEC <= sm.seconds_of_day(t) < WINDOW_END_SEC:
            polls[t.date()].append((t, has_vehicle(r)))
    for v in polls.values():
        v.sort(key=lambda p: p[0])
    return polls


def no_vehicle_exposure(polls, days):
    total = nobus = 0.0
    stretches, censored = [], []
    for d in days:
        ps = polls[d]
        start = None
        for i, (t, has) in enumerate(ps):
            if i + 1 < len(ps):
                w = min((ps[i + 1][0] - t).total_seconds(), POLL_WEIGHT_CAP_SEC)
                total += w
                nobus += 0 if has else w
            if not has and start is None:
                start = t
            elif has and start is not None:
                stretches.append((t - start).total_seconds() / 60)
                start = None
        if start is not None:
            censored.append((ps[-1][0] - start).total_seconds() / 60)
    q = lambda v, p: round(sm.quantile(v, p), 1) if v else None
    return {'time_weighted_no_vehicle_share': round(nobus / total, 4) if total else None,
            'no_vehicle_min_per_day': round(nobus / 60 / len(days), 1) if days else None,
            'window_min_per_day': round(total / 60 / len(days), 1) if days else None,
            'poll_weight_cap_sec': POLL_WEIGHT_CAP_SEC,
            'stretches_min': {'closed': len(stretches), **{f'p{int(p * 100):02}': q(stretches, p) for p in (.1, .25, .5, .75, .9)},
                              'max': round(max(stretches), 1) if stretches else None,
                              'over_30_min_share': round(sum(s > 30 for s in stretches) / len(stretches), 4) if stretches else None,
                              'open_at_last_poll': len(censored),
                              'note': 'from first no-vehicle poll to the next vehicle poll; stretches still open at the last poll of a day are counted only in open_at_last_poll'}}


def metrics(errors, n, bound=None):
    out = {'points': n, 'estimates': len(errors), 'shown_share': round(len(errors) / n, 4) if n else None}
    if errors:
        ab = [abs(x) for x in errors]
        out.update(mae_min=round(sum(ab) / len(ab), 2),
                   p05_min=round(sm.quantile(errors, .05), 1), p50_min=round(sm.quantile(errors, .5), 1),
                   p95_min=round(sm.quantile(errors, .95), 1),
                   within_3_min_share=round(sum(x <= 3 for x in ab) / len(ab), 4),
                   off_over_10_min_share=round(sum(x > 10 for x in ab) / len(ab), 4),
                   earlier_over_5_min_share=round(sum(x < -5 for x in errors) / len(errors), 4))
    if bound is not None:
        out['early_bound_held_share'] = round(sum(bound) / len(bound), 4) if bound else None
    return out


def analyze(predict_rows, arrival_rows, pass_rows, holidays):
    events = sm.arrival_events(arrival_rows, pass_rows)
    by_day = defaultdict(list)
    for e in events:
        by_day[e['date']].append(e)
    rows_for_page = page_rows(arrival_rows)
    polls = window_polls(predict_rows)
    days = sorted(d for d, ps in polls.items() if d >= EVAL_START and len(ps) > MIN_DAY_POLLS)
    errors = {'page_same_weekday': [], 'slot_pooled_weekdays': [], 'slot_same_weekday': [], 'slot_same_weekday_min2': []}
    bound, states = [], defaultdict(int)
    n, per_day = 0, {}
    models = {}
    for d in days:
        models[d] = {'pooled': sm.build_slots(events, holidays, d), 'weekday': sm.build_slots(events, holidays, d, True),
                     'weekday_min2': sm.build_slots(events, holidays, d, True, SENSITIVITY_MIN_DAYS)}
        day_points = 0
        for t, has in polls[d]:
            if has or sm.seconds_of_day(t) > EVAL_LAST_SEC:
                continue
            actual = next((e for e in by_day[d] if e['at'] >= t), None)
            if actual is None:
                continue
            n += 1
            day_points += 1
            shown = page_next(page_points(rows_for_page, t), t)
            if shown is not None:
                errors['page_same_weekday'].append((actual['sec'] - shown) / 60)
            for key, name in (('pooled', 'slot_pooled_weekdays'), ('weekday', 'slot_same_weekday'),
                              ('weekday_min2', 'slot_same_weekday_min2')):
                pick = sm.next_estimate(models[d][key], t, events)
                if pick is None:
                    continue
                errors[name].append((actual['sec'] - pick['shown']) / 60)
                if key == 'pooled':
                    bound.append(actual['sec'] >= pick['slot']['early'] - 60)
                    states[pick['state']] += 1
        per_day[d.isoformat()] = {'points': day_points, 'pooled_slots': len(models[d]['pooled']['slots']),
                                  'pooled_status': models[d]['pooled']['status'],
                                  'observed_days': models[d]['pooled']['observed_days']}
    last = days[-1] if days else None
    fmt = lambda s: '%02d:%02d:%02d' % (int(s) // 3600, int(s) % 3600 // 60, int(s) % 60)
    return {
        'scope': 'no-vehicle polls 16:00-21:45 on evaluation days that have a later trusted arrival the same day',
        'truth': 'next trusted arrival: route_pass_log 07511 midpoint when matched, else arrival_log est_arrival_ts; not a measured arrival',
        'error_sign': 'actual - shown, minutes; negative = bus came earlier than shown',
        'evaluation_days': [d.isoformat() for d in days],
        'evaluation_points': n,
        'arrival_sources': {s: sum(e['source'] == s for e in events) for s in ('pass_midpoint', 'est_arrival_ts')},
        'no_vehicle': no_vehicle_exposure(polls, days),
        'estimators': {
            'page_same_weekday': {'label': 'dashboard.js historyPoints + historicalNext port', **metrics(errors['page_same_weekday'], n)},
            'slot_pooled_weekdays': {'label': 'schedule_model, Mon-Fri pooled', **metrics(errors['slot_pooled_weekdays'], n, bound),
                                     'states': dict(states)},
            'slot_same_weekday': {'label': 'schedule_model, same weekday only', **metrics(errors['slot_same_weekday'], n)},
            'slot_same_weekday_min2': {'label': f'sensitivity: same weekday only, minimum days {SENSITIVITY_MIN_DAYS} instead of {sm.MIN_SLOT_DAYS}',
                                       **metrics(errors['slot_same_weekday_min2'], n)},
        },
        'per_day': per_day,
        'last_day_slots': [{'expected': fmt(s['expected']), 'early': fmt(s['early']), 'late': fmt(s['late']),
                            'days': s['days'], 'runs': s['runs']} for s in models[last]['pooled']['slots']] if last else [],
        'constants': {k: getattr(sm, k) for k in ('WINDOW_DAYS', 'CLUSTER_GAP_SEC', 'MIN_SLOT_DAYS', 'MIN_SLOT_DAY_SHARE',
                                                  'EARLY_QUANTILE', 'LATE_QUANTILE', 'SERVED_MARGIN_SEC', 'OVERDUE_GRACE_SEC',
                                                  'PASS_MAX_WIDTH_SEC', 'PASS_MAX_OFFSET_SEC')},
    }


def load_holidays(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--base', default='bus-arrival')
    p.add_argument('--output', default='bus-arrival/reports/schedule-backtest.json')
    args = p.parse_args()
    base = Path(args.base)
    names = ('predict_log.csv', 'arrival_log.csv', 'route_pass_log.csv', 'holidays.json')
    report = analyze(sm.read_csv(base / names[0]), sm.read_csv(base / names[1]), sm.read_csv(base / names[2]),
                     load_holidays(base / names[3]))
    report['source'] = {'sha256': {n: hashlib.sha256((base / n).read_bytes()).hexdigest() if (base / n).exists() else None
                                   for n in names}}
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: report[k] for k in ('evaluation_points', 'no_vehicle', 'estimators')}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
