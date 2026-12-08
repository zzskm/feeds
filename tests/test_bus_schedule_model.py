import csv
import datetime as dt
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'bus-arrival' / 'scripts'
BASE = ROOT / 'bus-arrival'
sys.path.insert(0, str(SCRIPTS))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sm = load('bus_schedule_model', 'schedule_model.py')
KST = dt.timezone(dt.timedelta(hours=9))
TODAY = dt.date(2026, 12, 8)            # Tuesday
HOLIDAYS = {'years': [2026], 'dates': {'2026-12-25': 'test'}}
SUMMARY_KEYS = {'runtime_schema_version', 'safety_model', 'safety_audit', 'historical_alerts', 'generated_at',
                'latest', 'latest_valid', 'today', 'prediction_samples', 'valid_prediction_samples',
                'no_bus_samples', 'invalid_samples', 'arrival_records', 'departure_reasons', 'daily',
                'recent_predictions', 'recent_arrivals'}


def at(day, hh, mm, ss=0):
    return dt.datetime.combine(day, dt.time(hh, mm, ss), KST)


def arrival(t, veh='204001379', reason='observed_arrival'):
    return {'departure_reason': reason, 'est_arrival_ts': t.isoformat(), 'vehId': veh,
            'first_seen_ts': (t - dt.timedelta(minutes=10)).isoformat()}


def weekdays_before(today, n):
    days, d = [], today
    while len(days) < n:
        d -= dt.timedelta(days=1)
        if d.isoweekday() <= 5:
            days.append(d)
    return days


def model(rows, today=TODAY, holidays=HOLIDAYS, **kw):
    return sm.build_slots(sm.arrival_events(rows), holidays, today, **kw)


class SlotBuildingTests(unittest.TestCase):
    def test_gap_over_420_seconds_starts_a_new_slot(self):
        rows = []
        for d in weekdays_before(TODAY, 4):
            rows += [arrival(at(d, 17, 0)), arrival(at(d, 17, 7)),        # 420 s apart: same slot
                     arrival(at(d, 17, 14, 1))]                           # 421 s later: new slot
        slots = model(rows)['slots']
        self.assertEqual([(s['runs'], s['days']) for s in slots], [(8, 4), (4, 4)])

    def test_minimum_days_is_three_or_half_of_observed_days(self):
        days = weekdays_before(TODAY, 10)
        rows = [arrival(at(d, 16, 0)) for d in days]                      # every day: observed = 10
        rows += [arrival(at(d, 18, 0)) for d in days[:5]]                 # 5 = ceil(0.5 * 10): kept
        rows += [arrival(at(d, 20, 0)) for d in days[:4]]                 # 4 < 5: dropped
        m = model(rows)
        self.assertEqual((m['observed_days'], m['min_days']), (10, 5))
        self.assertEqual([s['days'] for s in m['slots']], [10, 5])
        two = model([arrival(at(d, 16, 0)) for d in days[:2]])            # floor of 3 days
        self.assertEqual((two['min_days'], two['slots'], two['status']), (3, [], 'no_slot'))

    def test_several_runs_on_one_day_count_once_as_a_day(self):
        days = weekdays_before(TODAY, 3)
        rows = [arrival(at(d, 17, 0)) for d in days] + [arrival(at(days[0], 17, 3), veh='9')]
        slot, = model(rows)['slots']
        self.assertEqual((slot['days'], slot['runs']), (3, 4))

    def test_expected_early_late_are_median_and_interpolated_quantiles(self):
        days = weekdays_before(TODAY, 5)
        rows = [arrival(at(d, 17, i)) for i, d in enumerate(days)]           # 17:00..17:04
        slot, = model(rows)['slots']
        base = 17 * 3600
        self.assertEqual(slot['expected'], base + 120)
        self.assertAlmostEqual(slot['early'], base + 12)                     # 0.05 * 4 * 60
        self.assertAlmostEqual(slot['late'], base + 228)
        self.assertEqual((slot['earliest'], slot['latest']), (base, base + 240))

    def test_rows_dated_today_or_later_are_ignored(self):
        rows = [arrival(at(d, 17, 0)) for d in weekdays_before(TODAY, 4)]
        before = model(rows)
        extra = [arrival(at(TODAY, 17, 30)), arrival(at(TODAY + dt.timedelta(days=1), 17, 30)),
                 arrival(at(TODAY + dt.timedelta(days=7), 18, 0))] * 3
        self.assertEqual(model(rows + extra), before)

    def test_window_is_28_days_and_weekends_and_holidays_are_excluded(self):
        valid = [dt.date(2026, 12, 7), dt.date(2026, 12, 4), dt.date(2026, 11, 30), TODAY - dt.timedelta(days=28)]
        rows = [arrival(at(d, 17, 0)) for d in valid]
        old = [TODAY - dt.timedelta(days=k) for k in (29, 30, 31)]
        weekend = [dt.date(2026, 12, 5), dt.date(2026, 12, 6), dt.date(2026, 11, 28), dt.date(2026, 11, 29)]
        holiday = [dt.date(2026, 12, 1), dt.date(2026, 12, 2), dt.date(2026, 12, 3)]
        rows += [arrival(at(d, 19, 0)) for d in old + weekend + holiday]
        m = model(rows, holidays={'years': [2026], 'dates': {d.isoformat(): 'x' for d in holiday}})
        self.assertEqual(m['observed_days'], 4)
        self.assertEqual([(s['expected'], s['days']) for s in m['slots']], [(17 * 3600, 4)])

    def test_same_weekday_variant_uses_only_that_weekday(self):
        tuesdays = [TODAY - dt.timedelta(days=7 * k) for k in (1, 2, 3)]
        rows = [arrival(at(d, 17, 0)) for d in tuesdays]
        rows += [arrival(at(d, 18, 0)) for d in weekdays_before(TODAY, 8) if d.isoweekday() != 2]
        self.assertEqual([s['expected'] for s in model(rows, same_weekday=True)['slots']], [17 * 3600])
        self.assertEqual([s['expected'] for s in model(rows)['slots']], [18 * 3600])   # 3 of 10 days < 5


