"""Window promises and witnessed vehicle movements."""
from datetime import datetime, timedelta
from itertools import product

from .config import inside, integer, overlaps, rules, text
from .observe import evaluate
from .storage import InputError, Reject, require, time

# 联动改约固定裁决顺序：先少打扰司机，再压低最大延迟，最后按车次与窗口字典序稳定平局。
PLAN_POLICY = ('changed_drivers', 'max_delay_seconds', 'trip_window_lexicographic')
PLAN_ELIGIBLE_STATES = ('reserved', 'needs_reschedule')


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


def window_pairs(v, entries, at):
    """解析申请中的完整窗口，拒绝空、反向、过去或重复的窗口。"""
    pairs = {}
    for entry in entries:
        require(isinstance(entry, dict), 'PLAN_SCOPE', '参与车条目须为对象')
        trip_id = text(entry['trip'])
        choices = entry.get('windows')
        require(isinstance(choices, list) and choices, 'PLAN_WINDOW',
                '每辆参与车须给出至少一个可接受窗口', trip=trip_id)
        parsed = []
        seen = set()
        for window in choices:
            require(isinstance(window, dict) and 'start' in window and 'end' in window,
                    'PLAN_WINDOW', '窗口须包含 start 和 end', trip=trip_id)
            start, end = time(window['start']), time(window['end'])
            require(at <= start < end, 'WINDOW', '须预约尚未开始的有效窗口', trip=trip_id)
            pair = (start, end)
            require(pair not in seen, 'PLAN_WINDOW', '同一车辆的候选窗口不得重复', trip=trip_id)
            seen.add(pair)
            parsed.append(pair)
        pairs[trip_id] = parsed
    return pairs


def outside_conflict(v, candidate, group, at):
    """组外预约照旧占用；桥上车辆尚未清空的车道及车辆本身按现有规则判定。"""
    for other in [*v.all('trip').values(), *v.all('trip', at).values()]:
        if other['id'] in group or other['id'] == candidate['id']:
            continue
        same_vehicle = other['vehicle'] == candidate['vehicle']
        if other['status'] == 'in_bridge':
            affected = set(other['route'][other['cleared']:]) & set(candidate['route'])
            if same_vehicle or affected:
                return other['id'], sorted(affected), 'ACTUAL_OCCUPANCY'
        if other['status'] == 'reserved' and overlaps(other['start'], other['end'],
                                                      candidate['start'], candidate['end']):
            affected = set(other['route']) & set(candidate['route'])
            if same_vehicle or affected:
                return other['id'], sorted(affected), 'WINDOW_CONFLICT'
    return None


def pair_conflict(left, right):
    """组内两个新窗口不能在同车或共用车道上交叠。"""
    if not overlaps(left['start'], left['end'], right['start'], right['end']):
        return None
    same_vehicle = left['vehicle'] == right['vehicle']
    shared = sorted(set(left['route']) & set(right['route']))
    if same_vehicle or shared:
        return {'trips': sorted((left['id'], right['id'])), 'lanes': shared,
                'reason': 'SAME_VEHICLE' if same_vehicle else 'WINDOW_CONFLICT'}
    return None


def allocation_item(trip, start, end, proofs, policy_at):
    original = (trip['start'], trip['end'])
    changed = (start, end) != original
    delay = (datetime.fromisoformat(start) - datetime.fromisoformat(original[0])).total_seconds()
    return {'trip': trip['id'], 'vehicle': trip['vehicle'], 'route': trip['route'],
            'direction': trip['direction'], 'groups': trip['groups'],
            'previous_promise': trip['promise'], 'window': [start, end],
            'original_window': list(original), 'changed': changed, 'delay_seconds': int(delay),
            'evidence': proofs[(trip['id'], start, end)], 'evaluated_at': policy_at}


def load_plan_participants(v, entries, at):
    participants, seen = [], set()
    require(isinstance(entries, list) and len(entries) >= 2, 'PLAN_SCOPE',
            '联动改约须至少包含两辆参与车')
    for entry in entries:
        trip_id = text(entry['trip'])
        require(trip_id not in seen, 'PLAN_SCOPE', '联动改约中的车次不得重复', trip=trip_id)
        seen.add(trip_id)
        trip = v.get('trip', trip_id)
        require(trip['status'] in PLAN_ELIGIBLE_STATES, 'TRIP_STATE',
                '仅尚未驶入的车次可参与联动改约', id=trip_id)
        require(text(entry['promise']) == trip['promise'], 'PROMISE_STALE',
                '申请中的承诺编号与当前有效承诺不符', trip=trip_id,
                expected=entry['promise'], current=trip['promise'])
        require(at < trip['end'], 'WINDOW', '原预约窗口已结束，不能参与联动改约', trip=trip_id)
        participants.append(trip)
    return participants


