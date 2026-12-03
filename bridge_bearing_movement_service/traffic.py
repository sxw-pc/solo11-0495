"""Window promises and witnessed vehicle movements."""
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
        if not entering and other['status'] == 'reserved':
            affected = set(other['route']) & set(trip['route'])
            if overlaps(other['start'], other['end'], trip['start'], trip['end']):
                require(not (same_vehicle or affected), 'WINDOW_CONFLICT', '预约窗口已有承诺',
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
    require(previous is None or previous['groups'] == p['groups'], 'VEHICLE_GROUPS', '同一车辆轴组与登记不符')
    candidate = {**p, 'id': trip, 'status': 'reserved', 'cleared': 0, 'promise': v.request}
    proof = window_proof(v, candidate, p['at'])
    conflicts(v, candidate, p['at'])
    if previous is None:
        v.new('vehicle', vehicle, p['at'], {'groups': p['groups']})
    v.new('trip', trip, p['at'], candidate)
    disposition(v, candidate, p['at'], 'granted', proof)
    return {'id': trip, 'after': 'reserved', 'evidence': proof}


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
        proof = window_proof(v, candidate, at)
        conflicts(v, candidate, at)
        trip = {**candidate, 'status': 'reserved', 'promise': v.request}
        disposition(v, trip, at, 'reviewed', proof)
    elif action == 'cancel':
        require(before in ('reserved', 'needs_reschedule'), 'TRIP_STATE', '仅未驶入车次可取消')
        trip['status'] = 'cancelled'
        disposition(v, trip, at, 'cancelled', [])
    else:
        if action == 'enter':
            require(before == 'reserved' and inside(trip['start'], trip['end'], at),
                    'ENTRY_WINDOW', '车次无有效驶入承诺或不在窗口内')
            route_check(rules(v, at), trip['route'], trip['direction'])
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
                proof = window_proof(v, trip, effective)
            except Reject as error:
                v.put('trip', trip['id'], effective, {**trip, 'status': 'needs_reschedule'})
                disposition(v, trip, effective, 'withdrawn', error.result)
            else:
                disposition(v, trip, effective, 'rechecked', proof)
        elif trip['status'] == 'in_bridge':
            try:
                qualify(v, trip, effective, trip['route'][trip['cleared']:])
            except Reject as error:
                disposition(v, trip, effective, 'coordination', error.result)


def in_bridge_replacement_check(v, at):
    """换版时仍在桥上的车：每条尚未清空的车道都须在新版下合格。"""
    blocked = []
    for trip in v.all('trip').values():
        if trip['status'] != 'in_bridge':
            continue
        remaining = trip['route'][trip['cleared']:]
        try:
            route_check(rules(v, at), remaining, trip['direction'])
            qualify(v, trip, at, remaining)
        except Reject as error:
            blocked.append({'trip': trip['id'], 'lanes': remaining, 'reason': error.result})
    return blocked


def reserved_replacement_failures(v, at):
    """尚未驶入的预约按换版后的实际时间线核对整个剩余窗口，返回 (车次, 失败证据) 列表。"""
    failures = []
    for trip in v.all('trip').values():
        if trip['status'] != 'reserved' or trip['end'] <= at:
            continue
        try:
            window_proof(v, trip, at)
        except Reject as error:
            failures.append((trip, error.result))
    return failures
