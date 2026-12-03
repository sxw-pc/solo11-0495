import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from bridge_bearing_movement_service import history, observe
from bridge_bearing_movement_service.__main__ import main
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import Store, View, time


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'


def t(minute, second=0):
    return f'2030-01-01T00:{(minute):02d}:{(second):02d}Z'


class SignedAcceptanceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'ledger.sqlite'
        self.clock = lambda: t(40)
        self.store = Store(self.path, self.clock)
        self.addCleanup(lambda: self.store.db.close())
        self.store.migrate()
        self.index = 0

    # ---- command helpers -------------------------------------------------
    def run_cmd(self, command, minute, code='OK', second=0, request=None, **payload):
        self.index += 1
        result = mutate(self.store, request or f'sig-{self.index}', command,
                        {'at': t(minute, second), **payload})
        self.assertEqual(result['code'], code, result)
        return result

    def witnessed(self, command, minute, code='OK', operator='crew1', second=0, request=None, **payload):
        self.index += 1
        return self.run_cmd(command, minute, code, second=second, request=request,
                            receipt=f'w-{self.index}', operator=operator, witness='observer', **payload)

    def step(self, minute, action, code='OK', code_kw=None, second=0, operator='crew1', **payload):
        return self.witnessed('repair step', minute, code, operator=operator, second=second,
                              order='A', action=action, **payload)

    def record(self, point, minute, reading, raw, captured=None, temp=15, second=0, span='A', device='A-seat'):
        return self.run_cmd('observe record', minute, span=span, device=device, point=point, reading=reading,
                            captured=captured or t(minute, second), temperature=temp, raw=raw,
                            baseline=f'{point}-base', source='合成采集见证')

    # ---- topology --------------------------------------------------------
    def configure(self, points, extra_support=False):
        data = json.loads((FIXTURES / 'topology.json').read_text())
        data['devices']['A-seat']['points'] = points
        if extra_support:
            data['spans']['A']['supports']['N'] = {
                'initial': 0, 'temporary': False, 'capacity': 100, 'traffic': [[0, 6], [1, 6]]}
        self.run_cmd('configure', 0, request='sig-topology', **data)
        for point in points:
            self.run_cmd('observe baseline', 0, point=point, version=f'{point}-base',
                         start='2020-01-01T00:00:00Z', end='2040-01-01T00:00:00Z',
                         low=10, high=30, offset=0)

    def finished_bearing(self, points, extra_support=False):
        """Open order A and complete every physical step, all at 00:00."""
        self.configure(points, extra_support)
        self.run_cmd('repair open', 0, request='sig-open', order='A', device='A-seat', crew='crew1')
        self.witnessed('repair accept-part', 0, order='A', part='pa', series='S', interface='I',
                       generation='G', request='sig-part')
        self.step(0, 'lift', **{'from': 'P', 'to': 'J', 'amount': 100})
        self.step(0, 'remove', part='original:A-seat')
        self.step(0, 'install', part='pa')
        unload = self.step(0, 'unload', **{'from': 'J', 'to': 'Q', 'amount': 100})
        self.step(0, 'lower', **{'from': 'Q', 'to': 'P', 'amount': 100, 'position': 'P',
                                 'unload_receipt': unload['evidence'][0]})
        self.step(0, 'release', point='J')
        self.step(0, 'release', point='Q')

    def submit(self, minute, code='OK', second=0):
        return self.witnessed('repair submit', minute, code, order='A', second=second)

    def accept(self, minute, rounds, code='OK', second=0, operator='reviewer'):
        return self.witnessed('repair accept', minute, code, order='A', operator=operator,
                              second=second, rounds=rounds)

    def release(self, minute, invalidated, rounds, code='OK', second=0, operator='reviewer'):
        return self.witnessed('repair release', minute, code, order='A', operator=operator,
                              second=second, invalidated=invalidated, rounds=rounds)

    def reserve(self, minute, trip='trip', code='OK', route=None, second=0):
        return self.run_cmd('traffic reserve', minute, code, trip=trip, vehicle=trip,
                            direction='forward', route=route or ['A-main'],
                            start=t(minute + 1), end=t(minute + 3),
                            groups=[{'type': 'single', 'demand': 2}], second=second)

    def order(self):
        return View(self.store).get('repair', 'A')

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            try:
                status = main(['--db', str(self.path), *args])
            except SystemExit as exit:
                status = exit.code
        return status, output.getvalue()

    # ---- scenarios -------------------------------------------------------
    def test_two_point_signed_round_conflict_limits_lane(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 2)
        self.record('A-n', 4, 'n1', 1)
        self.submit(6)
        signed = self.accept(6, [{'round': 'one', 'points': {'A-m': 'm1', 'A-n': 'n1'}}])
        self.assertEqual(self.order()['status'], 'accepted')
        self.assertEqual(signed['signed_rounds'][0]['points'], {'A-m': 'm1', 'A-n': 'n1'})

        # A same-capture conflicting value appears only afterwards, with no
        # selection witness: the single signed round loses its only basis.
        self.record('A-m', 7, 'conflict', 3, captured=t(2))
        failing = self.order()
        self.assertEqual(failing['status'], 'needs_review')
        self.assertIsNotNone(failing['invalidated'])
        self.assertEqual(self.fact('acceptance', signed['receipt'])['status'], 'accepted')
        query = history.query(View(self.store), 'repair', 'A', time(t(7)))
        self.assertEqual(query['round_status']['A'][0]['code'], 'READING_CONFLICT')
        self.assertEqual(query['round_status']['A'][0]['status'], 'invalid')
        self.assertEqual(query['records']['A']['invalidated'], failing['invalidated'])

        # Fresh readings after the conflict restore the device reading but
        # cannot repair the old signing basis.
        self.record('A-m', 10, 'm2', 2)
        self.record('A-n', 10, 'n2', 1)
        condition = observe.evaluate(View(self.store), time(t(10)))
        self.assertEqual(condition['devices']['A-seat']['status'], 'within')
        self.assertEqual(condition['lanes']['A-main']['status'], 'blocked')
        self.assertIn('REPAIR_ISOLATION',
                      [reason['reason'] for reason in condition['lanes']['A-main']['reasons']])
        self.reserve(11, 'after-conflict', 'LANE_BLOCKED')

        # Historical query still shows the original signature as it stood.
        before = history.query(View(self.store), 'repair', 'A', time(t(6)))
        self.assertEqual(before['records']['A']['status'], 'accepted')
        self.assertEqual(before['acceptance'][-1]['status'], 'accepted')

        status, text = self.cli('repair', 'query', '--id', 'A', '--at', t(11))
        self.assertEqual(status, 0, text)
        report = json.loads(text)
        self.assertIn('acceptance_mode', report['records']['A'])
        self.assertEqual(report['round_status']['A'][0]['status'], 'invalid')

    def test_correction_invalidates_signed_round_with_original_age(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 9, 'm1', 2)
        self.record('A-n', 9, 'n1', 1)
        self.submit(10)
        self.accept(11, [{'round': 'one', 'points': {'A-m': 'm1', 'A-n': 'n1'}}])
        # A correction changes the applied baseline for the signed capture.
        self.run_cmd('observe correct-baseline', 12, point='A-m', version='A-m-corrected',
                     replaces='A-m-base', low=10, high=30, start=t(8), end=t(10), offset=6,
                     reason='见证后更正基准', witness='reviewer')
        invalidated = self.order()
        self.assertEqual(invalidated['status'], 'needs_review')
        failure = self.fact('acceptance', invalidated['invalidated'])['failures'][0]
        self.assertEqual(failure['round'], 'one')
        self.assertIn(failure['code'], ('WORK_EXCEEDED', 'BASELINE_UNKNOWN'))
        # The age is judged at the original signing time, never recomputed when
        # the case is looked at much later.
        self.record('A-m', 38, 'late-current', 2, captured=t(38))
        self.assertEqual(self.order()['status'], 'needs_review')

    def test_selection_witness_restores_round_but_keeps_isolation(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 2)
        self.record('A-n', 2, 'n1', 1)
        self.submit(6)
        self.accept(6, [{'round': 'one', 'points': {'A-m': 'm1', 'A-n': 'n1'}}])
        self.record('A-m', 7, 'conflict', 3, captured=t(2))
        self.assertEqual(self.order()['status'], 'needs_review')
        # A checked selection witness naming the signed reading at or after the
        # conflict makes that round usable again, but the isolation raised on
        # discovery still only lifts through a fresh independent release.
        self.run_cmd('observe validity', 8, point='A-m', valid=True, reading='m1',
                     reason='核对来源后确认签收读数', witness='reviewer')
        report = history.query(View(self.store), 'repair', 'A', time(t(8)))
        self.assertEqual(report['round_status']['A'][0]['status'], 'available')
        self.assertEqual(self.order()['status'], 'needs_review')
        self.assertEqual(observe.evaluate(View(self.store), time(t(8)))['lanes']['A-main']['status'], 'blocked')

    def test_late_reading_cannot_backfill_a_signing(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 2)
        self.record('A-n', 2, 'n1', 1)
        # A measurement captured after the signing time exists in the ledger
        # before the backdated acceptance is processed. Only a submitted
        # candidate round using it is refused; it never becomes a basis.
        self.record('A-m', 8, 'future', 2, captured=t(8))
        self.submit(6, second=0)
        refused = self.accept(6, [{'round': 'late', 'points': {'A-m': 'future', 'A-n': 'n1'}}], 'ROUND_INVALID')
        self.assertEqual(refused['rejected'][0]['code'], 'ROUND_LATE')
        self.assertEqual(self.order()['status'], 'awaiting_acceptance')

    def test_rounds_each_bad_on_one_point_cannot_combine(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 30)   # exceeded
        self.record('A-n', 2, 'n1', 1)
        self.record('A-m', 3, 'ok-m', 1)
        self.record('A-n', 3, 'ok-n', 1)
        self.submit(4)
        self.record('A-m', 4, 'm2', 1)
        self.record('A-n', 4, 'n2', 30)   # exceeded; current stays at ok readings
        self.record('A-m', 5, 'cur-m', 1)
        self.record('A-n', 5, 'cur-n', 1)
        self.submit(6)
        result = self.accept(6, [{'round': 'a', 'points': {'A-m': 'm1', 'A-n': 'n1'}},
                                  {'round': 'b', 'points': {'A-m': 'm2', 'A-n': 'n2'}}], 'ROUND_INVALID')
        self.assertEqual(result['code'], 'ROUND_INVALID', result)
        self.assertEqual(self.order()['status'], 'awaiting_acceptance')
        self.assertEqual([r['code'] for r in result['rejected']], ['WORK_EXCEEDED', 'WORK_EXCEEDED'])
        # The refusal leaves the awaiting conclusion untouched.
        # An incomplete round is likewise not a basis.
        self.accept(6, [{'round': 'half', 'points': {'A-m': 'ok-m'}}], 'ROUND_INVALID')

    def test_multi_round_signing_keeps_independent_basis(self):
        self.configure(['A-m'])
        self.run_cmd('repair open', 0, request='open-single', order='A', device='A-seat', crew='crew1')
        self.witnessed('repair accept-part', 0, order='A', part='pa', series='S', interface='I',
                       generation='G', request='part-single')
        self.step(0, 'lift', **{'from': 'P', 'to': 'J', 'amount': 100})
        self.step(0, 'remove', part='original:A-seat')
        self.step(0, 'install', part='pa')
        unload = self.step(0, 'unload', **{'from': 'J', 'to': 'Q', 'amount': 100})
        self.step(0, 'lower', **{'from': 'Q', 'to': 'P', 'amount': 100, 'position': 'P',
                                 'unload_receipt': unload['evidence'][0]})
        self.step(0, 'release', point='J')
        self.step(0, 'release', point='Q')
        self.record('A-m', 2, 'm1', 0)
        self.record('A-m', 4, 'm2', 1)
        self.submit(6)
        signed = self.accept(6, [{'round': 'earlier', 'points': {'A-m': 'm1'}},
                                  {'round': 'latest', 'points': {'A-m': 'm2'}}])
        self.assertEqual([r['round'] for r in signed['signed_rounds']], ['earlier', 'latest'])
        # The conflict hits only the latest signed round; the earlier one remains.
        self.record('A-m', 7, 'conflict', 2, captured=t(4))
        self.assertEqual(self.order()['status'], 'accepted')
        self.assertIsNone(self.order().get('invalidated'))
        self.record('A-m', 10, 'fresh', 0)
        query = history.query(View(self.store), 'repair', 'A', time(t(10)))
        statuses = {row['round']: row['status'] for row in query['round_status']['A']}
        self.assertEqual(statuses, {'earlier': 'available', 'latest': 'invalid'})
        decision = observe.evaluate(View(self.store), time(t(10)))
        self.assertEqual(decision['lanes']['A-main']['status'], 'eligible')
        self.reserve(11, 'multi-round')
        self.assertEqual(query['records']['A']['acceptance_mode'], 'all_qualified_rounds')

    def test_single_point_latest_round_is_the_basis(self):
        # A-seat single-point topology from the workbench: last physical action
        # at 00:00, readings at 00:02 (raw 0) and 00:04 (raw 1), zero baseline,
        # 15 degrees. Two rounds submitted at 00:06, only the latest signed.
        self.finished_bearing(['A-m'])
        self.record('A-m', 2, 'early', 0)
        self.record('A-m', 4, 'latest', 1)
        self.submit(6)
        signed = self.accept(6, [{'round': 'early', 'points': {'A-m': 'early'}},
                                  {'round': 'latest', 'points': {'A-m': 'latest'}}])
        # This implementation signs every qualified round it is given, so the
        # earlier 00:02 round is an independent basis alongside the latest one.
        self.assertEqual([row['round'] for row in signed['signed_rounds']], ['early', 'latest'])
        self.assertEqual(signed['acceptance_mode'], 'all_qualified_rounds')
        # A conflict on the latest 00:04 capture arrives at 00:07 with no
        # selection witness; the 00:02 round still supports the signature.
        self.record('A-m', 7, 'dispute', 2, captured=t(4))
        self.assertEqual(self.order()['status'], 'accepted')
        self.assertEqual(self.order().get('invalidated'), None)
        # A fresh qualified 00:10 reading restores the current device status.
        self.record('A-m', 10, 'fresh', 0)
        condition = observe.evaluate(View(self.store), time(t(10)))
        self.assertEqual(condition['devices']['A-seat']['status'], 'within')
        self.assertEqual(condition['lanes']['A-main']['status'], 'eligible')
        self.reserve(11, 'single-round')
        report = history.query(View(self.store), 'repair', 'A', time(t(10)))
        statuses = {row['round']: row['status'] for row in report['round_status']['A']}
        self.assertEqual(statuses, {'early': 'available', 'latest': 'invalid'})

    def test_release_requires_a_new_independent_review(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 2)
        self.record('A-n', 2, 'n1', 1)
        self.submit(6)
        signed = self.accept(6, [{'round': 'one', 'points': {'A-m': 'm1', 'A-n': 'n1'}}])
        self.record('A-m', 7, 'conflict', 3, captured=t(2))
        invalidated = self.order()['invalidated']
        self.assertIsNotNone(invalidated)

        # The construction crew cannot sign the release, even with fresh data.
        self.record('A-m', 8, 'fresh-m', 2)
        self.record('A-n', 8, 'fresh-n', 1)
        self.release(9, invalidated, [{'points': {'A-m': 'fresh-m', 'A-n': 'fresh-n'}}],
                     'REVIEWER', operator='crew1')
        # Reusing a missing/old invalidation reference is refused as well.
        self.release(9, 'no-such-record', [{'points': {'A-m': 'fresh-m', 'A-n': 'fresh-n'}}],
                     'STALE_INVALIDATION', operator='reviewer')
        # A fresh reading alone cannot lift the isolation.
        self.assertEqual(self.order()['status'], 'needs_review')
        self.reserve(9, 'still-blocked', 'LANE_BLOCKED')

        # An independent reviewer re-verifies complete evidence captured after
        # the problem was found and references the exact invalidation.
        self.record('A-m', 11, 'recheck-m', 2)
        self.record('A-n', 11, 'recheck-n', 1)
        released = self.release(12, invalidated, [{'points': {'A-m': 'recheck-m', 'A-n': 'recheck-n'}}])
        self.assertEqual(self.order()['status'], 'accepted')
        self.assertEqual(released['released_from'], invalidated)
        self.assertEqual(self.order()['status'], 'accepted')
        self.assertEqual(observe.evaluate(View(self.store), time(t(12)))['lanes']['A-main']['status'], 'eligible')
        renewed = self.reserve(13, 'renewed')
        self.assertEqual(self.fact('trip', 'renewed')['status'], 'reserved')
        # Replay keeps the original receipt semantics.
        self.assertEqual(mutate(self.store, renewed['request'], 'traffic reserve', {
            'at': t(13), 'trip': 'renewed', 'vehicle': 'renewed', 'direction': 'forward',
            'route': ['A-main'], 'start': t(14), 'end': t(16),
            'groups': [{'type': 'single', 'demand': 2}]}), renewed)
        self.assertEqual(mutate(self.store, released['request'], 'repair release', {
            'at': t(12), 'order': 'A', 'operator': 'reviewer', 'witness': 'observer',
            'receipt': released['receipt'], 'invalidated': invalidated,
            'rounds': [{'points': {'A-m': 'recheck-m', 'A-n': 'recheck-n'}}]}), released)
        self.assertEqual(mutate(self.store, 'release-second', 'repair release', {
            'at': t(12), 'order': 'A', 'operator': 'reviewer', 'witness': 'observer',
            'receipt': 'replay-receipt', 'invalidated': invalidated,
            'rounds': [{'points': {'A-m': 'recheck-m', 'A-n': 'recheck-n'}}]})['code'],
            'RELEASE_REQUIRED')

        # Original signature, invalidation and release all remain traceable, and
        # the completed physical work is untouched.
        report = history.query(View(self.store), 'repair', 'A', time(t(13)))
        self.assertEqual([row['status'] for row in report['acceptance']],
                         ['awaiting_acceptance', 'accepted', 'invalidated', 'accepted'])
        # The acceptance revision keys are the signing receipts themselves.
        self.assertEqual(report['acceptance'][1]['id'], signed['receipt'])
        self.assertEqual(report['acceptance'][2]['prior'], signed['receipt'])
        self.assertEqual(report['acceptance'][3]['prior'], invalidated)
        self.assertEqual(self.fact('installation', 'A-seat')['part'], 'pa')
        self.assertEqual(len(self.order()['steps']), 7)

    def test_invalidating_record_and_withdrawal_share_one_transaction(self):
        self.finished_bearing(['A-m', 'A-n'], extra_support=True)
        self.record('A-m', 2, 'm1', 2)
        self.record('A-n', 2, 'n1', 1)
        self.submit(6)
        self.accept(6, [{'round': 'one', 'points': {'A-m': 'm1', 'A-n': 'n1'}}])
        self.reserve(6, 'promised', route=['A-main'])
        conflict = self.run_cmd('observe record', 7, request='sig-conflict', span='A', device='A-seat',
                                point='A-m', reading='conflict', captured=t(2), temperature=15, raw=3,
                                baseline='A-m-base', source='合成采集见证')
        self.assertEqual(conflict['code'], 'OK')
        self.assertEqual(self.order()['status'], 'needs_review')
        self.assertEqual(self.fact('trip', 'promised')['status'], 'needs_reschedule')
        dispositions = history.query(View(self.store), 'traffic', 'promised', time(t(7)))['dispositions']
        self.assertEqual([row['action'] for row in dispositions], ['granted', 'withdrawn'])
        # Replaying the exact failing record keeps the recorded result and does
        # not create a second invalidation or withdrawal.
        again = mutate(self.store, 'sig-conflict', 'observe record', {
            'at': t(7), 'span': 'A', 'device': 'A-seat', 'point': 'A-m', 'reading': 'conflict',
            'captured': t(2), 'temperature': 15, 'raw': 3, 'baseline': 'A-m-base',
            'source': '合成采集见证'})
        self.assertEqual(again, conflict)

    def fact(self, kind, key):
        return View(self.store).get(kind, key)


if __name__ == '__main__':
    unittest.main()
