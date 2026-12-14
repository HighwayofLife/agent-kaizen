import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/delivery-series'
DAY = 86400
T0 = 1_796_000_000 - 1_796_000_000 % DAY  # a UTC midnight


def iso(day, hour=1):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(T0 + day * DAY + hour * 3600, timezone.utc).isoformat()


def packet(ident, day, **extra):
    row = dict(id=ident, ts=iso(day), model='terra', risk='normal', area='sim', status='DONE',
               dispatches=1, rounds=0, fix_origin=None, fixes=[], lines=10, wall_s=600, slot_wait_s=3600)
    row.update(extra)
    return row


def check(day, verdict, unity_s=500, wait=0, packet_id='p1', **extra):
    row = dict(ts_start=T0 + day * DAY + 100, verdict=verdict, unity_s=unity_s, packet=packet_id,
               phases=[dict(name='slot_wait', dur=wait), dict(name='PlayMode', dur=unity_s, stage='A')])
    row.update(extra)
    return row


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], text=True, capture_output=True)


class DeliverySeriesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'proj'
        self.root.mkdir()
        self.out = Path(self.tmp.name) / 'daily.csv'
        self.config = Path(self.tmp.name) / 'config.json'
        self.config.write_text('{}')

    def series(self, *extra):
        result = run('--project', str(self.root), '--config', str(self.config), '--out', str(self.out), *extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.out, newline='') as stream:
            return result, list(csv.DictReader(stream))

    def test_zero_filled_days_and_first_pass(self):
        write(self.root / 'out/packets.jsonl', [
            packet('a', 0), packet('b', 0, rounds=1), packet('c', 0, fix_origin='batch-review', fixes=['a']),
            packet('d', 3, model='gpt-6.1-terra', risk='high', area='tools')])
        _, rows = self.series()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1]['packets'], '0')
        self.assertEqual(rows[1]['first_pass_rate'], '')
        self.assertEqual(rows[0]['packets'], '3')
        self.assertEqual(rows[0]['fix_origin_batch_review'], '1')
        self.assertEqual(rows[0]['fix_share'], '0.3333')
        # packet-report definition: fixes are excluded; a and b are eligible, only a passes first time
        self.assertEqual((rows[0]['first_pass_n'], rows[0]['first_pass_rate']), ('2', '0.5'))
        self.assertEqual((rows[3]['packets_model_terra'], rows[3]['packets_area_other'],
                          rows[3]['packets_risk_high']), ('1', '1', '1'))

    def test_unique_columns_and_family_sums(self):
        long = Path(self.tmp.name) / 'long.csv'
        write(self.root / 'out/packets.jsonl', [
            packet('a', 0), packet('b', 0, model='sol'), packet('c', 0, model='opus-4', fix_origin='owner', fixes=['a']),
            packet('d', 1, model='sol'), packet('e', 1, model='terra', fix_origin='owner', fixes=['a', 'b']),
            packet('f', 2, model='mystery')])
        write(self.root / 'out/metrics/unity-checks.jsonl', [check(0, 'green')])
        _, rows = self.series('--long', str(long))
        header = next(csv.reader(open(self.out)))
        self.assertEqual(len(header), len(set(header)))
        with open(long, newline='') as stream:
            pairs = [(r['date'], r['metric']) for r in csv.DictReader(stream)]
        self.assertEqual(len(pairs), len(set(pairs)))
        fams = [c[len('packets_'):] for c in header if c.startswith('packets_')
                and c[len('packets_'):] in ('terra', 'sol', 'opus', 'other')]
        self.assertEqual(fams, ['opus', 'other', 'sol', 'terra'])
        for row in rows:
            for kind, total in (('packets', 'packets'), ('fix_packets', 'fix_packets'), ('later_fixed', 'later_fixed')):
                self.assertEqual(sum(int(row[f'{kind}_{f}']) for f in fams), int(row[total]), (row['date'], kind))
        self.assertEqual((rows[0]['later_fixed_sol'], rows[0]['later_fixed_terra']), ('1', '1'))

    def test_later_fixed(self):
        write(self.root / 'out/packets.jsonl', [
            packet('a', 0), packet('b', 0), packet('fix', 1, fix_origin='final-audit', fixes=['a']),
            packet('self', 1, fix_origin='owner', fixes=['self'])])
        _, rows = self.series()
        self.assertEqual((rows[0]['later_fixed'], rows[0]['later_fixed_share']), ('1', '0.5'))
        self.assertEqual(rows[1]['later_fixed'], '0')

    def test_unity_red_share_and_p90(self):
        runs = [check(0, 'red', wait=w) for w in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100)]
        runs += [check(0, 'green', wait=0, unity_s=100) for _ in range(10)]
        runs += [check(0, 'skipped'), check(0, 'green', phases=[])]  # skipped and pre-instrumentation rows ignored
        write(self.root / 'out/metrics/unity-checks.jsonl', runs)
        _, rows = self.series()
        row = rows[0]
        self.assertEqual((row['unity_runs'], row['unity_red'], row['unity_skipped']), ('20', '10', '1'))
        self.assertEqual(row['unity_red_share'], '0.5')
        self.assertEqual(row['slot_wait_p90_s'], '80')
        self.assertEqual(row['short_slot_wait_p90_s'], '0')
        self.assertEqual(row['unity_packets'], '1')
        self.assertEqual(row['unity_runs_per_packet'], '20')

    def test_missing_inputs_leave_empty_columns(self):
        write(self.root / 'out/packets.jsonl', [packet('a', 0)])
        result, rows = self.series()
        self.assertEqual(rows[0]['packets'], '1')
        self.assertEqual(rows[0]['unity_runs'], '')
        self.assertIn('unity check log: missing', result.stderr)

    def test_no_inputs_and_long_output(self):
        long = Path(self.tmp.name) / 'long.csv'
        write(self.root / 'out/packets.jsonl', [packet('a', 0)])
        self.series('--long', str(long))
        with open(long, newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertIn({'date': rows[0]['date'], 'metric': 'packets', 'value': '1'}, rows)
        self.assertNotIn('unity_runs', {r['metric'] for r in rows})

    def test_configured_paths(self):
        write(self.root / 'elsewhere.jsonl', [packet('a', 0)])
        self.config.write_text(json.dumps({'projectCommands': {str(self.root.resolve()): {'outcomeLog': 'elsewhere.jsonl'}}}))
        _, rows = self.series()
        self.assertEqual(rows[0]['packets'], '1')

    def test_slot_holds(self):
        write(self.root / 'out/metrics/unity-slots.jsonl', [
            dict(ev='release', ts=T0 + 5, owner='packet_check', hold_s=1800),
            dict(ev='release', ts=T0 + 9, owner='packet_check', hold_s=1800),
            dict(ev='acquire', ts=T0 + 1, owner='batch_suite')])
        _, rows = self.series()
        self.assertEqual(rows[0]['slot_hold_h_packet_check'], '1')

    def test_git_merges(self):
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.com',
                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.com')

        def git(*a):
            subprocess.run(['git', '-C', str(self.root), *a], check=True, capture_output=True, env=env)
        git('init', '-q', '-b', 'main')
        git('commit', '-q', '--allow-empty', '-m', 'base')
        for name, msg in (('x', 'merge x'), ('y', 'merge y\n\nFix-Origin: playtest')):
            git('checkout', '-q', '-b', name, 'main')
            git('commit', '-q', '--allow-empty', '-m', name)
            git('checkout', '-q', 'main')
            git('merge', '-q', '--no-ff', name, '-m', msg)
        _, rows = self.series()
        self.assertEqual((rows[-1]['merges'], rows[-1]['merges_fix_trailer']), ('2', '1'))

    def snapshot(self, out):
        result = run('--project', str(self.root), '--config', str(self.config), '--snapshot', '--out', str(out))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_snapshot_appends_with_one_header_and_failed_gauge_is_empty(self):
        self.config.write_text(json.dumps({'projectCommands': {str(self.root.resolve()): {'gauges': {
            'good': [sys.executable, '-c', 'print(7)'],
            'bad_exit': [sys.executable, '-c', 'import sys; sys.exit(3)'],
            'not_number': [sys.executable, '-c', 'print("x")'],
            'missing': ['/nonexistent/command']}}}}))
        subprocess.run(['git', '-C', str(self.root), 'init', '-q'], check=True)
        (self.root / 'file').write_text('x')
        out = Path(self.tmp.name) / 'snap.csv'
        self.snapshot(out)
        self.snapshot(out)
        lines = out.read_text().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], 'ts,dirty_worktrees,oldest_dirty_h,worktrees_total,good,bad_exit,not_number,missing')
        fields = lines[1].split(',')
        self.assertEqual((fields[1], fields[3], fields[4:]), ('1', '1', ['7', '', '', '']))

    def test_never_writes_into_project(self):
        write(self.root / 'out/packets.jsonl', [packet('a', 0)])
        before = sorted(str(p) for p in self.root.rglob('*'))
        self.series()
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))


if __name__ == '__main__':
    unittest.main()
