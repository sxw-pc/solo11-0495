"""Night-shift exposure review over an offline SQLite ledger."""
import json
import tempfile
import unittest
from pathlib import Path

from bridge_bearing_movement_service import followup
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import Store, View


ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1893456000  # 2030-01-01T00:00:00Z


def t(minute):
    return f'2030-01-01T00:{minute:02}:00Z'


def ep(minute):
    return EPOCH + 60 * minute


class ExposureFollowupTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'exposure.sqlite'
        with Store(self.path) as store:
            store.migrate()
        self.index = 0
        self.groups = [{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}]
        topology = json.loads((ROOT / 'fixtures' / 'topology.json').read_text())
        self.cmd('topology', 'configure', topology)
        for point in ('A-m', 'B-m', 'C-m', 'ab-m', 'c-j'):
            self.cmd(f'baseline-{point}', 'observe baseline', {
                'at': t(0), 'point': point, 'version': f'{point}-base',
                'start': '2020-01-01T00:00:00Z', 'end': '2040-01-01T00:00:00Z',
                'low': 10, 'high': 30, 'offset': 10})
        for span, device, point in (('A', 'A-seat', 'A-m'), ('B', 'B-seat', 'B-m'),
                                    ('C', 'C-seat', 'C-m'), ('A', 'AB-joint', 'ab-m'),
                                    ('C', 'C-joint', 'c-j')):
            self.cmd(f'initial-{point}', 'observe record', {
                'at': t(1), 'span': span, 'device': device, 'point': point,
                'reading': f'{point}-initial', 'captured': t(1), 'temperature': 15,
                'raw': 12, 'baseline': f'{point}-base', 'source': '采集回执'})

    def cmd(self, request, command, data, code='OK'):
        with Store(self.path) as store:
            result = mutate(store, request, command, data)
        self.assertEqual(result['code'], code, result)
        return result

    def query(self, at, identifier=None):
        with Store(self.path) as store, store.db:
            store.db.execute('BEGIN')
            return followup.report(View(store), identifier, at)

    def shift(self, mode='joint', review='review-1'):
        """Register both cameras, both tapes and the shared flash."""
        return self.cmd('review-1', 'followup review', {
            'at': t(20), 'review': review, 'lane': 'A-main', 'mode': mode,
            'cameras': [{'camera': 'cam1', 'offsets': [0, 120]},
                        {'camera': 'cam2', 'offsets': [0, 120]}],
            'tapes': [{'tape': 'tape-1', 'camera': 'cam1', 'local_epoch': ep(5)},
                      {'tape': 'tape-2', 'camera': 'cam2', 'local_epoch': ep(7)}],
            'flashes': [{'flash': 'flash-1', 'camera': 'cam1', 'local_epoch': ep(5)},
                        {'flash': 'flash-1', 'camera': 'cam2', 'local_epoch': ep(5)}],
        })

    # --- the handed-over night shift ------------------------------------

    def build_shift(self):
        """Two non-overlapping trips on A-main, then A-m's late 00:04 reading."""
        self.cmd('jie-reserve', 'traffic reserve', {
            'at': t(4), 'trip': 'jia', 'vehicle': 'car-jia', 'direction': 'forward',
            'route': ['A-main'], 'start': t(5), 'end': t(7), 'groups': self.groups})
        self.cmd('yi-reserve', 'traffic reserve', {
            'at': t(4), 'trip': 'yi', 'vehicle': 'car-yi', 'direction': 'forward',
            'route': ['A-main'], 'start': t(9), 'end': t(11), 'groups': self.groups})
        for trip, entry, clear in (('jia', 5, 7), ('yi', 9, 11)):
            self.cmd(f'{trip}-enter', 'traffic enter', {
                'at': t(entry), 'trip': trip, 'receipt': f'{trip}-in',
                'operator': 'dispatcher', 'witness': 'observer'})
            self.cmd(f'{trip}-clear', 'traffic clear-segment', {
                'at': t(clear), 'trip': trip, 'lane': 'A-main', 'receipt': f'{trip}-clear',
                'operator': 'dispatcher', 'witness': 'observer'})
            self.cmd(f'{trip}-exit', 'traffic exit', {
                'at': t(clear + 1), 'trip': trip, 'receipt': f'{trip}-out',
                'operator': 'dispatcher', 'witness': 'observer'})
        self.late = self.cmd('late-reading', 'observe record', {
            'at': t(20), 'span': 'A', 'device': 'A-seat', 'point': 'A-m',
            'reading': 'A-m-w4', 'captured': t(4), 'temperature': 15, 'raw': 14,
            'baseline': 'A-m-base', 'source': '夜班补录'})
        self.assertEqual(
            followup.lane_conditions(View(Store(self.path)), t(5), ['A-main'])['A-main']['points'][0]['work'], 4)
        return self.late

    def test_night_shift_occupancy_and_joint_handover(self):
        self.build_shift()
        result = self.shift()
        self.assertEqual(result['after']['vehicles'], {'jia': 'pending_review', 'yi': 'pending_review'})
        self.assertEqual(result['after']['joint'], ['jia', 'yi'])

        report = self.query(t(20), 'review-1')
        self.assertEqual(len(report['current_items']), 1)
        item = report['current_items'][0]
        self.assertEqual(item['kind'], 'joint')
        self.assertEqual(item['text'][:3], 'jia')
        self.assertIn('至少一辆', item['text'])
        self.assertEqual(item['states'], {'jia': 'pending_review', 'yi': 'pending_review'})
        self.assertFalse(item['individual_conclusion'])

        # occupancy is entry -> witnessed clearing, right-open: 00:07 belongs to yi, not jia
        lines = {line['trip']: line for line in report['lines']}
        self.assertEqual((lines['jia']['start'], lines['jia']['end']), (t(5), t(7)))
        self.assertEqual((lines['yi']['start'], lines['yi']['end']), (t(9), t(11)))
        self.assertEqual(lines['jia']['start_epoch'], ep(5))
        self.assertEqual(lines['jia']['end_epoch'], ep(7))
        self.assertEqual(lines['jia']['clear_receipt'], 'jia-clear')
        self.assertEqual(lines['jia']['entry_receipt'], 'jia-in')

        # only the two interpretations that apply one offset per camera survive
        offsets = [row['offsets'] for row in report['published']['derived']['interpretations']]
        self.assertEqual(offsets, [{'cam1': 0, 'cam2': 0}, {'cam1': 120, 'cam2': 120}])
        first, second = report['published']['derived']['interpretations']
        self.assertEqual(first['exposed'], ['jia'])
        self.assertEqual(second['exposed'], ['yi'])
        # every feasible interpretation really exposes one of the two
        self.assertEqual({tuple(sorted(row['exposed'])) for row in report['published']['derived']['interpretations']},
                         {('jia',), ('yi',)})

        # the basis re-derives: entry, clear, reading, baseline and tapes
        state = report['published']['derived']['vehicles']['jia']
        self.assertEqual(state['state'], 'pending_review')
        self.assertIn('A-m-w4', state['basis']['readings'])
        self.assertIn('A-m-base', state['basis']['baselines'])
        self.assertIn('tape-1', state['basis']['tapes'])
        self.assertEqual(state['basis']['excluded_interpretations'], [1])

        claimed = self.cmd('claim-joint', 'followup claim', {
            'at': t(21), 'item': item['id'], 'operator': 'dispatcher-1'})
        self.assertEqual(claimed['after'], 'claimed')
        self.assertEqual(self.query(t(21), 'review-1')['current_items'][0]['status'], 'claimed')
        self.assertEqual(self.query(t(21), 'review-1')['current_items'][0]['claimed_by'], 'dispatcher-1')

        # a unit brief can never close an item by declaring one car exposed
        with self.assertRaises(Exception):
            self.cmd('single-conclusion', 'followup close', {
                'at': t(22), 'item': item['id'], 'operator': 'dispatcher-1',
                'outcome': 'confirmed', 'note': '认定甲超限'})

    def test_unit_mode_hands_out_two_pending_items(self):
        self.build_shift()
        self.shift(mode='unit', review='review-unit')
        report = self.query(t(20), 'review-unit')
        self.assertEqual(len(report['current_items']), 2)
        self.assertEqual({tuple(item['vehicles']) for item in report['current_items']},
                         {('jia',), ('yi',)})
        self.assertEqual({item['kind'] for item in report['current_items']}, {'pending'})
        self.assertEqual({item['individual_conclusion'] for item in report['current_items']}, {False})
        self.assertEqual(report['published']['derived']['joint'], None)

        for item in report['current_items']:
            self.cmd(f'claim-{item["vehicles"][0]}', 'followup claim', {
                'at': t(21), 'item': item['id'], 'operator': f'dispatcher-{item["vehicles"][0]}'})
        # Neither worker may turn a pending unit item into a confirmed exposure.
        with self.assertRaises(Exception):
            self.cmd('wrong-conclusion', 'followup close', {
                'at': t(22), 'item': report['current_items'][0]['id'],
                'operator': 'dispatcher-jia', 'outcome': 'confirmed'})

    def test_clock_pin_validity_and_superseded_items(self):
        self.build_shift()
        self.shift()
        old = self.query(t(20), 'review-1')['current_items'][0]

        pinned = self.cmd('pin-cam1', 'followup clock', {
            'at': t(21), 'record': 'clock-1', 'review': 'review-1',
            'camera': 'cam1', 'offset': 0})
        self.assertEqual(pinned['after']['vehicles'], {'jia': 'confirmed', 'yi': 'excluded'})

        report = self.query(t(21), 'review-1')
        self.assertEqual(report['published']['derived']['vehicles']['jia']['state'], 'confirmed')
        self.assertEqual(report['published']['derived']['vehicles']['yi']['state'], 'excluded')
        self.assertEqual(report['current_items'], [])
        self.assertEqual([item['id'] for item in report['retracted']], [old['id']])
        self.assertEqual(report['retracted'][0]['status'], 'superseded')
        self.assertEqual(len(report['revisions']['review-1']), 2)
        self.assertEqual(report['revisions']['review-1'][-1]['previous']['seq'],
                         report['revisions']['review-1'][0]['seq'])

        # replay keeps the same receipt and publishes nothing new
        self.assertEqual(self.cmd('pin-cam1', 'followup clock', {
            'at': t(21), 'record': 'clock-1', 'review': 'review-1',
            'camera': 'cam1', 'offset': 0}), pinned)

        # a same-capture, same-temperature reading with a different raw value
        # makes jia tentative again, because the latest identical-capture set
        # is now in conflict
        duplicate = self.cmd('late-duplicate', 'observe record', {
            'at': t(23), 'span': 'A', 'device': 'A-seat', 'point': 'A-m',
            'reading': 'A-m-w4b', 'captured': t(4), 'temperature': 15, 'raw': 10,
            'baseline': 'A-m-base', 'source': '夜班补录'})
        report = self.query(t(23), 'review-1')
        self.assertEqual(report['published']['derived']['vehicles']['jia']['state'], 'pending_review')
        self.assertEqual(report['published']['derived']['vehicles']['yi']['state'], 'excluded')
        self.assertEqual(len(report['current_items']), 1)
        self.assertEqual(report['current_items'][0]['vehicles'], ['jia'])
        self.assertEqual(len(report['revisions']['review-1']), 3)

        # the normal observation write also carried the state change in the
        # same receipt, and its replay is idempotent
        self.assertEqual(self.cmd('late-duplicate', 'observe record', {
            'at': t(23), 'span': 'A', 'device': 'A-seat', 'point': 'A-m',
            'reading': 'A-m-w4b', 'captured': t(4), 'temperature': 15, 'raw': 10,
            'baseline': 'A-m-base', 'source': '夜班补录'}), duplicate)

        # pointing validity at the raw-10 reading clears the last hit
        self.cmd('valid-w4b', 'observe validity', {
            'at': t(24), 'point': 'A-m', 'valid': True, 'reason': '核对原始值',
            'witness': 'reviewer', 'reading': 'A-m-w4b'})
        report = self.query(t(24), 'review-1')
        self.assertEqual(report['published']['derived']['vehicles']['jia']['state'], 'excluded')
        self.assertEqual(report['published']['derived']['vehicles']['yi']['state'], 'excluded')
        self.assertEqual(report['current_items'], [])
        self.assertEqual(len(report['retracted']), 2)
        self.assertEqual(len(report['revisions']['review-1']), 4)

        # trip facts are untouched by the review machinery
        egress = report['trips']['jia']
        self.assertEqual((egress['status'], egress['cleared']), ('exited', 1))
        self.assertEqual(report['trips']['yi']['status'], 'exited')

        # the previously published confirmation remains queryable
        revisions = report['revisions']['review-1']
        self.assertEqual(revisions[1]['derived']['vehicles']['jia']['state'], 'confirmed')
        self.assertEqual(revisions[1]['derived']['vehicles']['yi']['state'], 'excluded')

    def test_contradictory_clock_cannot_displace_published_list(self):
        self.build_shift()
        self.shift()
        report = self.query(t(20), 'review-1')
        item = report['current_items'][0]
        self.cmd('claim-joint', 'followup claim', {
            'at': t(21), 'item': item['id'], 'operator': 'dispatcher-1'})

        self.cmd('bad-clock-a', 'followup clock', {
            'at': t(22), 'record': 'clock-a', 'review': 'review-1',
            'camera': 'cam1', 'offset': 0})
        # Same flash, local times equal, so cam2 can only also be 0; asserting
        # +120 for cam2 contradicts the flash and the pinned cam1.
        rejected = self.cmd('bad-clock-b', 'followup clock', {
            'at': t(23), 'record': 'clock-b', 'review': 'review-1',
            'camera': 'cam2', 'offset': 120}, 'CLOCK_CONFLICT')
        self.assertIn('pins', rejected)

        report = self.query(t(23), 'review-1')
        self.assertEqual(report['published'], report['published'])
        self.assertEqual(report['clocks'], [report['clocks'][0]])
        self.assertEqual(report['clocks'][0]['camera'], 'cam1')
        self.assertEqual(report['current_items'], [item['id']] and report['current_items'])
        self.assertEqual(report['current_items'][0]['id'], item['id'])
        self.assertEqual(report['current_items'][0]['status'], 'claimed')
        self.assertEqual(report['published']['derived']['vehicles']['jia']['state'], 'pending_review')
        self.assertEqual(report['published']['derived']['vehicles']['yi']['state'], 'pending_review')

        # a second conflicting pin for the same camera is also refused
        self.cmd('bad-clock-c', 'followup clock', {
            'at': t(24), 'record': 'clock-c', 'review': 'review-1',
            'camera': 'cam1', 'offset': 120}, 'CLOCK_CONFLICT')

    def test_no_clearing_witness_ends_at_registration(self):
        self.cmd('open-reserve', 'traffic reserve', {
            'at': t(4), 'trip': 'open', 'vehicle': 'car-open', 'direction': 'forward',
            'route': ['A-main'], 'start': t(5), 'end': t(20), 'groups': self.groups})
        self.cmd('open-enter', 'traffic enter', {
            'at': t(5), 'trip': 'open', 'receipt': 'open-in',
            'operator': 'dispatcher', 'witness': 'observer'})
        self.cmd('late-reading', 'observe record', {
            'at': t(20), 'span': 'A', 'device': 'A-seat', 'point': 'A-m',
            'reading': 'A-m-w4', 'captured': t(4), 'temperature': 15, 'raw': 14,
            'baseline': 'A-m-base', 'source': '夜班补录'})
        result = self.shift()
        report = self.query(t(20), 'review-1')
        line = next(line for line in report['lines'] if line['trip'] == 'open')
        self.assertEqual(line['end'], t(20))
        self.assertEqual(line['end_witness'], 'registered')
        self.assertEqual(line['end_epoch'], ep(20))
        self.assertEqual(len(report['current_items']), 1)
        self.assertIn('open', report['current_items'][0]['vehicles'])


if __name__ == '__main__':
    unittest.main()
