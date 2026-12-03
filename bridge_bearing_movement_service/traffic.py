"""Window promises, candidate axle manifests and witnessed vehicle movements."""
from datetime import datetime, timedelta

from .config import inside, integer, overlaps, rules, text
from .observe import evaluate
from .storage import InputError, Reject, require, time


def receipt(v, p, action, kind):
    identifier = text(p['receipt'])
    text(p['operator'])
    require(text(p['witness']) != p['operator'], 'WITNESS', '见证人须独立于操作者')
    v.new('receipt', identifier, p['at'], {**p, 'action': action, 'kind': kind})
    return identifier


def route_check(r, route, direction):
    require(isinstance(route, list) and route and len(set(route)) == len(route),
            'ROUTE', '路线须为不重复的有序车道列表')
    indices = []
    for lane in route:
        spec = r['lanes'].get(lane)
        require(spec and direction in spec['directions'], 'ROUTE', f'车道或方向未核准：{lane}', lane=lane)
        indices.append(r['span_order'].index(spec['span']))
    stride = 1 if direction == 'forward' else -1
    require(all(b - a == stride for a, b in zip(indices, indices[1:])),
            'ROUTE', '路线须逐个经过相邻桥跨')


def qualify(v, trip, at, route=None):
    decision = evaluate(v, at)
    selected = trip['route'] if route is None else route
    proof = {'at': at, 'rule': decision['rule'], 'interval': decision.get('interval'), 'lanes': {}}
    for lane in selected:
        info = decision['lanes'].get(lane, {'status': 'unknown', 'reasons': [{'reason': 'RULE_OR_LANE_UNKNOWN'}]})
        proof['lanes'][lane] = info
        require(info['status'] == 'eligible', 'LANE_' + info['status'].upper(), f'车道 {lane} 缺少放行资格',
                lane=lane, evidence=proof)
        require(trip['direction'] in info['directions'], 'ROUTE', f'车道 {lane} 方向未核准', evidence=proof)
        for index, group in enumerate(trip['groups']):
            require(group['demand'] <= info['groups'].get(group['type'], -1), 'AXLE_LIMIT',
                    f'车道 {lane} 的第 {index + 1} 轴组超限或未分类', lane=lane, group=index, evidence=proof)
        require(sum(g['demand'] for g in trip['groups']) <= info['capacity'], 'TOTAL_LIMIT',
                f'车道 {lane} 整车需求超限', lane=lane, evidence=proof)
    return proof


def window_proof(v, trip, at):
    start, end = trip['start'], trip['end']
    require(start < end and at < end, 'WINDOW', '预约窗口为空或已结束')
    begins = max(start, at)
    last = time((datetime.fromisoformat(end) - timedelta(microseconds=1)).isoformat())
    boundaries = {begins, last}
    versions = v.all('rules').values()
    for r in versions:
        boundaries.update(t for t in (r['start'], r['end']) if inside(begins, end, t))
    for kind in ('reading', 'validity', 'repair', 'support'):
        for row in v.rows(kind, at=last):
            if inside(begins, end, row['at']):
                boundaries.add(row['at'])
            if kind == 'reading':
                for r in versions:
                    expiry = time((datetime.fromisoformat(row['at']) + timedelta(seconds=r['max_age'])).isoformat())
                    if inside(begins, end, expiry):
                        boundaries.add(expiry)
    proofs = []
    for t in sorted(boundaries):
        r = rules(v, t)
        route_check(r, trip['route'], trip['direction'])
        proofs.append(qualify(v, trip, t))
    return proofs


def conflicts(v, trip, at, entering=False):
    current = v.all('trip')
    historical = v.all('trip', at) if entering else {}
    for other in [*current.values(), *historical.values()]:
        if other['id'] == trip['id']:
            continue
        same_vehicle = other['vehicle'] == trip['vehicle']
        if other['status'] == 'in_bridge':
            affected = set(other['route'][other['cleared']:]) & set(trip['route'])
            require(not (same_vehicle or affected), 'ACTUAL_OCCUPANCY', '尚有车辆实体占用',
                    blocker=other['id'], lanes=sorted(affected))
        if not entering and other['status'] in ('reserved', 'held'):
            affected = set(other['route']) & set(trip['route'])
            if overlaps(other['start'], other['end'], trip['start'], trip['end']):
                require(not (same_vehicle or affected), 'WINDOW_CONFLICT', '预约窗口已有承诺或留窗',
                        blocker=other['id'], lanes=sorted(affected))


