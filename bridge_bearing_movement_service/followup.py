"""Exposure follow-up: clock-offset reconstructions over bridge occupancy.

A review asks whether a bearing reading ever exceeded its working range
while a vehicle occupied the lane that the reading protects.  Camera clocks
are uncalibrated, so a conclusion is only published when every offset
interpretation consistent with the timing evidence agrees:

* every interpretation exposes the vehicle  -> confirmed;
* every interpretation clears it            -> excluded;
* anything else                             -> pending review.

Occupancy is the left-closed/right-open interval from the witnessed entry
of the trip to the witnessed clearing of the offending lane.  When no
clearing witness exists yet the interval ends at the review's registration
instant; neither the reservation window nor the vehicle's complete exit
can stand in for that endpoint.  A trustworthy exceedance is exposure
evidence, a trustworthy non-exceedance clears that hit, and a revoked,
conflicting or expired point can only keep the hit unresolved.  Repair
isolation on its own never proves a displacement exceedance.

Each registration publishes a fresh conclusion built from the whole ledger,
so a late reading or validity correction can supersede an earlier one.  A
conclusion becomes an actionable item only once per (review, vehicle-
group); prior published conclusions and items stay queryable.
"""
import json
from datetime import datetime, timezone
from itertools import combinations, product

from .config import inside, rules
from .observe import lane_conditions
from .storage import InputError, Reject, require, time


ACTIVE_REPAIR = {'working', 'paused', 'needs_review'}
CURRENT_ITEM = {'open', 'claimed'}
EXPOSED, EXCLUDED, PENDING = 'confirmed', 'excluded', 'pending_review'


# --- input helpers ---------------------------------------------------------

def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise InputError(f'{label} 须为非空字符串')
    return value


def _integer(value, label, minimum=None):
    if type(value) is not int or (minimum is not None and value < minimum):
        raise InputError(f'{label} 须为 JSON 整数')
    return value


def _items(value, label, ordered=False):
    if not isinstance(value, list) or not value:
        raise InputError(f'{label} 须为非空列表')
    return value


def _iso(epoch):
    return time(datetime.fromtimestamp(epoch, timezone.utc).isoformat())


def _epoch(value):
    return int(datetime.fromisoformat(value).timestamp())


def _group(flashes):
    groups = {}
    for flash in flashes:
        groups.setdefault(flash['flash'], []).append(flash)
    return groups


# --- review registration ---------------------------------------------------

def _validate_review(v, p):
    key = _text(p.get('review'), 'review')
    lane = _text(p.get('lane'), 'lane')
    if p.get('recorded_epoch') is not None:
        _integer(p['recorded_epoch'], 'recorded_epoch')
    r = rules(v, p['at'])
    require(lane in r['lanes'], 'REVIEW_LANE', f'车道未登记：{lane}', lane=lane)
    cameras, flashes, tapes = [], [], []
    seen_cameras, seen_tapes, seen_flashes = set(), set(), set()
    for index, item in enumerate(_items(p.get('cameras'), 'cameras')):
        if not isinstance(item, dict):
            raise InputError(f'第 {index + 1} 台相机须为 JSON 对象')
        name = _text(item.get('camera'), 'camera')
        require(name not in seen_cameras, 'CAMERA_DUPLICATE', f'相机重复登记：{name}')
        seen_cameras.add(name)
        offsets = _items(item.get('offsets'), f'相机 {name} 的偏移候选')
        values = [_integer(o, f'相机 {name} 的偏移') for o in offsets]
        require(len(values) == len(set(values)), 'CAMERA_OFFSETS', f'相机 {name} 的偏移候选须互不相同')
        cameras.append({'camera': name, 'offsets': sorted(values)})
    for index, item in enumerate(_items(p.get('tapes'), 'tapes')):
        if not isinstance(item, dict):
            raise InputError(f'第 {index + 1} 段录像须为 JSON 对象')
        tape = _text(item.get('tape'), 'tape')
        require(tape not in seen_tapes, 'TAPE_DUPLICATE', f'录像编号重复：{tape}')
        seen_tapes.add(tape)
        camera = _text(item.get('camera'), 'camera')
        require(camera in seen_cameras, 'TAPE_CAMERA', f'录像相机未登记：{camera}')
        recorded = time(item['recorded']) if item.get('recorded') is not None else None
        local = item['local_epoch'] if item.get('local_epoch') is not None else item.get('local')
        tapes.append({'tape': tape, 'camera': camera, 'local_epoch': _integer(local, '录像本地时刻'),
                      'recorded': recorded})
    for index, item in enumerate(p.get('flashes') or []):
        if not isinstance(item, dict):
            raise InputError(f'第 {index + 1} 次闪光须为 JSON 对象')
        flash = _text(item.get('flash'), 'flash')
        camera = _text(item.get('camera'), 'camera')
        require(camera in seen_cameras, 'FLASH_CAMERA', f'闪光相机未登记：{camera}')
        require((flash, camera) not in seen_flashes, 'FLASH_DUPLICATE', f'闪光见证重复：{flash}/{camera}')
        seen_flashes.add((flash, camera))
        flashes.append({'flash': flash, 'camera': camera,
                        'local_epoch': _integer(item.get('local_epoch'), '闪光本地时刻')})
    return key, lane, cameras, tapes, flashes