class CalendarFailClosedTests(unittest.TestCase):
    rows = [arrival(at(d, 17, 0)) for d in weekdays_before(dt.date(2027, 1, 20), 40)]

    def test_weekend_holiday_and_unknown_year_produce_no_slots(self):
        cases = {dt.date(2026, 12, 12): 'weekend', dt.date(2026, 12, 25): 'holiday',
                 dt.date(2027, 1, 5): 'calendar_unknown'}
        for day, status in cases.items():
            with self.subTest(day=day):
                m = model(self.rows, today=day)
                self.assertEqual((m['status'], m['slots']), (status, []))
        self.assertEqual(model(self.rows, today=TODAY, holidays={})['status'], 'calendar_unknown')
        self.assertEqual(model(self.rows, today=TODAY, holidays=['bad'])['status'], 'calendar_unknown')
        self.assertEqual(model(self.rows, today=TODAY)['status'], 'ready')


class ChooseSlotTests(unittest.TestCase):
    def slots(self):
        return [{'expected': 1000, 'early': 900, 'late': 1100}, {'expected': 2000, 'early': 1900, 'late': 2100}]

    def test_first_slot_scheduled_and_shown_is_never_before_now(self):
        pick = sm.choose_slot(self.slots(), 500)
        self.assertEqual((pick['index'], pick['state'], pick['shown']), (0, 'scheduled', 1000))
        pick = sm.choose_slot(self.slots(), 1050)
        self.assertEqual((pick['index'], pick['state'], pick['shown']), (0, 'scheduled', 1050))

    def test_served_slot_is_skipped(self):
        self.assertEqual(sm.choose_slot(self.slots(), 1050, [1040])['index'], 1)
        self.assertEqual(sm.choose_slot(self.slots(), 700, [600])['index'], 1)       # early - 300 boundary
        self.assertEqual(sm.choose_slot(self.slots(), 700, [599])['index'], 0)
        self.assertEqual(sm.choose_slot(self.slots(), 1300, [600])['index'], 1)
        self.assertEqual(sm.choose_slot(self.slots(), 1400, [1400])['index'], 1)     # late + 300 boundary
        self.assertEqual(sm.choose_slot(self.slots(), 1400, [1350])['index'], 1)
        self.assertIsNone(sm.choose_slot(self.slots()[:1], 1200, [1150]))             # served after late
        # an arrival after now does not count yet
        self.assertEqual(sm.choose_slot(self.slots(), 1000, [1050])['index'], 0)

    def test_overdue_grace_then_next_slot(self):
        pick = sm.choose_slot(self.slots(), 1101)
        self.assertEqual((pick['index'], pick['state'], pick['shown']), (0, 'overdue', 1101))
        self.assertEqual(sm.choose_slot(self.slots(), 1400)['state'], 'overdue')
        pick = sm.choose_slot(self.slots(), 1401)
        self.assertEqual((pick['index'], pick['state']), (1, 'scheduled'))
        self.assertIsNone(sm.choose_slot(self.slots(), 2401))
        self.assertIsNone(sm.choose_slot([], 0))

    def test_next_estimate_uses_only_todays_arrivals_up_to_now(self):
        rows = [arrival(at(d, 17, 0)) for d in weekdays_before(TODAY, 4)]
        rows += [arrival(at(d, 18, 0)) for d in weekdays_before(TODAY, 4)]
        events = sm.arrival_events(rows + [arrival(at(TODAY, 16, 58))])
        m = sm.build_slots(events, HOLIDAYS, TODAY)
        self.assertEqual(sm.next_estimate(m, at(TODAY, 16, 50), events)['index'], 0)
        self.assertEqual(sm.next_estimate(m, at(TODAY, 17, 0), events)['index'], 1)
        self.assertIsNone(sm.next_estimate(m, at(TODAY + dt.timedelta(days=1), 16, 0), events))