def reserve(v, p):
    trip = text(p['trip'])
    vehicle = text(p['vehicle'])
    require(p['at'] <= p['start'] < p['end'], 'WINDOW', '须预约尚未开始的有效窗口')
    if not isinstance(p['groups'], list) or not p['groups']:
        raise InputError('轴组须为非空列表')
    for group in p['groups']:
        text(group['type'])
        integer(group['demand'], 1)
    text(p['direction'])
    previous = v.get('vehicle', vehicle, required=False)
    require(previous is None or previous.get('groups') == p['groups'], 'VEHICLE_GROUPS', '同一车辆轴组与登记不符')
    candidate = {**p, 'id': trip, 'status': 'reserved', 'cleared': 0, 'promise': v.request}
    proof = window_proof(v, candidate, p['at'])
    conflicts(v, candidate, p['at'])
    if previous is None:
        v.new('vehicle', vehicle, p['at'], {'groups': p['groups']})
    v.new('trip', trip, p['at'], candidate)
    disposition(v, candidate, p['at'], 'granted', proof)
    return {'id': trip, 'after': 'reserved', 'evidence': proof}


def manifest_trip(trip, manifest):
    """A whole-vehicle instance built from one complete candidate manifest."""
    return {**trip, 'groups': [{'type': t, 'demand': d} for t, d in zip(trip['axle_types'], manifest)]}


def normalize_manifests(p, axle_types):
    if not isinstance(p['manifests'], list) or not p['manifests']:
        raise InputError('候选整车清单须为非空列表')
    vectors = []
    for manifest in p['manifests']:
        if (not isinstance(manifest, list) or len(manifest) != len(axle_types)
                or any(type(value) is not int or value < 1 for value in manifest)):
            raise InputError('每份候选清单须按固定轴组顺序给出正整数需求')
        if manifest not in vectors:
            vectors.append(manifest)
    return vectors


def manifest_evidence(v, trip, manifests, at):
    """Check each still-possible complete manifest independently; no per-group maxima."""
    evidence = []
    for manifest in manifests:
        candidate = manifest_trip(trip, manifest)
        try:
            proof = window_proof(v, candidate, at)
        except Reject as error:
            evidence.append({'manifest': manifest, 'passes': False, 'reject': error.result})
        else:
            evidence.append({'manifest': manifest, 'passes': True, 'proof': proof})
    return evidence


def next_position(trip, manifests, readings):
    """Lowest not-yet-confirmed position whose values still differ among manifests."""
    for position in range(len(trip['axle_types'])):
        if str(position) not in readings and len({m[position] for m in manifests}) > 1:
            return position
    return None


def weighing_state(v, trip, at, consumed=None, initial=False):
    """Adaptive weighing plan derived only from confirmed readings."""
    manifests = trip['possible']
    readings = trip['readings']
    evidence = manifest_evidence(v, trip, manifests, at)
    passing = [item['manifest'] for item in evidence if item['passes']]
    position = next_position(trip, manifests, readings)
    used = len(readings) if consumed is None else consumed
    if not passing:
        outcome = 'release_no_qualified_manifest'
    elif initial and len(passing) == len(manifests):
        # 留窗时每份仍可能的完整清单都独立通过整个窗口：无需复称即可兑现。
        outcome = 'committable'
    elif position is None:
        # 读数已把可能清单收敛到无法再区分，且保留者全部通过。
        outcome = 'committable'
    elif used >= trip['weigh_budget']:
        # 复称已耗用全部预算，仍有可区分位置且存在未通过清单：无法证明，须释放。
        outcome = 'release_budget_exhausted'
    else:
        outcome = 'weigh_next'
    return {'outcome': outcome, 'possible': manifests, 'passing': passing, 'evidence': evidence,
            'next_position': position, 'another_reading_may_change_decision': position is not None,
            'consumed': used, 'budget': trip['weigh_budget']}