def _occupancy(v, lane, at):
    """Witnessed intervals during which a trip occupied the reviewed lane."""
    entries = sorted((m for m in v.rows('movement', at=at) if m['action'] == 'enter'),
                     key=lambda m: (m['at'], m['seq']))
    clears = sorted((m for m in v.rows('movement', at=at)
                     if m['action'] == 'clear-segment' and m.get('lane') == lane),
                    key=lambda m: (m['at'], m['seq']))
    at_epoch = _epoch(at)
    lines = []
    for entry in entries:
        trip = entry['trip']
        state = [row for row in v.rows('trip', trip, at)
                 if (row['at'], row['seq']) <= (entry['at'], entry['seq'])]
        if not state or state[-1]['status'] != 'in_bridge' or lane not in state[-1]['route']:
            continue
        clear = next((m for m in clears if m['trip'] == trip
                      and (m['at'], m['seq']) >= (entry['at'], entry['seq'])), None)
        if clear is None:
            require(at_epoch > _epoch(entry['at']), 'REVIEW_AFTER_ENTRY',
                    '尚无清空见证时登记时刻须晚于驶入', trip=trip)
            end = at
            witness = 'registered'
        else:
            end, witness = clear['at'], 'clear-segment'
        require(_epoch(end) > _epoch(entry['at']), 'OCCUPANCY_EMPTY',
                '车道占用区间为空，不能作为回访范围', trip=trip)
        lines.append({'trip': trip, 'vehicle': state[-1]['vehicle'], 'lane': lane,
                      'start': entry['at'], 'end': end,
                      'start_epoch': _epoch(entry['at']), 'end_epoch': _epoch(end),
                      'entry_receipt': entry['id'], 'clear_receipt': clear and clear['id'],
                      'end_witness': witness})
    return lines


# --- clock interpretations --------------------------------------------------

def _pins(v, review):
    pinned = {}
    for row in v.rows('clock'):
        if row.get('review') != review['id']:
            continue
        require(row['camera'] in {c['camera'] for c in review['cameras']},
                'CLOCK_CAMERA', '对时记录相机不属于该事件')
        pinned.setdefault(row['camera'], set()).add(row['offset'])
    require(all(len(values) == 1 for values in pinned.values()), 'CLOCK_CONFLICT',
            '同一相机的对时记录互相矛盾', pins=sorted((k, sorted(v)) for k, v in pinned.items()))
    return pinned


def _flash_groups(review):
    return _group([f for f in review['flashes'] if f['camera'] in {c['camera'] for c in review['cameras']}])


def _consistent(assignment, groups):
    for witnesses in groups.values():
        for left, right in zip(witnesses, witnesses[1:]):
            if left['local_epoch'] + assignment[left['camera']] != \
                    right['local_epoch'] + assignment[right['camera']]:
                return False
    return True


def _interpretations_with_pins(review, pins):
    """All one-offset-per-camera assignments consistent with every witness."""
    groups = _flash_groups(review)
    domains = []
    for camera in review['cameras']:
        allowed = pins.get(camera['camera']) if pins else None
        values = sorted(allowed) if allowed else list(camera['offsets'])
        if not values:
            return []
        domains.append((camera['camera'], values))
    result = []
    for chosen in product(*[values for _, values in domains]):
        assignment = dict(zip([name for name, _ in domains], chosen))
        if _consistent(assignment, groups):
            result.append(assignment)
    return result