class InputTests(unittest.TestCase):
    def test_pass_midpoint_replaces_estimate_only_when_close_and_narrow(self):
        est = at(TODAY, 17, 0)
        row = arrival(est, veh='7')
        def p(lo, up, veh='7', order='6'):
            return {'sta_order': order, 'veh_id': veh, 'lower_ts': lo.isoformat(), 'upper_ts': up.isoformat()}
        e, = sm.arrival_events([row], [p(est - dt.timedelta(seconds=120), est - dt.timedelta(seconds=60))])
        self.assertEqual((e['source'], e['at']), ('pass_midpoint', est - dt.timedelta(seconds=90)))
        for bad in (p(est, est + dt.timedelta(seconds=201)),                       # too wide
                    p(est + dt.timedelta(seconds=650), est + dt.timedelta(seconds=660)),  # too far
                    p(est, est + dt.timedelta(seconds=10), veh='8'),               # other vehicle
                    p(est, est + dt.timedelta(seconds=10), order='12')):           # other stop
            e, = sm.arrival_events([row], [bad])
            self.assertEqual((e['source'], e['at']), ('est_arrival_ts', est))

    def test_missing_or_empty_pass_log(self):
        with tempfile.TemporaryDirectory() as d:
            empty = Path(d) / 'empty.csv'
            empty.write_text('', encoding='utf-8')
            header = Path(d) / 'header.csv'
            header.write_text('ts_kst,veh_id,sta_order,lower_ts,upper_ts\n', encoding='utf-8')
            for path in (Path(d) / 'missing.csv', empty, header, '', None):
                self.assertEqual(sm.read_csv(path), [])
        rows = [arrival(at(d, 17, 0)) for d in weekdays_before(TODAY, 4)]
        block = sm.summary_block(rows, [], HOLIDAYS, TODAY.isoformat())
        self.assertEqual(len(block['slots']), 1)
        self.assertEqual(block['slots'][0]['expected_arrival_ts'], '2026-12-08T17:00:00+09:00')

    def test_malformed_rows_are_skipped(self):
        good = [arrival(at(d, 17, 0)) for d in weekdays_before(TODAY, 3)]
        bad = [{}, None, 'text', {'departure_reason': 'observed_arrival'},
               {'departure_reason': 'observed_arrival', 'est_arrival_ts': 'not a time', 'vehId': '1'},
               {'departure_reason': 'observed_arrival', 'est_arrival_ts': '2026-12-07T17:30:00', 'vehId': '1'},  # naive
               {'departure_reason': 'observed_arrival', 'est_arrival_ts': at(TODAY - dt.timedelta(days=1), 18, 0).isoformat(), 'vehId': ''},
               {**arrival(at(TODAY - dt.timedelta(days=1), 19, 0)), 'departure_reason': 'vanished'}]
        passes = [{}, None, {'sta_order': 'x'}, {'sta_order': '6', 'veh_id': '1', 'lower_ts': 'bad', 'upper_ts': ''},
                  {'sta_order': '6', 'veh_id': '1', 'lower_ts': '2026-12-07T17:00:10+09:00', 'upper_ts': '2026-12-07T17:00:00+09:00'}]
        self.assertEqual(len(sm.arrival_events(good + bad, passes)), 3)
        self.assertEqual(len(model(good + bad)['slots']), 1)

    def test_duplicate_trip_rows_collapse(self):
        row = arrival(at(TODAY - dt.timedelta(days=1), 17, 0))
        self.assertEqual(len(sm.arrival_events([row, dict(row)])), 1)