def hold(v, p):
    trip_id = text(p['trip'])
    vehicle = text(p['vehicle'])
    require(p['at'] <= p['start'] < p['end'], 'WINDOW', '须预约尚未开始的有效窗口')
    if not isinstance(p['groups'], list) or not p['groups']:
        raise InputError('轴组须为非空列表')
    axle_types = []
    for group in p['groups']:
        axle_types.append(text(group['type']))
    manifests = normalize_manifests(p, axle_types)
    text(p['direction'])
    budget_value = p.get('weigh_budget', len(axle_types))
    budget = min(integer(budget_value, 1), len(axle_types))
    previous = v.get('vehicle', vehicle, required=False)
    require(previous is None or previous.get('candidate') is True,
            'VEHICLE_GROUPS', '同一车辆已有固定轴组登记，不能再按候选清单留窗')
    candidate = {**p, 'id': trip_id, 'status': 'held', 'cleared': 0, 'promise': v.request,
                 'axle_types': axle_types, 'manifests': manifests, 'possible': manifests,
                 'readings': {}, 'weigh_budget': budget}
    evidence = manifest_evidence(v, candidate, manifests, p['at'])
    require(any(item['passes'] for item in evidence), 'NO_QUALIFIED_MANIFEST',
            '没有任何一份候选清单能独立通过整个预约窗口', evidence=evidence)
    conflicts(v, candidate, p['at'])
    if previous is None:
        v.new('vehicle', vehicle, p['at'], {'candidate': True, 'axle_types': axle_types,
                                            'manifests': manifests})
    state = weighing_state(v, candidate, p['at'], initial=True)
    candidate['open_weighing'] = None
    v.new('trip', trip_id, p['at'], candidate)
    disposition(v, candidate, p['at'], 'held', evidence)
    weighing = None
    if state['outcome'] == 'weigh_next':
        weighing = open_weighing(v, candidate, p['at'], state)
        v.put('trip', trip_id, p['at'], {**candidate, 'open_weighing': weighing['id']})
    return {'id': trip_id, 'after': 'held', 'possible': state['possible'], 'passing': state['passing'],
            'evidence': evidence, 'open_weighing': weighing,
            'next_position': state['next_position'],
            'another_reading_may_change_decision': state['another_reading_may_change_decision'],
            'outcome': state['outcome']}


def open_weighing(v, trip, at, state):
    if state['next_position'] is None:
        return None
    existing = len({row['id'] for row in v.rows('weighing') if row['trip'] == trip['id']})
    weighing_id = f'{trip["id"]}:w{existing + 1}'
    body = {'trip': trip['id'], 'position': state['next_position'],
            'axle_type': trip['axle_types'][state['next_position']], 'status': 'open',
            'budget': trip['weigh_budget'], 'consumed': state['consumed']}
    v.new('weighing', weighing_id, at, body)
    return {'id': weighing_id, **body}


def release_hold(v, trip, at, reason, state):
    if trip.get('open_weighing'):
        v.put('weighing', trip['open_weighing'], at, {**v.get('weighing', trip['open_weighing']),
              'status': 'closed'})
    released = {**trip, 'status': 'released', 'open_weighing': None, 'release_reason': reason}
    v.put('trip', trip['id'], at, released)
    disposition(v, released, at, 'withdrawn',
                {'reason': reason, 'evidence': state['evidence'], 'possible': state['possible']})
    return released