# --- evidence -------------------------------------------------------------

def _classify(lane):
    points = lane.get('points') or []
    if any(point.get('status') == 'exceeded' for point in points):
        return 'exposed'
    if points and all(point.get('status') == 'within' for point in points):
        return 'excluded'
    return 'pending'


def _hit(v, review, tape, offset, flags_at):
    instant = tape['local_epoch'] + offset
    at = _iso(instant)
    lane = lane_conditions(v, at, [review['lane']], flags_at=flags_at).get(review['lane'], {})
    verdict = _classify(lane)
    points = [{'point': p['point'], 'status': p['status'], 'reason': p.get('reason'),
               'reading': p.get('reading'), 'raw': p.get('raw'), 'temperature': p.get('temperature'),
               'work': p.get('work'), 'baseline': p.get('baseline'),
               'valid_until': p.get('valid_until'), 'evidence': p.get('evidence')}
              for p in lane.get('points') or []]
    return {'tape': tape['tape'], 'camera': tape['camera'], 'local_epoch': tape['local_epoch'],
            'offset': offset, 'instant': at, 'instant_epoch': instant, 'verdict': verdict,
            'lane_status': lane.get('status'), 'points': points, 'evidence': lane.get('evidence', [])}


# --- conclusion -----------------------------------------------------------

def _minimal_cover(candidates, sets):
    """Smallest candidate set touching every non-empty exposed set, stably.

    Candidates are sorted so several equally small covers always resolve to
    the same choice on every replay of the same evidence.
    """
    if not sets or any(not exposed for exposed in sets):
        return None
    ordered = sorted(candidates)
    for size in range(1, len(ordered) + 1):
        for combo in combinations(ordered, size):
            if all(any(name in combo for name in exposed) for exposed in sets):
                return list(combo)
    return None


def derive(v, review, flags_at):
    """Recompute conclusions from the whole ledger for the frozen occupancy."""
    try:
        pins = _pins(v, review)
    except Reject as error:
        return {'conflict': {'reason': error.result['code'],
                             'message': error.result['message'],
                             'pins': error.result.get('pins')}}
    interps = _interpretations_with_pins(review, pins)
    if not interps:
        return {'conflict': {'reason': 'CLOCK_CONFLICT', 'message': '对时证据排除了全部解释'}}
    lines = review['lines']
    interpretations = []
    states = {line['trip']: {'trip': line['trip'], 'vehicle': line['vehicle'],
                             'lane': line['lane'], 'start': line['start'], 'end': line['end'],
                             'exposed_in': [], 'excluded_in': [], 'pending_in': [],
                             'hits': []} for line in lines}
    for index, assignment in enumerate(interps):
        exposed = set()
        record = {'index': index, 'offsets': assignment, 'vehicles': {}}
        for line in lines:
            hits = []
            for tape in review['tapes']:
                instant = tape['local_epoch'] + assignment[tape['camera']]
                if not (line['start_epoch'] <= instant < line['end_epoch']):
                    continue
                hit = _hit(v, review, tape, assignment[tape['camera']], flags_at)
                hits.append(hit)
                states[line['trip']]['hits'].append({'interpretation': index, **hit})
            exposed_now = any(hit['verdict'] == 'exposed' for hit in hits)
            pending_now = any(hit['verdict'] == 'pending' for hit in hits)
            outcome = 'exposed' if exposed_now else 'pending' if pending_now else 'excluded'
            record['vehicles'][line['trip']] = {'outcome': outcome, 'hits': hits}
            target = states[line['trip']]['exposed_in' if outcome == 'exposed'
                                             else 'pending_in' if outcome == 'pending'
                                             else 'excluded_in']
            target.append(index)
            if exposed_now:
                exposed.add(line['trip'])
        record['exposed'] = sorted(exposed)
        interpretations.append(record)
    for trip, state in states.items():
        if all(index in state['exposed_in'] for index in range(len(interps))):
            state['state'] = EXPOSED
        elif all(index in state['excluded_in'] for index in range(len(interps))):
            state['state'] = EXCLUDED
        else:
            state['state'] = PENDING
        state['interpreting'] = len(interps)
        state['basis'] = {
            'span': [state['start'], state['end']],
            'entry_receipt': next(line['entry_receipt'] for line in lines if line['trip'] == trip),
            'clear_receipt': next(line['clear_receipt'] for line in lines if line['trip'] == trip),
            'exposed_interpretations': state['exposed_in'],
            'excluded_interpretations': state['excluded_in'],
            'pending_interpretations': state['pending_in'],
            'tapes': sorted({hit['tape'] for hit in state['hits']}),
            'points': sorted({point['point'] for hit in state['hits'] for point in hit['points']}),
            'readings': sorted({point['reading'] for hit in state['hits']
                                for point in hit['points'] if point.get('reading')}),
            'baselines': sorted({point['baseline'] for hit in state['hits']
                                 for point in hit['points'] if point.get('baseline')}),
        }
    candidates = [trip for trip, state in states.items() if state['state'] == PENDING]
    cover = None
    if candidates:
        sets = [interpretation['exposed'] and
                [trip for trip in interpretation['exposed'] if trip in candidates]
                for interpretation in interpretations]
        if all(sets):
            cover = _minimal_cover(candidates, sets)
    if cover is not None and len(cover) == 1:
        cover = None
    return {'review': review['id'], 'lane': review['lane'], 'tapes': review['tapes'],
            'cameras': review['cameras'], 'flashes': review['flashes'],
            'pins': sorted((camera, sorted(values)) for camera, values in pins.items()),
            'interpretations': interpretations, 'vehicles': states,
            'joint': cover, 'conflict': None, 'lines': lines}


