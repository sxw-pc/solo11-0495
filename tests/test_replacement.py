"""正式换版（configure replace）回归：实际支承、在桥车辆、预约承诺与双时间认知切点。"""
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bridge_bearing_movement_service import history, observe
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import MIGRATIONS, Store, View, time


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'


def t(minute, second=0):
    return f'2030-01-01T00:{minute:02d}:{second:02d}Z'


FUTURE = time('2040-01-01T00:00:00Z')


# 各设备测点（拓扑共五个测点，跨 A/B/C 主车道依赖 A/B/C-seat）。
POINTS = {'A': ('A-m', 'A-seat'), 'B': ('B-m', 'B-seat'), 'C': ('C-m', 'C-seat'),
          'AB': ('ab-m', 'AB-joint'), 'CJ': ('c-j', 'C-joint')}


class ReplacementTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'ledger.sqlite'
        self.known = t(50)
        self.store = Store(self.path, lambda: self.known)
        self.addCleanup(lambda: self.store.db.close())
        self.store.migrate()
        self.topology = json.loads((FIXTURES / 'topology.json').read_text())
        self.assertEqual(mutate(self.store, 'topology', 'configure', self.topology)['code'], 'OK')
        self.index = 0
        self.groups = [{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}]

    def cmd(self, command, minute, code='OK', key=None, **payload):
        self.index += 1
        result = mutate(self.store, key or f'r-{self.index}', command, {'at': t(minute), **payload})
        self.assertEqual(result['code'], code, result)
        return result

    def witness(self, command, minute, code='OK', operator='crew1', **payload):
        return self.cmd(command, minute, code, receipt=f'w-{self.index+1}', operator=operator,
                        witness='observer', **payload)

    def fact(self, kind, key):
        return View(self.store).get(kind, key)

    def seed_observation(self, span, minute=1, raw=12, temp=15):
        point, device = POINTS[span]
        base = f'{point}-base'
        self.assertEqual(mutate(self.store, f'base-{point}', 'observe baseline', {
            'at': t(0), 'point': point, 'version': base, 'start': '2020-01-01T00:00:00Z',
            'end': '2040-01-01T00:00:00Z', 'low': 10, 'high': 30, 'offset': 10})['code'], 'OK')
        record_span = {'AB': 'A', 'CJ': 'C'}.get(span, span)
        return self.cmd('observe record', minute, span=record_span, device=device, point=point,
                        reading=f'{point}-{minute}', captured=t(minute), temperature=temp,
                        raw=raw, baseline=base, source='换版测试采集')

    def seed_lanes(self, lanes=('A-main', 'B-main', 'C-main'), minute=1):
        spans = {self.topology['lanes'][lane]['span'] for lane in lanes}
        for span in sorted(spans):
            self.seed_observation(span, minute)

    def successor(self, version='synthetic-v2', at=10, end='2040-01-01T00:00:00Z'):
        package = copy.deepcopy(self.topology)
        package.update(version=version, start=t(at), end=end)
        return package

    def replace(self, minute, successor, current='synthetic-v1', code='OK',
                window_start=0, window_end=30, key=None, keep_start=False, **extra):
        if not keep_start:
            successor = {**successor, 'start': t(minute)}
        return self.cmd('configure replace', minute, code, key, current_version=current,
                        successor=successor, window_start=t(window_start),
                        window_end=t(window_end), **extra)

    def reserve(self, trip, minute, start, end, route=('A-main',), code='OK', groups=None, key=None):
        return self.cmd('traffic reserve', minute, code, key, trip=trip, vehicle=f'veh-{trip}',
                        groups=groups or self.groups, direction='forward', route=list(route),
                        start=t(start), end=t(end))

    def open_lift(self, span='A', amount=20, minute=2):
        self.cmd('repair open', minute, order='lift-order', device=f'{span}-seat', crew='crew1')
        self.witness('repair step', minute + 1, order='lift-order', action='lift',
                     **{'from': 'P', 'to': 'J', 'amount': amount})

    def test_support_capacity_and_temporary_occupancy_gate_the_replacement(self):
        self.seed_observation('A')
        self.open_lift('A', 20)
        self.assertEqual(self.fact('support', 'A')['shares']['J'], 20)
        # 继任规则把 J 容量降到 10：即使无车且维修隔离仍在，换版也必须退回。
        tight = self.successor()
        tight['spans']['A']['supports']['J']['capacity'] = 10
        denied = self.replace(5, tight, code='SUPPORT_VERSION')
        self.assertEqual(self.fact('rules', 'synthetic-v1')['end'], FUTURE)
        self.assertIsNone(View(self.store).get('rules', 'synthetic-v2', required=False))
        self.assertEqual(observe.evaluate(View(self.store), time(t(6)))['rule'], 'synthetic-v1')
        # 维修工班仍能按原台账继续操作（暂停并交班）。
        self.witness('repair step', 6, order='lift-order', action='pause', reason='等候换版')
        report = history.query(View(self.store), 'repair', 'lift-order', time(t(6)))
        snapshot = report['snapshots']['lift-order']
        self.assertEqual(snapshot['support']['A']['shares']['J'], 20)
        self.assertEqual(snapshot['support']['A']['occupied'], {'J': 'lift-order'})
        self.witness('repair handover', 7, order='lift-order', operator='crew2', snapshot=snapshot)
        # 新容量改为 20，其余条件允许时换版成功；J 仍是 20 份并由原工单占用。
        ok = self.replace(8, self.successor(at=8))
        self.assertEqual(ok['after'], 'effective')
        self.assertEqual(ok['previous_rule'], 'synthetic-v1')
        state = self.fact('support', 'A')
        self.assertEqual(state['shares']['J'], 20)
        self.assertEqual(state['occupied'], {'J': 'lift-order'})
        report = history.query(View(self.store), 'repair', 'lift-order', time(t(8)))
        after = report['snapshots']['lift-order']['support']['A']
        self.assertEqual(after['shares']['J'], 20)
        self.assertEqual(after['occupied'], {'J': 'lift-order'})
        self.assertEqual(observe.evaluate(View(self.store), time(t(8)))['rule'], 'synthetic-v2')

    def test_in_bridge_vehicle_over_axle_limit_blocks_until_actual_clearing(self):
        self.seed_lanes(['A-main'])
        new = self.successor()
        new['lanes']['A-main']['groups']['tandem'] = 2
        self.reserve('crossing', 3, 4, 9, ['A-main'])
        self.witness('traffic enter', 4, trip='crossing')
        blocked = self.replace(5, new, code='REPLACE_OCCUPANCY')
        self.assertEqual(blocked['blocked'][0]['trip'], 'crossing')
        self.assertEqual(blocked['blocked'][0]['reason']['code'], 'AXLE_LIMIT')
        self.assertEqual(self.fact('trip', 'crossing')['status'], 'in_bridge')
        self.assertEqual(observe.evaluate(View(self.store), time(t(5)))['rule'], 'synthetic-v1')
        # 原占用持续到实际清段并离桥。
        self.witness('traffic clear-segment', 6, trip='crossing', lane='A-main')
        self.witness('traffic exit', 7, trip='crossing')
        # 同一请求重放仍是原拒绝。
        replay_payload = {'at': t(5), 'current_version': 'synthetic-v1',
                          'successor': {**new, 'start': t(5)},
                          'window_start': t(0), 'window_end': t(30)}
        self.assertEqual(mutate(self.store, blocked['id'], 'configure replace',
                                replay_payload)['code'], 'REPLACE_OCCUPANCY')
        # 以新请求再次办理即可切换。
        self.replace(8, self.successor(at=8), key='replace-after-exit')
        self.assertEqual(observe.evaluate(View(self.store), time(t(8)))['rule'], 'synthetic-v2')

    def test_spanning_reservation_withdrawn_while_qualified_one_keeps_promise(self):
        self.seed_lanes(['A-main'])
        self.seed_observation('AB')
        new = self.successor()
        new['lanes']['A-main']['groups']['tandem'] = 2
        # 横跨生效点：旧版半段合格、新版半段超限。
        self.reserve('spanning', 4, 6, 12, ['A-main'], key='promise-spanning')
        # 全程合格的预约（tandem 需求 2，两版都放行），走独立的 A-aux 车道避免窗口冲突。
        light_groups = [{'type': 'tandem', 'demand': 2}]
        self.reserve('steady', 4, 6, 12, ['A-aux'], groups=light_groups, key='promise-steady')
        result = self.replace(5, new, window_end=8)
        self.assertEqual([p['trip'] for p in result['affected_promises']], ['spanning'])
        self.assertEqual(self.fact('trip', 'spanning')['status'], 'needs_reschedule')
        self.assertEqual(self.fact('trip', 'steady')['status'], 'reserved')
        self.assertEqual(self.fact('trip', 'steady')['promise'], 'promise-steady')
        dispositions = history.query(View(self.store), 'traffic', None, time(t(6)))['dispositions']
        self.assertEqual([d['action'] for d in dispositions if d['trip'] == 'spanning'],
                         ['granted', 'withdrawn'])
        self.assertEqual([d['action'] for d in dispositions if d['trip'] == 'steady'], ['granted'])
        # 承诺未被改写：车辆随后仍能凭原时段驶入。
        self.witness('traffic enter', 7, trip='steady')
        self.assertEqual(self.fact('trip', 'steady')['status'], 'in_bridge')

    def test_fixed_policy_defers_when_window_allows_waiting_and_rechecks_on_replay(self):
        self.seed_lanes(['A-main'])
        new = self.successor()
        new['lanes']['A-main']['groups']['tandem'] = 2
        # 题设场景：00:06-00:10 的 tandem 需求 3，旧限额 3、新限额 2。
        self.reserve('issued', 3, 6, 10, ['A-main'])
        new5 = {**new, 'start': t(5)}
        payload = {'at': t(5), 'current_version': 'synthetic-v1', 'successor': new5,
                   'window_start': t(0), 'window_end': t(15)}
        deferred = mutate(self.store, 'defer-request', 'configure replace', payload)
        self.assertEqual(deferred['code'], 'REPLACE_DEFERRED')
        self.assertEqual(deferred['rule'], 'synthetic-v1')
        self.assertEqual(deferred['suggested_at'], time(t(10)))
        self.assertEqual([p['trip'] for p in deferred['affected_promises']], ['issued'])
        # 延期期间旧规则和原承诺都不变。
        self.assertEqual(observe.evaluate(View(self.store), time(t(7)))['rule'], 'synthetic-v1')
        self.assertEqual(self.fact('trip', 'issued')['status'], 'reserved')
        self.assertEqual(mutate(self.store, 'defer-request', 'configure replace', payload), deferred)
        # 授权等不到预约走完（授权最迟 00:08）：固定取舍转为立即切换并撤回。
        immediate = self.replace(5, new, window_end=8, key='immediate-request')
        self.assertEqual(immediate['code'], 'OK')
        self.assertEqual([p['trip'] for p in immediate['affected_promises']], ['issued'])
        self.assertEqual(self.fact('trip', 'issued')['status'], 'needs_reschedule')
        self.assertEqual(observe.evaluate(View(self.store), time(t(5)))['rule'], 'synthetic-v2')

    def test_deferred_reapply_uses_live_occupancy_not_cached_suggestion(self):
        self.seed_lanes(['A-main'])
        new = self.successor()
        new['lanes']['A-main']['groups']['tandem'] = 2
        self.reserve('issued', 3, 6, 10, ['A-main'])
        payload = {'at': t(5), 'current_version': 'synthetic-v1',
                   'successor': {**new, 'start': t(5)},
                   'window_start': t(0), 'window_end': t(15)}
        deferred = mutate(self.store, 'defer-request', 'configure replace', payload)
        self.assertEqual(deferred['code'], 'REPLACE_DEFERRED')
        # 司机过了预约末点仍在桥上：先前算出的 00:10 不是许可。
        self.witness('traffic enter', 7, trip='issued')
        self.witness('traffic clear-segment', 10, trip='issued', lane='A-main')
        # 清段但未离桥，00:11 重新办理仍被实际占用挡住（exit 要求 cleared==len(route) 才可离桥）。
        reapplied = mutate(self.store, 'reapply-1', 'configure replace',
                           {**payload, 'at': t(11), 'successor': {**new, 'start': t(11)}})
        self.assertEqual(reapplied['code'], 'REPLACE_OCCUPANCY')
        self.assertEqual(reapplied['blocked'][0]['trip'], 'issued')
        self.witness('traffic exit', 12, trip='issued')
        ok = mutate(self.store, 'reapply-2', 'configure replace',
                    {**payload, 'at': t(13), 'successor': {**new, 'start': t(13)}})
        self.assertEqual(ok['code'], 'OK')
        self.assertEqual(observe.evaluate(View(self.store), time(t(13)))['rule'], 'synthetic-v2')

    def test_effective_boundary_explain_cut_points_and_published_history(self):
        self.seed_lanes(['A-main'])
        self.cmd('observe assess', 2)
        before = history.explain(View(self.store), time(t(10)))
        self.assertEqual(before['recomputed']['rule'], 'synthetic-v1')
        self.replace(10, self.successor(at=10))
        # 前一刻用旧版，生效时起用新版（左闭右开，精确到生效时刻）。
        self.assertEqual(observe.evaluate(View(self.store),
                         time('2030-01-01T00:09:59.999999Z'))['rule'], 'synthetic-v1')
        self.assertEqual(observe.evaluate(View(self.store), time(t(10)))['rule'], 'synthetic-v2')
        old_cut = history.explain(View(self.store), time(t(10)), seq=before['published'][-1]['seq'])
        self.assertEqual(old_cut['recomputed']['rule'], 'synthetic-v1')
        new_cut = history.explain(View(self.store), time(t(10)))
        self.assertEqual(new_cut['recomputed']['rule'], 'synthetic-v2')
        # 原发布记录仍可查。
        self.assertTrue(any(p['at'] == time(t(2)) for p in new_cut['published']))
        self.assertEqual(new_cut['original']['at'], time(t(2)))
        # 业务时间在生效点之前的历史查询仍由旧版给出条件。
        historical = history.explain(View(self.store), time(t(8)))
        self.assertEqual(historical['recomputed']['rule'], 'synthetic-v1')
        self.assertEqual(historical['recomputed']['interval'],
                         ['2020-01-01T00:00:00.000000+00:00', time(t(10))])
        # 规则修订链保留接替关系，原发布记录可按认知切点重算。
        self.assertEqual(self.fact('rules', 'synthetic-v1')['replaced_by'], 'synthetic-v2')
        self.assertEqual(self.fact('rules', 'synthetic-v2')['replaces'], 'synthetic-v1')

    def test_commit_failure_rolls_back_and_successful_request_replays_receipt(self):
        self.seed_lanes(['A-main'])
        successor = self.successor(at=6)
        payload = {'at': t(6), 'current_version': 'synthetic-v1', 'successor': successor,
                   'window_start': t(0), 'window_end': t(30)}

        def fail():
            raise sqlite3.OperationalError('simulated commit I/O failure')

        with Store(self.path, lambda: self.known, before_commit=fail) as faulty:
            with self.assertRaises(sqlite3.OperationalError):
                mutate(faulty, 'atomic-replace', 'configure replace', payload)
        with Store(self.path, lambda: self.known) as reopened:
            reopened.migrate()
            view = View(reopened)
            self.assertEqual(reopened.db.execute('PRAGMA user_version').fetchone()[0], len(MIGRATIONS))
            self.assertIsNone(reopened.db.execute(
                "SELECT id FROM requests WHERE id='atomic-replace'").fetchone())
            self.assertEqual(view.get('rules', 'synthetic-v1')['end'], FUTURE)
            self.assertIsNone(view.get('rules', 'synthetic-v2', required=False))
            ok = mutate(reopened, 'atomic-replace', 'configure replace', payload)
            self.assertEqual(ok['code'], 'OK')
            replay = mutate(reopened, 'atomic-replace', 'configure replace', payload)
            self.assertEqual(replay, ok)
        self.assertEqual(observe.evaluate(View(self.store), time(t(6)))['rule'], 'synthetic-v2')

    def test_structure_identity_and_authorization_guards(self):
        self.seed_lanes(['A-main'])
        # 授权窗口外办理。
        self.replace(5, self.successor(at=5), code='AUTH_WINDOW', window_start=6, window_end=8)
        # 申请接替的当前版本与实际有效版本不符。
        self.replace(5, self.successor(at=5), code='RULE_CURRENT', current='synthetic-v9')
        # 继任起点不等于业务时刻。
        self.replace(5, self.successor(at=6), code='REPLACE_EFFECTIVE_AT', keep_start=True)
        # 改动被禁止的身份/拓扑/测量字段（构造均保持可通过 validate，仅违反换版结构约束）。
        changed_device = self.successor(at=5)
        changed_device['devices']['A-seat']['generation'] = 'G2'
        self.replace(5, changed_device, code='RULE_STRUCTURE')
        changed_topo = self.successor(at=5)
        changed_topo['lanes']['A-main']['supports'] = ['P']
        self.replace(5, changed_topo, code='RULE_STRUCTURE')
        changed_measure = self.successor(at=5)
        changed_measure['max_age'] = 900
        self.replace(5, changed_measure, code='RULE_STRUCTURE')
        changed_identity = self.successor(at=5)
        changed_identity['span_order'] = ['B', 'A', 'C']
        self.replace(5, changed_identity, code='RULE_STRUCTURE')
        # 成功换版后，不能对同一时刻倒签再来一次。
        self.replace(5, self.successor(at=5))
        self.replace(7, self.successor(at=7, version='synthetic-v3'), code='RULE_CURRENT',
                     current='synthetic-v1')
        # 独立登记其他不重叠区间的原有用法继续可用。
        far = {**self.topology, 'version': 'far-rule',
               'start': '2040-01-01T00:00:00Z', 'end': '2041-01-01T00:00:00Z'}
        self.assertEqual(mutate(self.store, 'independent-config', 'configure', far)['code'], 'OK')
        self.assertEqual(observe.evaluate(View(self.store), time(t(5)))['rule'], 'synthetic-v2')


if __name__ == '__main__':
    unittest.main()