def weigh(v, p):
    trip = v.get('trip', text(p['trip']))
    require(trip['status'] == 'held', 'TRIP_STATE', '车次未处于留窗状态')
    require(p['at'] >= trip['at'], 'STALE_ACTION', '称量回执时刻早于留窗')
    weighing_id = text(p['weighing'])
    weighing = v.get('weighing', weighing_id)
    require(weighing['trip'] == trip['id'] and weighing['status'] == 'open',
            'WEIGHING_CLOSED', '称量要求不属于本车次或已经关闭', weighing=weighing_id)
    position = integer(p['position'], 0)
    require(position == weighing['position'], 'WEIGHING_POSITION',
            '读数位置与本次称量要求不符', expected=weighing['position'])
    value = integer(p['value'], 1)
    token = receipt(v, p, 'weigh', 'traffic')
    v.put('weighing', weighing_id, p['at'], {**weighing, 'status': 'reported',
          'value': value, 'receipt': token})
    readings = {**trip['readings'], str(position): value}
    survivors = [manifest for manifest in trip['possible'] if manifest[position] == value]
    if not survivors:
        state = {'outcome': 'release_contradicted', 'possible': [], 'passing': [],
                 'evidence': [{'manifest': m, 'passes': False,
                               'reject': {'code': 'WEIGHING_CONTRADICTION', 'position': position,
                                          'observed': value}} for m in trip['possible']],
                 'next_position': None, 'another_reading_may_change_decision': False,
                 'consumed': len(readings), 'budget': trip['weigh_budget']}
        released = release_hold(v, {**trip, 'readings': readings, 'possible': [],
                                    'open_weighing': None}, p['at'], 'WEIGHING_CONTRADICTION', state)
        return {'id': trip['id'], 'before': 'held', 'after': released['status'],
                'receipt': token, 'weighing': weighing_id, 'position': position, 'value': value,
                'possible': [], 'passing': [], 'outcome': state['outcome'],
                'next_position': None, 'another_reading_may_change_decision': False,
                'evidence': state['evidence']}
    updated = {**trip, 'readings': readings, 'possible': survivors, 'open_weighing': None}
    state = weighing_state(v, updated, p['at'], consumed=len(readings))
    if state['outcome'] == 'weigh_next':
        v.put('trip', trip['id'], p['at'], updated)
        disposition(v, updated, p['at'], 'weighed', state['evidence'])
        opened = open_weighing(v, updated, p['at'], state)
        v.put('trip', trip['id'], p['at'], {**updated, 'open_weighing': opened['id']})
        return {'id': trip['id'], 'before': 'held', 'after': 'held', 'receipt': token,
                'weighing': weighing_id, 'position': position, 'value': value,
                'possible': state['possible'], 'passing': state['passing'],
                'open_weighing': opened, 'next_position': state['next_position'],
                'another_reading_may_change_decision': True, 'outcome': state['outcome'],
                'evidence': state['evidence']}
    if state['outcome'] == 'committable':
        v.put('trip', trip['id'], p['at'], updated)
        disposition(v, updated, p['at'], 'weighed', state['evidence'])
        return {'id': trip['id'], 'before': 'held', 'after': 'held', 'receipt': token,
                'weighing': weighing_id, 'position': position, 'value': value,
                'possible': state['possible'], 'passing': state['passing'],
                'open_weighing': None, 'next_position': state['next_position'],
                'another_reading_may_change_decision': False, 'outcome': state['outcome'],
                'evidence': state['evidence']}
    reason = ('NO_QUALIFIED_MANIFEST' if state['outcome'] == 'release_no_qualified_manifest'
              else 'WEIGH_BUDGET_EXHAUSTED')
    released = release_hold(v, updated, p['at'], reason, state)
    return {'id': trip['id'], 'before': 'held', 'after': released['status'], 'receipt': token,
            'weighing': weighing_id, 'position': position, 'value': value,
            'possible': state['possible'], 'passing': state['passing'],
            'open_weighing': None, 'next_position': None,
            'another_reading_may_change_decision': False, 'outcome': state['outcome'],
            'evidence': state['evidence']}


def commit(v, p):
    trip = v.get('trip', text(p['trip']))
    require(trip['status'] == 'held', 'TRIP_STATE', '仅留窗车次可凭候选清单兑现')
    require(p['at'] >= trip['at'], 'STALE_ACTION', '兑现时刻早于留窗')
    state = weighing_state(v, trip, p['at'], initial=not trip['readings'])
    require(state['outcome'] == 'committable', 'MANIFEST_UNRESOLVED',
            '仍有可能清单未通过剩余窗口核验，或称量预算已尽仍无法确定', evidence=state['evidence'])
    if trip.get('open_weighing'):
        v.put('weighing', trip['open_weighing'], p['at'],
              {**v.get('weighing', trip['open_weighing']), 'status': 'closed'})
    committed = {**trip, 'status': 'reserved', 'open_weighing': None,
                 'committed_manifests': state['passing'], 'promise': v.request}
    committed.pop('groups', None)
    v.put('trip', trip['id'], p['at'], committed)
    v.put('vehicle', trip['vehicle'], p['at'], {'candidate': True, 'axle_types': trip['axle_types'],
          'manifests': trip['manifests'], 'confirmed': state['passing']})
    disposition(v, committed, p['at'], 'granted', state['evidence'])
    return {'id': trip['id'], 'before': 'held', 'after': 'reserved',
            'possible': state['possible'], 'committed_manifests': state['passing'],
            'evidence': state['evidence'], 'outcome': 'committed'}


def disposition(v, trip, at, action, evidence):
    key = f'{v.seq}:{trip["id"]}:{action}'
    v.new('traffic_disposition', key, at, {'trip': trip['id'], 'action': action,
          'promise': trip['promise'], 'window': [trip['start'], trip['end']], 'evidence': evidence})