# --- items -------------------------------------------------------------

def _guarantee(mode, kind, vehicles, states):
    names = '、'.join(vehicles)
    if kind == 'joint':
        return {'mode': mode, 'kind': kind, 'vehicles': vehicles,
                'text': f'{names} 中至少一辆命中：全部可行解释均至少暴露其中一辆',
                'states': {trip: states[trip]['state'] for trip in vehicles},
                'individual_conclusion': False}
    if kind == 'confirmed':
        return {'mode': mode, 'kind': kind, 'vehicles': vehicles,
                'text': f'{names} 已证实暴露',
                'states': {trip: states[trip]['state'] for trip in vehicles},
                'individual_conclusion': True}
    return {'mode': mode, 'kind': kind, 'vehicles': vehicles,
            'text': f'{names} 尚待核实：可行解释中仍存在暴露可能，尚未全部证成',
            'states': {trip: states[trip]['state'] for trip in vehicles},
            'individual_conclusion': False}


def _desired(review, derived):
    mode = review['mode']
    states = derived['vehicles']
    pending = [trip for trip, state in states.items() if state['state'] == PENDING]
    confirmed = [trip for trip, state in states.items() if state['state'] == EXPOSED]
    desired = []
    if mode == 'joint' and derived['joint']:
        desired.append(_guarantee('joint', 'joint', derived['joint'], states))
    for trip in pending:
        if mode == 'joint' and derived['joint'] and trip in derived['joint']:
            continue
        desired.append(_guarantee(mode, 'pending', [trip], states))
    return desired


def _signature(item):
    return item['mode'], item['kind'], tuple(item['vehicles'])


def _sync(v, review, derived, at):
    desired = _desired(review, derived)
    existing = [item for item in v.all('followup_item').values()
                if item['review'] == review['id'] and item['status'] in CURRENT_ITEM]
    matched = set()
    created = []
    for want in desired:
        same = next((item for item in existing if _signature(item) == _signature(want)), None)
        if same is not None:
            matched.add(same['id'])
            continue
        identifier = f'{review["id"]}:{v.seq}:{want["kind"]}:{":".join(want["vehicles"])}'
        row = v.new('followup_item', identifier, at, {'review': review['id'], 'status': 'open',
                                                      'created_seq': v.seq, **want})
        created.append(row['id'])
    for item in existing:
        if item['id'] in matched:
            continue
        v.put('followup_item', item['id'], at, {**item, 'status': 'superseded',
                                                'superseded_at': at,
                                                'superseded_seq': v.seq,
                                                'superseded_by': v.request})
    return created