class BuildSummaryTests(unittest.TestCase):
    def write_inputs(self, base):
        today = dt.datetime.now(KST).date()
        with (base / 'predict.csv').open('w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=['ts_kst', 'vehId', 'predict_sec'])
            w.writeheader()
            w.writerow({'ts_kst': f'{today}T17:00:00+09:00', 'vehId': '12', 'predict_sec': '180'})
        with (base / 'arrival.csv').open('w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=['departure_reason', 'est_arrival_ts', 'vehId', 'first_seen_ts'])
            w.writeheader()
            w.writerows(arrival(at(d, 17, 0)) for d in weekdays_before(today, 6))
        (base / 'holidays.json').write_text(json.dumps({'years': [today.year, today.year + 1], 'dates': {}}), encoding='utf-8')
        return ['--predict', str(base / 'predict.csv'), '--arrival', str(base / 'arrival.csv'),
                '--output', str(base / 'summary.json'), '--pass-log', str(base / 'missing_pass.csv')]

    def test_summary_keeps_existing_keys_and_adds_schedule_eta(self):
        with tempfile.TemporaryDirectory() as d:
            args = self.write_inputs(Path(d))
            subprocess.run([sys.executable, str(SCRIPTS / 'build_summary.py'), *args], check=True)
            summary = json.loads((Path(d) / 'summary.json').read_text(encoding='utf-8'))
        self.assertLessEqual(SUMMARY_KEYS, set(summary))
        eta = summary['schedule_eta']
        self.assertEqual((eta['version'], eta['use'], eta['window_days']), (1, 'shadow_not_consumed', 28))
        self.assertIsInstance(eta['slots'], list)
        if dt.datetime.now(KST).isoweekday() <= 5:
            self.assertEqual(len(eta['slots']), 1)
            self.assertEqual(set(eta['slots'][0]), {'id', 'expected_arrival_ts', 'early_arrival_ts',
                                                     'late_arrival_ts', 'sample_days', 'runs'})

    def test_failure_in_schedule_code_does_not_stop_the_summary(self):
        bs = load('bus_build_summary_under_test', 'build_summary.py')
        with tempfile.TemporaryDirectory() as d:
            args = self.write_inputs(Path(d))
            for patch in (mock.patch.object(bs.schedule_model, 'summary_block', side_effect=ZeroDivisionError),
                          mock.patch.object(bs, 'schedule_model', None)):
                with self.subTest(patch=patch), patch, mock.patch.object(sys, 'argv', ['build_summary.py', *args]):
                    bs.main()
                    summary = json.loads((Path(d) / 'summary.json').read_text(encoding='utf-8'))
                    self.assertLessEqual(SUMMARY_KEYS, set(summary))
                    self.assertEqual(summary['schedule_eta']['slots'], [])
                    self.assertIn(summary['schedule_eta']['error'], ('ZeroDivisionError', 'ImportError'))


@unittest.skipUnless(all((BASE / n).exists() for n in ('predict_log.csv', 'arrival_log.csv', 'holidays.json')),
                     'repository data snapshot not present')
class BacktestSmokeTests(unittest.TestCase):
    def test_backtest_runs_on_repository_snapshot(self):
        bt = load('bus_backtest_schedule', 'backtest_schedule.py')
        report = bt.analyze(sm.read_csv(BASE / 'predict_log.csv'), sm.read_csv(BASE / 'arrival_log.csv'),
                            sm.read_csv(BASE / 'route_pass_log.csv'), bt.load_holidays(BASE / 'holidays.json'))
        json.dumps(report)
        self.assertGreater(report['evaluation_points'], 0)
        for name in ('page_same_weekday', 'slot_pooled_weekdays', 'slot_same_weekday'):
            r = report['estimators'][name]
            self.assertEqual(r['points'], report['evaluation_points'])
            self.assertGreater(r['estimates'], 0)
            self.assertLessEqual(r['p05_min'], r['p50_min'])
            self.assertLessEqual(r['p50_min'], r['p95_min'])
        self.assertTrue(0 < report['no_vehicle']['time_weighted_no_vehicle_share'] < 1)


if __name__ == '__main__':
    unittest.main()