def plan(v, p):
    at = p['at']
    entries = p.get('participants')
    pairs = window_pairs(v, entries if isinstance(entries, list) else [], at)
    participants = load_plan_participants(v, entries, at)
    group = {trip['id'] for trip in participants}
    viable, rejections = {}, []
    for trip in participants:
        for start, end in pairs[trip['id']]:
            candidate = {**trip, 'start': start, 'end': end}
            try:
                proofs = window_proof(v, candidate, at)
                blocker = outside_conflict(v, candidate, group, at)
                require(blocker is None, blocker[2] if blocker else 'WINDOW_CONFLICT',
                        '候选窗口被组外承诺或实体占用挡住',
                        blocker=blocker[0] if blocker else None,
                        lanes=blocker[1] if blocker else [])
            except Reject as error:
                rejections.append({'trip': trip['id'], 'window': [start, end], **error.result})
            else:
                viable[(trip['id'], start, end)] = proofs
    best, best_score, alternatives = None, None, 0
    options = [[(trip['id'], pair[0], pair[1]) for pair in pairs[trip['id']]]
               for trip in participants]
    trip_by_id = {trip['id']: trip for trip in participants}
    for combo in product(*options):
        if any((trip_id, start, end) not in viable for trip_id, start, end in combo):
            continue
        candidates = [{**trip_by_id[trip_id], 'start': start, 'end': end}
                      for trip_id, start, end in combo]
        clash = next((issue for pair_index in range(len(candidates))
                      for other in candidates[pair_index + 1:]
                      for issue in [pair_conflict(candidates[pair_index], other)] if issue), None)
        if clash:
            rejections.append({'window_conflict': clash})
            continue
        allocation = [allocation_item(trip_by_id[trip_id], start, end, viable, at)
                      for trip_id, start, end in combo]
        changed = sum(1 for item in allocation if item['changed'])
        max_delay = max(item['delay_seconds'] for item in allocation)
        tie_break = [(item['trip'], item['window'][0], item['window'][1]) for item in allocation]
        score = (changed, max_delay, tie_break)
        alternatives += 1
        if best_score is None or score < best_score:
            best_score, best = score, allocation
    if best is None:
        raise Reject('PLAN_NO_SOLUTION', '整组无可行安排，原承诺保持有效', evidence=rejections)
    body = {'status': 'proposed', 'at': at, 'policy': list(PLAN_POLICY),
            'participants': [{'trip': item['trip'], 'promise': item['previous_promise'],
                              'window': item['original_window']} for item in best],
            'allocation': best, 'changed_drivers': best_score[0],
            'max_delay_seconds': best_score[1], 'feasible_alternatives': alternatives}
    stored = v.new('reschedule_plan', text(p['plan']), at, body)
    for item in best:
        key = f'{v.seq}:{item["trip"]}:planned:{stored["id"]}'
        v.put('traffic_disposition', key, at, {'trip': item['trip'], 'action': 'planned',
              'promise': item['previous_promise'], 'window': item['original_window'],
              'evidence': [], 'plan': stored['id']})
    return {'id': stored['id'], 'after': 'proposed', 'policy': list(PLAN_POLICY),
            'allocation': best, 'changed_drivers': best_score[0],
            'max_delay_seconds': best_score[1], 'feasible_alternatives': alternatives,
            'rejected_windows': rejections}


def confirm_plan(v, p):
    at = p['at']
    plan_id = text(p['plan'])
    stored = v.get('reschedule_plan', plan_id)
    require(stored['status'] == 'proposed', 'PLAN_STATE', '拟案已确认或已失效，不能重复换发',
            id=plan_id, status=stored['status'])
    trips = {trip['id']: trip for trip in v.all('trip').values()}
    selected, group = [], {item['trip'] for item in stored['allocation']}
    for item in stored['allocation']:
        trip = trips.get(item['trip'])
        require(trip is not None and trip['status'] in PLAN_ELIGIBLE_STATES, 'TRIP_STATE',
                '原承诺已失效或车次已驶入，整份拟案退回', id=item['trip'])
        require(trip['promise'] == item['previous_promise'], 'PROMISE_STALE',
                '原承诺在拟案后发生变化，整份拟案退回', trip=item['trip'],
                expected=item['previous_promise'], current=trip['promise'])
        start, end = item['window']
        candidate = {**trip, 'start': start, 'end': end}
        proofs = window_proof(v, candidate, at)
        blocker = outside_conflict(v, candidate, group, at)
        require(blocker is None, blocker[2] if blocker else 'WINDOW_CONFLICT',
                '所选窗口已被占用，整份拟案退回', blocker=blocker[0] if blocker else None,
                lanes=blocker[1] if blocker else [])
        selected.append({**candidate, 'proofs': proofs})
    for index, candidate in enumerate(selected):
        for other in selected[index + 1:]:
            clash = pair_conflict(candidate, other)
            require(clash is None, 'PLAN_CONFLICT', '组内窗口互相交叠，整份拟案退回', evidence=clash)
    original_windows = {item['trip']: item['original_window'] for item in stored['allocation']}
    results = []
    for candidate in sorted(selected, key=lambda row: row['id']):
        before = candidate['status']
        unchanged = [candidate['start'], candidate['end']] == original_windows[candidate['id']]
        if unchanged:
            updated = {**candidate, 'status': 'reserved'}
            disposition(v, updated, at, 'rechecked', candidate['proofs'])
        else:
            updated = {**candidate, 'status': 'reserved', 'promise': v.request}
            disposition(v, updated, at, 'reissued', candidate['proofs'])
        v.put('trip', updated['id'], at, updated)
        results.append({'trip': updated['id'], 'before': before, 'after': 'reserved',
                        'window': [updated['start'], updated['end']],
                        'promise': updated['promise'], 'reissued': not unchanged,
                        'evidence': candidate['proofs']})
    v.put('reschedule_plan', plan_id, at, {**stored, 'status': 'confirmed',
                                            'confirmed_at': at, 'receipt': v.request})
    return {'id': plan_id, 'after': 'confirmed', 'receipt': v.request, 'results': results,
            'changed_drivers': stored['changed_drivers'],
            'max_delay_seconds': stored['max_delay_seconds']}