def _publish(v, review, derived, at):
    """Append a new conclusion revision unless it repeats the published one."""
    previous = v.get('exposure_state', review['id'], required=False)
    signature = json.loads(json.dumps(
        {key: derived[key] for key in ('interpretations', 'vehicles', 'joint', 'pins', 'lines')}))
    if previous is not None and previous.get('signature') == signature:
        return previous
    reference = None if previous is None else reference_of(v, review['id'])
    return v.put('exposure_state', review['id'], at,
                 {'review': review['id'], 'derived': derived, 'signature': signature,
                  'previous': reference, 'published_at': at, 'published_seq': v.seq})


def reference_of(v, review_id):
    row = v.get('exposure_state', review_id)
    return {'seq': row['seq'], 'at': row['at'], 'request': row.get('published_by'),
            'vehicles': {trip: state['state'] for trip, state in row['derived']['vehicles'].items()},
            'joint': row['derived']['joint']}


def _refresh_one(v, review, at):
    derived = derive(v, review, at)
    if derived.get('conflict'):
        # A contradictory witness must not displace a published list.
        return {'review': review['id'], 'conflict': derived['conflict'], 'created': []}
    previous = v.get('exposure_state', review['id'], required=False)
    _publish(v, review, derived, at)
    created = _sync(v, review, derived, at)
    current = v.get('exposure_state', review['id'])
    return {'review': review['id'], 'conflict': None,
            'vehicles': {trip: state['state'] for trip, state in derived['vehicles'].items()},
            'joint': derived['joint'], 'created': created, 'changed': previous is None
            or previous['signature'] != current['signature']}


def refresh(v, at):
    """Re-evaluate every review after observations change; publish atomically."""
    changed = {}
    for review in v.all('exposure_review').values():
        outcome = _refresh_one(v, review, at)
        if outcome['conflict']:
            continue
        if outcome['changed'] or outcome['created']:
            changed[review['id']] = outcome
    return changed


# --- public commands -----------------------------------------------------

def register(v, p):
    key, lane, cameras, tapes, flashes = _validate_review(v, p)
    require(v.get('exposure_review', key, required=False) is None, 'DUPLICATE', f'编号已使用：{key}')
    mode = p.get('mode', 'joint')
    require(mode in ('unit', 'joint'), 'REVIEW_MODE', '回访办法须为 unit 或 joint')
    frozen = _occupancy(v, lane, p['at'])
    flash_offsets = sorted({f['local_epoch'] for f in flashes})
    reference = [{'camera': c['camera'], 'offsets': c['offsets']} for c in cameras]
    review = {'id': key, 'at': p['at'], 'review': key, 'lane': lane, 'mode': mode,
              'cameras': cameras, 'tapes': tapes, 'flashes': flashes, 'lines': frozen,
              'basis': {'reference': reference, 'flash_offsets': flash_offsets}}
    v.new('exposure_review', key, p['at'], review)
    derived = derive(v, review, p['at'])
    require(not derived.get('conflict'), 'CLOCK_CONFLICT', '对时证据排除了全部解释',
            evidence=derived.get('conflict'))
    _publish(v, review, derived, p['at'])
    created = _sync(v, review, derived, p['at'])
    return {'id': key, 'after': {'review': key, 'lane': lane, 'mode': mode, 'references': reference,
                                 'vehicles': {trip: state['state'] for trip, state in derived['vehicles'].items()},
                                 'joint': derived['joint']}, 'evidence': derived,
            'items': created}


def clock(v, p):
    record = _text(p.get('record'), 'record')
    review = v.get('exposure_review', _text(p.get('review'), 'review'))
    camera = _text(p.get('camera'), 'camera')
    offset = _integer(p.get('offset'), 'offset')
    camera_spec = next((c for c in review['cameras'] if c['camera'] == camera), None)
    require(camera_spec is not None, 'CLOCK_CAMERA', '对时记录的相机不属于该事件')
    require(offset in camera_spec['offsets'], 'CLOCK_OFFSET', '对时偏移不在该相机的候选之内')
    require(v.get('clock', record, at=p['at'], required=False) is None, 'DUPLICATE', f'编号已使用：{record}')
    pins = _pins(v, review)
    pins.setdefault(camera, set()).add(offset)
    # Backdate the header to the review's registration so later lookups of
    # that instant see the pin; the record's own `at` keeps the registration.
    v.new('clock', record, review['at'], {'record': record, 'review': review['id'],
                                          'camera': camera, 'offset': offset, 'registered_at': p['at']})
    interps = _interpretations_with_pins(review, pins)
    require(interps, 'CLOCK_CONFLICT', '对时证据排除了全部解释',
            pins=[(name, sorted(values)) for name, values in pins.items()])
    derived = derive(v, review, p['at'])
    require(not derived.get('conflict'), 'CLOCK_CONFLICT', '对时证据排除了全部解释')
    _publish(v, review, derived, p['at'])
    created = _sync(v, review, derived, p['at'])
    return {'id': record, 'before': None,
            'after': {'review': review['id'], 'camera': camera, 'offset': offset,
                      'vehicles': {trip: state['state'] for trip, state in derived['vehicles'].items()}},
            'evidence': [record], 'items': created}