def act(v, p, action):
    at = p['at']
    trip = v.get('trip', p['trip'])
    before = trip['status']
    require(at >= trip['at'], 'STALE_ACTION', '车辆回执时刻早于已确认状态')
    proof = []
    if action == 'review':
        require(before in ('needs_reschedule', 'reserved'), 'TRIP_STATE', '此车次不能复核预约')
        candidate = {**trip, 'start': p.get('start', trip['start']), 'end': p.get('end', trip['end'])}
        if [candidate['start'], candidate['end']] != [trip['start'], trip['end']]:
            require(at <= candidate['start'], 'WINDOW', '改约窗口不得从过去开始')
        if 'committed_manifests' in trip:
            proof = manifest_evidence(v, candidate, trip['committed_manifests'], at)
            require(all(item['passes'] for item in proof), 'MANIFEST_LIMIT',
                    '仍有可能的整车清单失去通行资格', evidence=proof)
        else:
            proof = window_proof(v, candidate, at)
        conflicts(v, candidate, at)
        trip = {**candidate, 'status': 'reserved', 'promise': v.request}
        disposition(v, trip, at, 'reviewed', proof)
    elif action == 'cancel':
        require(before in ('reserved', 'needs_reschedule', 'held'), 'TRIP_STATE', '仅未驶入车次可取消')
        if before == 'held' and trip.get('open_weighing'):
            open_weighing = trip['open_weighing']
            v.put('weighing', open_weighing, at,
                  {**v.get('weighing', open_weighing), 'status': 'closed'})
            trip['open_weighing'] = None
        trip['status'] = 'cancelled'
        disposition(v, trip, at, 'cancelled', [])
    else:
        if action == 'enter':
            require(before == 'reserved' and inside(trip['start'], trip['end'], at),
                    'ENTRY_WINDOW', '车次无有效驶入承诺或不在窗口内')
            route_check(rules(v, at), trip['route'], trip['direction'])
            if 'committed_manifests' in trip:
                proof = manifest_evidence(v, trip, trip['committed_manifests'], at)
                require(all(item['passes'] for item in proof), 'MANIFEST_LIMIT',
                        '仍有可能的整车清单失去通行资格', evidence=proof)
            else:
                proof = qualify(v, trip, at)
            conflicts(v, trip, at, entering=True)
            trip['status'] = 'in_bridge'
        elif action == 'clear-segment':
            require(before == 'in_bridge' and trip['cleared'] < len(trip['route'])
                    and trip['route'][trip['cleared']] == p['lane'],
                    'SEGMENT_ORDER', '须按路线顺序清空尚未清空的车道')
            trip['cleared'] += 1
        elif action == 'exit':
            require(before == 'in_bridge' and trip['cleared'] == len(trip['route']),
                    'EXIT_PENDING', '尚有应清空车道或车次已离桥')
            trip['status'] = 'exited'
        token = receipt(v, p, action, 'traffic')
        v.new('movement', token, at, {'trip': trip['id'], 'action': action, 'lane': p.get('lane'), 'evidence': proof})
    v.put('trip', trip['id'], at, trip)
    return {'id': trip['id'], 'before': before, 'after': trip['status'], 'evidence': proof,
            'cleared': trip['cleared'], 'receipt': p.get('receipt')}


def refresh(v, at, lanes):
    for trip in v.all('trip').values():
        effective = max(at, trip['at'])
        if not set(trip['route']) & lanes:
            continue
        if trip['status'] == 'reserved' and effective < trip['end']:
            try:
                if 'committed_manifests' in trip:
                    proof = manifest_evidence(v, trip, trip['committed_manifests'], effective)
                    if not all(item['passes'] for item in proof):
                        raise Reject('MANIFEST_LIMIT', '仍有可能的整车清单失去通行资格', evidence=proof)
                else:
                    proof = window_proof(v, trip, effective)
            except Reject as error:
                v.put('trip', trip['id'], effective, {**trip, 'status': 'needs_reschedule'})
                disposition(v, trip, effective, 'withdrawn', error.result)
            else:
                disposition(v, trip, effective, 'rechecked', proof)
        elif trip['status'] == 'in_bridge':
            try:
                if 'committed_manifests' in trip:
                    remaining_route = trip['route'][trip['cleared']:]
                    for manifest in trip['committed_manifests']:
                        qualify(v, manifest_trip(trip, manifest), effective, remaining_route)
                else:
                    qualify(v, trip, effective, trip['route'][trip['cleared']:])
            except Reject as error:
                disposition(v, trip, effective, 'coordination', error.result)
