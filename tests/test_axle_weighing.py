import json
import tempfile
import unittest
from pathlib import Path

from bridge_bearing_movement_service import history
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import Store, View, time


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'
TOPOLOGY = json.loads((FIXTURES / 'topology.json').read_text(encoding='utf-8'))
AXLE_TYPES = ['tandem', 'single', 'single']
MANIFESTS_FOUR = [[1, 2, 3], [1, 3, 3], [2, 2, 2], [2, 2, 3]]
MANIFESTS_TRAP = [[1, 2, 3], [2, 2, 2]]


def t(minute, second=0):
    return f'2030-01-01T00:{minute:02d}:{second:02d}Z'


class AxleWeighingTest(unittest.TestCase):
    def new_ledger(self, with_reading=True):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'weighing.sqlite'
        store = Store(path, lambda: t(40))
        self.addCleanup(store.db.close)
        store.migrate()
        self.assertEqual(mutate(store, 'topology', 'configure', TOPOLOGY)['code'], 'OK')
        self.assertEqual(mutate(store, 'baseline-a', 'observe baseline', {
            'at': t(0), 'point': 'A-m', 'version': 'A-m-base',
            'start': '2020-01-01T00:00:00Z', 'end': '2040-01-01T00:00:00Z',
            'low': 10, 'high': 30, 'offset': 10})['code'], 'OK')
        if with_reading:
            self.record_reading(store, 1, 'A-m-initial', raw=12)
        return store

    def record_reading(self, store, minute, reading, raw=14, temperature=15):
        return mutate(store, f'reading-{reading}', 'observe record', {
            'at': t(minute), 'span': 'A', 'device': 'A-seat', 'point': 'A-m',
            'reading': reading, 'captured': t(minute), 'temperature': temperature,
            'raw': raw, 'baseline': 'A-m-base', 'source': '现场采集见证'})

    def hold(self, store, request, trip, manifests, minute=3, start=4, end=10, code='OK', budget=None,
             vehicle=None):
        payload = {'at': t(minute), 'trip': trip, 'vehicle': vehicle or f'{trip}-vehicle',
                   'direction': 'forward', 'route': ['A-main'], 'start': t(start), 'end': t(end),
                   'groups': [{'type': name} for name in AXLE_TYPES], 'manifests': manifests}
        if budget is not None:
            payload['weigh_budget'] = budget
        result = mutate(store, request, 'traffic hold', payload)
        self.assertEqual(result['code'], code, result)
        return result

    def weigh(self, store, request, trip, weighing, position, value, minute, code='OK'):
        result = mutate(store, request, 'traffic weigh', {
            'at': t(minute), 'trip': trip, 'weighing': weighing, 'position': position,
            'value': value, 'receipt': f'{request}-receipt', 'operator': 'crew1',
            'witness': 'observer'})
        self.assertEqual(result['code'], code, result)
        return result

    def commit(self, store, request, trip, minute, code='OK'):
        result = mutate(store, request, 'traffic commit', {'at': t(minute), 'trip': trip})
        self.assertEqual(result['code'], code, result)
        return result

    def action(self, store, request, command, minute, code='OK', **payload):
        result = mutate(store, request, command, {'at': t(minute), **payload})
        self.assertEqual(result['code'], code, result)
        return result

    def query(self, store, trip, minute):
        return history.query(View(store), 'traffic', trip, time(t(minute)))

    # --- 场景一：四份候选清单，逐组自适应复称 -----------------------------

    def replay_four_manifests(self, observed):
        """公开入口重放：按真实读数序列完成一次留窗办理。"""
        store = self.new_ledger()
        held = self.hold(store, f'hold-{observed}', 'heavy', MANIFESTS_FOUR)
        self.assertEqual(held['after'], 'held')
        # 总需求 7 的两份 (1,3,3)、(2,2,3) 独立核验即超限；留窗只要求至少一份完整清单通过。
        self.assertEqual(held['possible'], MANIFESTS_FOUR)
        self.assertEqual(held['passing'], [[1, 2, 3], [2, 2, 2]])
        self.assertEqual(held['next_position'], 0)
        self.assertTrue(held['another_reading_may_change_decision'])
        first = held['open_weighing']
        self.assertEqual((first['position'], first['axle_type'], first['status']), (0, 'tandem', 'open'))
        # 留窗期间不能凭留窗驶入，复核也不能把留窗转成承诺。
        self.action(store, f'enter-blocked-{observed}', 'traffic enter', 4, 'ENTRY_WINDOW',
                    trip='heavy', receipt='r1', operator='crew1', witness='observer')
        self.action(store, f'review-blocked-{observed}', 'traffic review', 4, 'TRIP_STATE', trip='heavy')
        # 冲突预约被留窗挡住。
        self.action(store, f'conflict-blocked-{observed}', 'traffic reserve', 4, 'WINDOW_CONFLICT',
                    trip='rival', vehicle='rival-vehicle', direction='forward', route=['A-main'],
                    start=t(5), end=t(9),
                    groups=[{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}])
        first_result = self.weigh(store, f'weigh-1-{observed}', 'heavy', first['id'], 0, observed[0], 4)
        # 同一请求重放不重复耗用称量次数，也不重复开称量要求。
        replay = self.weigh(store, f'weigh-1-{observed}', 'heavy', first['id'], 0, observed[0], 4)
        self.assertEqual(replay, first_result)
        open_ids = {row['id'] for row in View(store).rows('weighing')}
        self.assertEqual(open_ids, {first['id'], first_result['open_weighing']['id']})
        self.assertEqual(first_result['position'], 0)
        self.assertTrue(first_result['another_reading_may_change_decision'])
        second = first_result['open_weighing']
        self.assertEqual(second['position'], 1)
        self.assertEqual(second['axle_type'], 'single')
        # 未要求的位置不能改变清单。
        self.action(store, f'wrong-position-{observed}', 'traffic weigh', 5, 'WEIGHING_POSITION',
                    trip='heavy', weighing=second['id'], position=2, value=observed[1],
                    receipt='bad', operator='crew1', witness='observer')
        # 已经回报关闭的称量要求不能再次改变清单。
        self.action(store, f'closed-weighing-{observed}', 'traffic weigh', 5, 'WEIGHING_CLOSED',
                    trip='heavy', weighing=first['id'], position=0, value=observed[0],
                    receipt='bad2', operator='crew1', witness='observer')
        second_result = self.weigh(store, f'weigh-2-{observed}', 'heavy', second['id'], 1, observed[1], 5)
        return store, held, first, first_result, second, second_result

    def test_four_real_vehicles_resolve_with_two_adaptive_readings(self):
        # 实车 (1,2,3)：两次读数后唯一清单，可签发承诺并驶入。
        store, _, first, first_result, second, result = self.replay_four_manifests((1, 2))
        self.assertEqual(first_result['possible'], [[1, 2, 3], [1, 3, 3]])
        self.assertEqual(result['possible'], [[1, 2, 3]])
        self.assertEqual(result['outcome'], 'committable')
        self.assertIsNone(result['open_weighing'])
        self.assertFalse(result['another_reading_may_change_decision'])
        committed = self.commit(store, 'commit-123', 'heavy', 5)
        self.assertEqual(committed['committed_manifests'], [[1, 2, 3]])
        self.action(store, 'enter-123', 'traffic enter', 6, trip='heavy',
                    receipt='heavy-in', operator='dispatcher', witness='observer')
        self.assertEqual(View(store).get('trip', 'heavy')['status'], 'in_bridge')
        # 称量要求随流程关闭，查询能看到完整复称链。
        weighing_rows = View(store).all('weighing')
        self.assertEqual(len(weighing_rows), 2)
        self.assertEqual([row['status'] for row in weighing_rows.values()], ['reported', 'reported'])
        report = self.query(store, 'heavy', 7)
        self.assertEqual([row['id'] for row in report['weighings']], [first['id'], second['id']])
        self.assertEqual(report['records']['heavy']['committed_manifests'], [[1, 2, 3]])

        # 实车 (1,3,3)：第二次读数区分出总需求 7 的清单，确认不能放行。
        store = self.new_ledger()
        held = self.hold(store, 'hold-133', 'heavy', MANIFESTS_FOUR)
        first_id = held['open_weighing']['id']
        r1 = self.weigh(store, 'w-133-1', 'heavy', first_id, 0, 1, 4)
        second_id = r1['open_weighing']['id']
        r2 = self.weigh(store, 'w-133-2', 'heavy', second_id, 1, 3, 5)
        self.assertEqual(r2['after'], 'released')
        self.assertEqual(r2['outcome'], 'release_no_qualified_manifest')
        self.assertEqual(r2['possible'], [[1, 3, 3]])
        self.assertEqual(View(store).get('trip', 'heavy')['release_reason'], 'NO_QUALIFIED_MANIFEST')
        # 留窗释放后冲突车辆可以重新申请。
        self.action(store, 'rival-again', 'traffic reserve', 6, trip='rival', vehicle='rival-vehicle',
                    direction='forward', route=['A-main'], start=t(7), end=t(9),
                    groups=[{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}])

        # 实车 (2,2,2)：第一组报 2 后第二位取值相同，自适应直接称第三位。
        store = self.new_ledger()
        held = self.hold(store, 'hold-222', 'heavy', MANIFESTS_FOUR)
        r1 = self.weigh(store, 'w-222-1', 'heavy', held['open_weighing']['id'], 0, 2, 4)
        self.assertEqual(r1['possible'], [[2, 2, 2], [2, 2, 3]])
        self.assertEqual(r1['next_position'], 2)
        r2 = self.weigh(store, 'w-222-2', 'heavy', r1['open_weighing']['id'], 2, 2, 5)
        self.assertEqual(r2['possible'], [[2, 2, 2]])
        self.assertEqual(r2['outcome'], 'committable')
        self.commit(store, 'commit-222', 'heavy', 5)

        # 实车 (2,2,3)：确认不能放行。
        store = self.new_ledger()
        held = self.hold(store, 'hold-223', 'heavy', MANIFESTS_FOUR)
        r1 = self.weigh(store, 'w-223-1', 'heavy', held['open_weighing']['id'], 0, 2, 4)
        r2 = self.weigh(store, 'w-223-2', 'heavy', r1['open_weighing']['id'], 2, 3, 5)
        self.assertEqual(r2['after'], 'released')
        self.assertEqual(r2['possible'], [[2, 2, 3]])
        self.assertEqual(r2['outcome'], 'release_no_qualified_manifest')

    def test_one_shot_two_groups_still_indecisive_releases_the_window(self):
        # 叙述中的一次报两组场景：报 2、3 后只剩总需求 6 与 7 的两份，预算 1 无法再判，须释放。
        store = self.new_ledger()
        held = self.hold(store, 'hold-budget', 'heavy', MANIFESTS_FOUR, budget=1)
        self.assertEqual(held['open_weighing']['budget'], 1)
        only = self.weigh(store, 'w-budget', 'heavy', held['open_weighing']['id'], 0, 2, 4)
        # 预算只允许一次：剩余 [[2,2,2],[2,2,3]] 仍可区分但已无称量次数。
        self.assertEqual(only['after'], 'released')
        self.assertEqual(only['outcome'], 'release_budget_exhausted')
        self.assertEqual(only['possible'], [[2, 2, 2], [2, 2, 3]])
        self.assertEqual(View(store).get('trip', 'heavy')['release_reason'], 'WEIGH_BUDGET_EXHAUSTED')
        # 释放后不能再回报、再兑现。
        self.action(store, 'weigh-after-release', 'traffic weigh', 5, 'TRIP_STATE',
                    trip='heavy', weighing='heavy:w2', position=1, value=3,
                    receipt='x', operator='crew1', witness='observer')
        self.commit(store, 'commit-after-release', 'heavy', 5, 'TRIP_STATE')

    def test_contradicting_reading_releases_with_reason(self):
        store = self.new_ledger()
        held = self.hold(store, 'hold-contradict', 'heavy', MANIFESTS_FOUR)
        result = self.weigh(store, 'w-contradict', 'heavy', held['open_weighing']['id'], 0, 9, 4)
        self.assertEqual(result['after'], 'released')
        self.assertEqual(result['outcome'], 'release_contradicted')
        self.assertEqual(result['possible'], [])
        trip = View(store).get('trip', 'heavy')
        self.assertEqual(trip['release_reason'], 'WEIGHING_CONTRADICTION')
        self.assertEqual(trip['readings'], {'0': 9})
        report = self.query(store, 'heavy', 5)
        self.assertEqual(report['records']['heavy']['status'], 'released')
        # 没有任何驶入类回执。
        self.assertEqual([row for row in report['movements']], [])
        self.assertEqual([row['action'] for row in report['receipts']], ['weigh'])

    def test_witness_foreign_trip_and_replay_rules(self):
        store = self.new_ledger()
        held_a = self.hold(store, 'hold-a', 'truck-a', MANIFESTS_FOUR)
        held_b = self.hold(store, 'hold-b', 'truck-b', MANIFESTS_FOUR, start=12, end=16)
        # 别的车次的称量要求不能用在本车次上。
        self.action(store, 'foreign-weighing', 'traffic weigh', 4, 'WEIGHING_CLOSED',
                    trip='truck-a', weighing=held_b['open_weighing']['id'], position=0, value=1,
                    receipt='foreign', operator='crew1', witness='observer')
        # 见证人必须独立于操作者。
        self.action(store, 'same-witness', 'traffic weigh', 4, 'WITNESS',
                    trip='truck-a', weighing=held_a['open_weighing']['id'], position=0, value=1,
                    receipt='same', operator='crew1', witness='crew1')
        # 合法读数只影响本车次。
        self.weigh(store, 'a-1', 'truck-a', held_a['open_weighing']['id'], 0, 1, 4)
        b_trip = View(store).get('trip', 'truck-b')
        self.assertEqual(b_trip['readings'], {})
        self.assertEqual(b_trip['possible'], MANIFESTS_FOUR)
        # 未知称量要求直接拒绝。
        self.action(store, 'unknown-weighing', 'traffic weigh', 5, 'NOT_REGISTERED',
                    trip='truck-a', weighing='truck-a:w99', position=1, value=2,
                    receipt='unk', operator='crew1', witness='observer')

    def test_hold_without_any_qualified_manifest_is_rejected_without_trace(self):
        store = self.new_ledger(with_reading=False)
        result = self.hold(store, 'bad-hold', 'heavy', MANIFESTS_FOUR, code='NO_QUALIFIED_MANIFEST')
        # 每份清单都独立给了失败证据，且没有留下任何车次或车辆。
        self.assertEqual(len(result['evidence']), 4)
        self.assertTrue(all(not item['passes'] for item in result['evidence']))
        self.assertEqual(View(store).all('trip'), {})
        self.assertIsNone(View(store).get('vehicle', 'heavy-vehicle', required=False))

    def test_malformed_manifests_are_input_errors(self):
        from bridge_bearing_movement_service.storage import InputError
        store = self.new_ledger()
        base = {'at': t(3), 'trip': 'heavy', 'vehicle': 'heavy-vehicle', 'direction': 'forward',
                'route': ['A-main'], 'start': t(4), 'end': t(10),
                'groups': [{'type': name} for name in AXLE_TYPES]}
        for label, bad in (('short', [[1, 2]]), ('zero', [[1, 2, 0]]), ('text', [[1, 'x', 3]]),
                           ('empty', [])):
            with self.assertRaises(InputError):
                mutate(store, f'bad-{label}', 'traffic hold', {**base, 'manifests': bad})
        self.assertEqual(View(store).all('trip'), {})

    # --- 场景二：两份各自合格、逐组最大值超载 ------------------------------

    def test_commit_without_weighing_then_observation_withdraws_and_blocks_entry(self):
        store = self.new_ledger()
        held = self.hold(store, 'hold-trap', 'heavy', MANIFESTS_TRAP, start=5, end=10)
        # 两份清单各自独立通过；逐组最大值 (2,2,3) 总需求 7 是虚构整车，系统从未核验它。
        self.assertEqual(held['outcome'], 'committable')
        self.assertIsNone(held['open_weighing'])
        for item in held['evidence']:
            self.assertTrue(item['passes'])
            proof = item['proof'][0]['lanes']['A-main']
            self.assertEqual(proof['status'], 'eligible')
        committed = self.commit(store, 'commit-trap', 'heavy', 5)
        self.assertEqual(committed['committed_manifests'], MANIFESTS_TRAP)
        trip = View(store).get('trip', 'heavy')
        self.assertEqual(trip['status'], 'reserved')
        # 承诺 00:05–00:10；00:06 的读数工作值 14-10=4，超出温区 [-3,3]，车道转受限。
        self.record_reading(store, 6, 'A-m-restricted', raw=14)
        trip = View(store).get('trip', 'heavy')
        self.assertEqual(trip['status'], 'needs_reschedule')
        self.action(store, 'enter-blocked', 'traffic enter', 7, 'ENTRY_WINDOW', trip='heavy',
                    receipt='never', operator='dispatcher', witness='observer')
        # 复核同样因仍有可能的清单失去资格而失败，不会转成新承诺。
        self.action(store, 'review-blocked', 'traffic review', 7, 'MANIFEST_LIMIT', trip='heavy')
        report = self.query(store, 'heavy', 8)
        record = report['records']['heavy']
        self.assertEqual(record['committed_manifests'], MANIFESTS_TRAP)
        self.assertEqual(record['status'], 'needs_reschedule')
        self.assertEqual([d['action'] for d in report['dispositions']],
                         ['held', 'granted', 'withdrawn'])
        self.assertEqual(report['movements'], [])
        self.assertEqual([r['action'] for r in report['receipts']], [])
        # 承诺时刻的证据按完整清单给出，找不到逐组最大值那辆虚构车。
        granted = next(d for d in report['dispositions'] if d['action'] == 'granted')
        checked = sorted(tuple(item['manifest']) for item in granted['evidence'])
        self.assertEqual(checked, [(1, 2, 3), (2, 2, 2)])

    def test_in_bridge_vehicle_keeps_physical_occupancy_when_observation_changes(self):
        store = self.new_ledger()
        self.hold(store, 'hold-keep', 'heavy', [[1, 2, 3]])
        self.commit(store, 'commit-keep', 'heavy', 3)
        self.action(store, 'enter-keep', 'traffic enter', 4, trip='heavy',
                    receipt='keep-in', operator='dispatcher', witness='observer')
        # 驶入后观测转为受限：实体占用保留，只登记协调事项。
        self.record_reading(store, 6, 'A-m-late', raw=14)
        trip = View(store).get('trip', 'heavy')
        self.assertEqual(trip['status'], 'in_bridge')
        report = self.query(store, 'heavy', 7)
        self.assertEqual(report['occupancy'], {'heavy': ['A-main']})
        self.assertEqual([d['action'] for d in report['dispositions']][-1], 'coordination')
        # 仍可按既有规则清空并离桥。
        self.action(store, 'clear-keep', 'traffic clear-segment', 8, trip='heavy', lane='A-main',
                    receipt='keep-clear', operator='dispatcher', witness='observer')
        self.action(store, 'exit-keep', 'traffic exit', 9, trip='heavy',
                    receipt='keep-out', operator='dispatcher', witness='observer')
        self.assertEqual(View(store).get('trip', 'heavy')['status'], 'exited')

    def test_manual_cancel_closes_open_weighing(self):
        store = self.new_ledger()
        held = self.hold(store, 'hold-cancel', 'heavy', MANIFESTS_FOUR)
        self.action(store, 'cancel-held', 'traffic cancel', 4, trip='heavy')
        self.assertEqual(View(store).get('trip', 'heavy')['status'], 'cancelled')
        self.assertEqual(View(store).get('weighing', held['open_weighing']['id'])['status'], 'closed')
        self.action(store, 'weigh-cancelled', 'traffic weigh', 5, 'TRIP_STATE',
                    trip='heavy', weighing=held['open_weighing']['id'], position=0, value=1,
                    receipt='x', operator='crew1', witness='observer')

    def test_fixed_and_candidate_vehicle_registrations_are_mutually_exclusive(self):
        store = self.new_ledger()
        fixed_groups = [{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}]
        # 先做固定轴组登记的车辆，不能再按候选清单留窗。
        self.action(store, 'fixed-reserve', 'traffic reserve', 3, trip='plain', vehicle='shared',
                    direction='forward', route=['A-main'], start=t(4), end=t(8), groups=fixed_groups)
        self.hold(store, 'candidate-after-fixed', 'shared-trip', MANIFESTS_TRAP, start=12, end=16,
                  code='VEHICLE_GROUPS', vehicle='shared')
        # 另一辆车先留窗，之后不能用固定轴组预约。
        self.hold(store, 'hold-first', 'candidate-trip', MANIFESTS_TRAP, start=12, end=16,
                  vehicle='candidate-car')
        self.action(store, 'fixed-after-candidate', 'traffic reserve', 4, 'VEHICLE_GROUPS',
                    trip='plain-2', vehicle='candidate-car', direction='forward',
                    route=['A-main'], start=t(13), end=t(15), groups=fixed_groups)


if __name__ == '__main__':
    unittest.main()