def _item(v, identifier):
    item = v.get('followup_item', _text(identifier, 'item'))
    require(item['status'] in CURRENT_ITEM, 'ITEM_NOT_CURRENT', '该事项已不是当前可办事项',
            item=item['id'], status=item['status'])
    return item


def claim(v, p):
    item = _item(v, p.get('item'))
    operator = _text(p.get('operator'), 'operator')
    require(item['status'] == 'open', 'ITEM_CLAIMED', '该事项已被领取', item=item['id'],
            operator=item.get('claimed_by'))
    body = {**item, 'status': 'claimed', 'claimed_by': operator,
            'claimed_at': p['at'], 'claimed_seq': v.seq, 'claim_receipt': v.request}
    v.put('followup_item', item['id'], p['at'], body)
    return {'id': item['id'], 'before': 'open', 'after': 'claimed',
            'evidence': [v.request], 'item': body}


def close(v, p):
    item = _item(v, p.get('item'))
    operator = _text(p.get('operator'), 'operator')
    outcome = _text(p.get('outcome'), 'outcome')
    require(item['status'] in ('claimed', 'superseded') and item.get('claimed_by'),
            'ITEM_STATE', '仅已领取的事项可办结')
    require(operator == item['claimed_by'], 'OPERATOR', '仅领取人可办结该事项', claimer=item['claimed_by'])
    body = {**item, 'status': 'closed', 'outcome': outcome, 'closed_at': p['at'],
            'closed_seq': v.seq, 'note': p.get('note')}
    v.put('followup_item', item['id'], p['at'], body)
    return {'id': item['id'], 'before': 'claimed', 'after': 'closed',
            'evidence': [v.request], 'item': body}


# --- read side ---------------------------------------------------------

def public_view(v, at):
    """Current actionable items and the published conclusion per review."""
    items = [item for item in v.all('followup_item', at).values() if item['status'] in CURRENT_ITEM]
    states = {}
    for name, row in v.all('exposure_state', at).items():
        derived = row['derived']
        states[name] = {'review': name, 'lane': derived['lane'],
                        'vehicles': {trip: state['state'] for trip, state in derived['vehicles'].items()},
                        'joint': derived['joint'], 'seq': row['seq'], 'published_at': row['published_at']}
    return {'followups': {'items': sorted(items, key=lambda i: i['id']),
                          'states': states}}


def report(v, identifier, at):
    reviews = v.all('exposure_review', at)
    revisions = {name: [dict(row) for row in v.rows('exposure_state', name, at)] for name in reviews}
    if identifier:
        require(identifier in reviews, 'NOT_REGISTERED', f'该时刻无回访事件：{identifier}')
        reviews = {identifier: reviews[identifier]}
    selected = set(reviews)
    states = [row for row in v.rows('exposure_state', at=at) if row['review'] in selected]
    items = [{**item, 'revisions': len(v.rows('followup_item', item['id'], at))}
             for item in v.all('followup_item', at).values() if item['review'] in selected]
    clocks = [row for row in v.rows('clock', at=at) if row.get('review') in selected]
    trips = {line['trip']: row for name in selected
             for line in reviews[name]['lines']
             for row in v.rows('trip', line['trip'], at)[-1:]}
    current = [item for item in items if item['status'] in CURRENT_ITEM]
    retracted = [item for item in items if item['status'] == 'superseded']
    return {'reviews': reviews, 'published': states[-1] if states else None, 'retracted': retracted,
            'conclusions': states, 'revisions': revisions, 'items': items,
            'current_items': current, 'clocks': clocks,
            'lines': {name: reviews[name]['lines'] for name in selected}, 'trips': trips}
