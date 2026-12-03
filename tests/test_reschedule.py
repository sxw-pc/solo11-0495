"""离线联动改约回归：拟案、裁决、整组换发、撤回与可追溯。"""
import json
import tempfile
import unittest
from pathlib import Path

from bridge_bearing_movement_service import history
from bridge_bearing_movement_service.__main__ import main
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import Store, View, time as normalize


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'
GROUPS = [{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}]


def t(minute, second=0):
    return f'2030-01-01T00:{minute:02d}:{second:02d}Z'


def nt(minute, second=0):
    return normalize(t(minute, second))


class ReschedulePlanTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'ledger.sqlite'
        self.known = t(50)
        self.store = Store(self.path, lambda: self.known)
        self.addCleanup(lambda: self.store.db.close())
        self.store.migrate()
        topology = json.loads((FIXTURES / 'topology.json').read_text())
        self.assertEqual(mutate(self.store, 'topology', 'configure', topology)['code'], 'OK')
        self.index = 0
        self.make_eligible()

    def cmd(self, command, minute, code='OK', key=None, **payload):
        self.index += 1
        result = mutate(self.store, key or f'case-{self.index}', command, {'at': t(minute), **payload})
        self.assertEqual(result['code'], code, result)
        return result

    def baseline(self, point):
        self.index += 1
        return mutate(self.store, f'base-{self.index}', 'observe baseline', {
            'at': t(0), 'point': point, 'version': f'{point}-base',
            'start': '2020-01-01T00:00:00Z', 'end': '2040-01-01T00:00:00Z',
            'low': 10, 'high': 30, 'offset': 10})

    def reading(self, span, lane_device, point=None):
        point = point or f'{span}-m'
        self.index += 1
        return mutate(self.store, f'read-{self.index}', 'observe record', {
            'at': t(1), 'span': span, 'device': lane_device, 'point': point,
            'reading': f'{point}-initial', 'captured': t(1), 'temperature': 15,
            'raw': 12, 'baseline': f'{point}-base', 'source': '采集见证'})

    def make_eligible(self):
        # 全部主车道与 A-aux 在窗口覆盖时段具备可信证据。
        for point in ('A-m', 'B-m', 'C-m'):
            self.baseline(point)
        self.baseline('ab-m')
        self.reading('A', 'A-seat')
        self.reading('B', 'B-seat')
        self.reading('C', 'C-seat')
        self.reading('A', 'AB-joint', 'ab-m')
        self.cmd('observe assess', 2)

    def reserve(self, trip, start, end, route, minute=3, vehicle=None, groups=None, key=None):
        return self.cmd('traffic reserve', minute, trip=trip, vehicle=vehicle or f'{trip}-car',
                        direction='forward', route=route, start=t(start), end=t(end),
                        groups=groups or GROUPS, key=key)

    def application(self, spec, plan_id, minute=4, code='OK', key=None):
        participants = [{'trip': trip, 'promise': self.fact(trip)['promise'],
                         'windows': [{'start': t(s), 'end': t(e)} for s, e in windows]}
                        for trip, windows in spec]
        return self.cmd('traffic plan', minute, code, key=key, plan=plan_id, participants=participants)

    def fact(self, trip):
        return View(self.store).get('trip', trip)

    def confirm(self, plan_id, minute=4, code='OK', key=None):
        return self.cmd('traffic confirm-plan', minute, code, key=key, plan=plan_id)

    def query(self, minute=5, identifier=None):
        return history.query(View(self.store), 'traffic', identifier, normalize(t(minute)))

    def test_a_main_swap_planned_and_confirmed_in_one_transaction(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        old_jia, old_yi = self.fact(jia)['promise'], self.fact(yi)['promise']
        # 单独改到对方时段都会被旧入口拒绝。
        self.cmd('traffic review', 4, 'WINDOW_CONFLICT', trip=jia, start=t(7), end=t(9))
        self.cmd('traffic review', 4, 'WINDOW_CONFLICT', trip=yi, start=t(5), end=t(7))
        plan = self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'swap-plan')
        self.assertEqual(plan['changed_drivers'], 2)
        self.assertEqual(plan['max_delay_seconds'], 120)
        allocation = {row['trip']: row for row in plan['allocation']}
        self.assertEqual(allocation[jia]['window'], [nt(7), nt(9)])
        self.assertEqual(allocation[yi]['window'], [nt(5), nt(7)])
        # 拟案到确认之间，旧预约继续有效。
        promises = self.query(4)['promises']
        self.assertEqual(promises[jia]['window'], [nt(5), nt(7)])
        self.assertEqual(promises[yi]['window'], [nt(7), nt(9)])
        receipt = self.confirm('swap-plan')
        results = {row['trip']: row for row in receipt['results']}
        self.assertTrue(all(row['reissued'] for row in receipt['results']))
        self.assertNotEqual(results[jia]['promise'], old_jia)
        self.assertNotEqual(results[yi]['promise'], old_yi)
        self.assertEqual(self.fact(jia)['promise'], results[jia]['promise'])
        self.assertEqual([self.fact(jia)['start'], self.fact(jia)['end']], [nt(7), nt(9)])
        self.assertEqual([self.fact(yi)['start'], self.fact(yi)['end']], [nt(5), nt(7)])
        # 查询可追到换发前承诺、拟案及此次换发记录。
        query = self.query(6)
        self.assertEqual(len(query['reschedule_plans']), 1)
        stored_plan = query['reschedule_plans'][-1]
        self.assertEqual(stored_plan['status'], 'confirmed')
        actions = {trip: [row['action'] for row in query['dispositions'] if row['trip'] == trip]
                   for trip in (jia, yi)}
        self.assertEqual(actions[jia], ['granted', 'planned', 'reissued'])
        self.assertEqual(actions[yi], ['granted', 'planned', 'reissued'])
        self.assertEqual({row['previous_promise'] for row in stored_plan['allocation']},
                         {old_jia, old_yi})

    def test_outside_commitment_blocks_whole_group_but_keeps_original_promises(self):
        jia, yi, outsider = 'jia', 'yi', 'outsider'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        # 组外预约走 A-aux，可正常登记；它与甲同车号，按现有规则同车窗口不得交叠。
        # 其窗口 00:08-00:09 占住甲目标窗口 00:07-00:10 的一部分，整组因此无解。
        self.reserve(outsider, 8, 9, ['A-aux'], vehicle=f'{jia}-car')
        result = self.application([(jia, [(7, 10)]), (yi, [(5, 8)])], 'blocked-plan',
                                  code='PLAN_NO_SOLUTION')
        self.assertEqual(result['code'], 'PLAN_NO_SOLUTION')
        self.assertTrue(any(row.get('blocker') == outsider for row in result['evidence']))
        self.assertIsNone(View(self.store).get('reschedule_plan', 'blocked-plan', required=False))
        query = self.query(5)
        self.assertEqual(set(query['promises']), {jia, yi, outsider})
        self.assertEqual(query['promises'][jia]['window'], [nt(5), nt(7)])
        self.assertEqual(query['promises'][yi]['window'], [nt(7), nt(9)])

    def test_fixed_policy_prefers_fewer_drivers_then_lower_max_delay(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        spec = [(jia, [(7, 9), (13, 15)]), (yi, [(7, 9), (11, 13)])]
        # 申请顺序倒置，裁决结果仍须稳定。
        plan = self.application(list(reversed(spec)), 'policy-plan')
        allocation = {row['trip']: row for row in plan['allocation']}
        self.assertEqual(plan['policy'],
                         ['changed_drivers', 'max_delay_seconds', 'trip_window_lexicographic'])
        # 少打扰优先：甲去 00:13、乙留在 00:07，只动一辆，甲晚八分钟（480 秒）。
        self.assertEqual(plan['changed_drivers'], 1)
        self.assertEqual(plan['max_delay_seconds'], 480)
        self.assertTrue(allocation[jia]['changed'])
        self.assertEqual(allocation[jia]['window'], [nt(13), nt(15)])
        self.assertFalse(allocation[yi]['changed'])
        self.assertEqual(allocation[yi]['window'], [nt(7), nt(9)])
        self.assertGreaterEqual(plan['feasible_alternatives'], 2)
        receipt = self.confirm('policy-plan')
        reissued = {row['trip'] for row in receipt['results'] if row['reissued']}
        self.assertEqual(reissued, {jia})
        # 回归核对：最终只换发甲一份承诺，乙仅复核。
        self.assertEqual([row['action'] for row in self.query(6)['dispositions']
                          if row['trip'] == yi], ['granted', 'planned', 'rechecked'])
        jia_actions = [row['action'] for row in self.query(6)['dispositions']
                       if row['trip'] == jia]
        self.assertEqual(jia_actions, ['granted', 'planned', 'reissued'])

    def test_max_delay_tie_breaks_by_trip_and_window_order(self):
        # 两车道互不重叠，两车各有两个可接受窗口，任意可行安排都动两辆车且最大延迟相同（4 分钟），
        # 按车次窗口字典序取稳定结果：两车都取更早的 00:09-00:11。
        a, b = 'alpha', 'beta'
        self.reserve(a, 5, 7, ['A-main'])
        self.reserve(b, 5, 7, ['B-main'])
        plan = self.application([(a, [(9, 11), (11, 13)]), (b, [(9, 11), (11, 13)])], 'tie-plan')
        self.assertEqual(plan['changed_drivers'], 2)
        self.assertEqual(plan['max_delay_seconds'], 240)
        self.assertGreaterEqual(plan['feasible_alternatives'], 2)
        allocation = {row['trip']: row for row in plan['allocation']}
        self.assertEqual(allocation[a]['window'], [nt(9), nt(11)])
        self.assertEqual(allocation[b]['window'], [nt(9), nt(11)])

    def test_legacy_review_after_plan_cannot_override_confirmation(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'], key='reserve-jia')
        self.reserve(yi, 7, 9, ['A-main'], key='reserve-yi')
        plan_promise = self.fact(jia)['promise']
        self.assertEqual(plan_promise, 'reserve-jia')
        self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'swap-plan', key='plan-swap')
        self.confirm('swap-plan', key='confirm-swap')
        new_promise = self.fact(jia)['promise']
        self.assertEqual(new_promise, 'confirm-swap')
        self.assertNotEqual(new_promise, plan_promise)
        # 拟案之后用旧入口复核其中一辆，即使起止时间没变，也签发自己的新承诺，
        # 不能被此前那份拟案覆盖；重放确认请求返回原回执，不会再次换发。
        review = self.cmd('traffic review', 5, trip=jia, key='legacy-review')
        self.assertEqual(review['request'], 'legacy-review')
        self.assertEqual(self.fact(jia)['promise'], 'legacy-review')
        replay = self.confirm('swap-plan', 5, code='PLAN_STATE')
        self.assertEqual(replay['status'], 'confirmed')
        stored = View(self.store).get('reschedule_plan', 'swap-plan')
        self.assertEqual(stored['status'], 'confirmed')
        self.assertEqual(stored['receipt'], 'confirm-swap')
        # 拟案记录中的承诺仍是换发时的那一份，没有被旧入口复核覆盖。
        self.assertEqual(next(row['previous_promise'] for row in stored['allocation']
                              if row['trip'] == jia), plan_promise)

    def test_observation_only_recheck_keeps_original_promises_and_allows_confirm(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        old_jia, old_yi = self.fact(jia)['promise'], self.fact(yi)['promise']
        # 拟案选择保留原窗口（仍可接受的旧窗口也可以入选）。
        plan = self.application([(jia, [(5, 7), (7, 9)]), (yi, [(7, 9), (5, 7)])], 'stay-plan')
        self.assertEqual(plan['changed_drivers'], 0)
        self.assertEqual(plan['max_delay_seconds'], 0)
        # 只补入仍支持原安排的观测。
        self.cmd('observe record', 4, span='A', device='A-seat', point='A-m',
                 reading='A-m-renewed', captured=t(4), temperature=15, raw=12,
                 baseline='A-m-base', source='补传见证')
        receipt = self.confirm('stay-plan', 5)
        self.assertTrue(all(not row['reissued'] for row in receipt['results']))
        self.assertEqual(self.fact(jia)['promise'], old_jia)
        self.assertEqual(self.fact(yi)['promise'], old_yi)
        actions = {trip: [row['action'] for row in self.query(6)['dispositions']
                          if row['trip'] == trip] for trip in (jia, yi)}
        # 补传观测时 refresh 对原承诺做了一次复核，确认时再复核一次，但承诺编号从未换发。
        self.assertEqual(actions[jia], ['granted', 'planned', 'rechecked', 'rechecked'])
        self.assertEqual(actions[yi], ['granted', 'planned', 'rechecked', 'rechecked'])

    def test_revoked_reading_rejects_whole_plan_without_partial_reschedule(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        old_jia, old_yi = self.fact(jia)['promise'], self.fact(yi)['promise']
        # 甲还有备用窗口，但撤信打掉的是其拟案所选窗口，整份拟案都须退回。
        self.application([(jia, [(7, 9), (13, 15)]), (yi, [(5, 7)])], 'doomed-plan')
        selected = {row['trip']: row['window']
                    for row in View(self.store).get('reschedule_plan', 'doomed-plan')['allocation']}
        self.assertEqual(selected[jia], [nt(7), nt(9)])
        self.cmd('observe validity', 4, point='A-m', valid=False, reason='测点撤信', witness='observer')
        rejected = self.confirm('doomed-plan', 5, code='LANE_UNKNOWN')
        self.assertIn('A-main', json.dumps(rejected, ensure_ascii=False))
        # 没有任何一辆被部分改约：承诺、窗口与拟案状态全部保持。
        self.assertEqual(self.fact(jia)['promise'], old_jia)
        self.assertEqual(self.fact(yi)['promise'], old_yi)
        self.assertEqual([self.fact(jia)['start'], self.fact(jia)['end']], [nt(5), nt(7)])
        self.assertEqual(View(self.store).get('reschedule_plan', 'doomed-plan')['status'], 'proposed')

    def test_identical_confirm_replay_returns_same_receipt(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main'])
        self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'swap-plan')
        first = self.confirm('swap-plan', 5, key='confirm-once')
        second = self.cmd('traffic confirm-plan', 5, key='confirm-once', plan='swap-plan')
        self.assertEqual(second, first)
        dispositions = self.query(7)['dispositions']
        self.assertEqual(sum(1 for row in dispositions if row['action'] == 'reissued'), 2)

    def test_post_confirm_revocation_withdraws_only_affected_promise(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['A-main', 'B-main'])
        old_jia, old_yi = self.fact(jia)['promise'], self.fact(yi)['promise']
        plan = self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'span-plan')
        self.confirm('span-plan')
        new_jia, new_yi = self.fact(jia)['promise'], self.fact(yi)['promise']
        self.assertNotEqual(new_yi, old_yi)
        # 确认成功后、两车驶入前，撤销 B-m 的可信状态。
        self.cmd('observe validity', 6, point='B-m', valid=False, reason='B 跨撤信', witness='observer')
        query = self.query(7)
        self.assertEqual(self.fact(jia)['status'], 'reserved')
        self.assertEqual(self.fact(yi)['status'], 'needs_reschedule')
        self.assertEqual(query['promises'][jia]['window'], [nt(7), nt(9)])
        self.assertNotIn(yi, query['promises'])
        # 甲仍可凭换发后的时段驶入；乙的新承诺已撤回，无有效驶入承诺。
        entered = self.cmd('traffic enter', 7, receipt='jia-in', operator='dispatcher',
                           witness='observer', trip=jia)
        self.assertEqual(entered['after'], 'in_bridge')
        self.cmd('traffic enter', 7, 'ENTRY_WINDOW', receipt='yi-in', operator='dispatcher',
                 witness='observer', trip=yi)
        # 乙让出的新时段不能使它原来的预约复活。
        self.assertEqual(self.fact(yi)['promise'], new_yi)
        self.assertNotEqual(self.fact(yi)['promise'], old_yi)
        yi_actions = [row['action'] for row in query['dispositions'] if row['trip'] == yi]
        self.assertEqual(yi_actions, ['granted', 'planned', 'reissued', 'withdrawn'])
        # 查询仍能追到两车换发前的承诺及此次换发记录。
        stored = next(row for row in query['reschedule_plans'] if row['id'] == 'span-plan')
        self.assertEqual({item['trip']: item['previous_promise'] for item in stored['allocation']},
                         {jia: old_jia, yi: old_yi})
        self.assertEqual(stored['status'], 'confirmed')

    def test_needs_reschedule_trip_can_join_once_evidence_restored(self):
        jia, yi = 'jia', 'yi'
        self.reserve(jia, 5, 7, ['A-main'])
        self.reserve(yi, 7, 9, ['B-main'])
        # 撤信使甲进入 needs_reschedule，此时拟案整组无解且不动原承诺。
        self.cmd('observe validity', 3, point='A-m', valid=False, reason='撤信', witness='observer')
        self.assertEqual(self.fact(jia)['status'], 'needs_reschedule')
        blocked = self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'revoked-plan',
                                   code='PLAN_NO_SOLUTION')
        self.assertEqual(blocked['code'], 'PLAN_NO_SOLUTION')
        # 补证恢复可信后，同一组申请可以拟成并确认。
        self.cmd('observe validity', 4, point='A-m', valid=True, reading='A-m-initial',
                 reason='补证', witness='observer')
        plan = self.application([(jia, [(7, 9)]), (yi, [(5, 7)])], 'restored-plan', minute=4)
        self.assertEqual(plan['changed_drivers'], 2)
        self.confirm('restored-plan', 5)
        self.assertEqual([self.fact(jia)['start'], self.fact(jia)['end']], [nt(7), nt(9)])
        self.assertEqual(self.fact(jia)['status'], 'reserved')

    def test_same_vehicle_overlapping_windows_rejected_but_adjacent_allowed(self):
        jia, yi = 'jia', 'yi'
        # 同一车辆的两个车次走不同车道，窗口原本邻接。
        self.reserve(jia, 5, 7, ['A-main'], vehicle='same-car')
        self.reserve(yi, 7, 9, ['B-main'], vehicle='same-car')
        # 拟案让两个新窗口交叠：即使不共用车道，同车规则也须淘汰整组。
        self.application([(jia, [(9, 11)]), (yi, [(9, 11)])], 'overlap-plan',
                         code='PLAN_NO_SOLUTION')
        # 邻接窗口（左闭右开）允许。
        plan = self.application([(jia, [(9, 11)]), (yi, [(11, 13)])], 'adjacent-plan')
        self.assertEqual(plan['changed_drivers'], 2)

    def test_cli_exposes_plan_and_confirm_plan(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    status = main(['--db', str(self.path), *args])
                except SystemExit as exit_status:
                    status = exit_status.code
            return SimpleNamespace(returncode=status, stdout=output.getvalue())

        help_result = cli('traffic', '--help')
        self.assertEqual(help_result.returncode, 0)
        self.assertIn('plan', help_result.stdout)
        self.assertIn('confirm-plan', help_result.stdout)


if __name__ == '__main__':
    unittest.main()
