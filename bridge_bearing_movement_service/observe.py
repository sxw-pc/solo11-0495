"""Raw measurements, baseline lineage and lane decisions."""
from datetime import datetime, timedelta

from .config import inside, integer, overlaps, rules, support_state, text
from .storage import Reject, require, time


def point_device(r, point):
    for name, device in r['devices'].items():
        if point in device['points']:
            return name, device
    raise Reject('UNKNOWN_POINT', f'未登记测点：{point}')


def baseline(v, point, captured, temperature):
    matching = [b for b in v.all('baseline', captured).values()
                if b['point'] == point and inside(b['start'], b['end'], captured)
                and inside(b['low'], b['high'], temperature)]
    replaced = {b['replaces'] for b in matching if b['replaces']}
    leaves = [b for b in matching if b['id'] not in replaced]
    require(len(leaves) == 1, 'BASELINE_UNKNOWN', f'测点 {point} 缺少唯一适用基准')
    return leaves[0]


def add_baseline(v, p, correction=False):
    point_device(rules(v, p['start']), p['point'])
    name = text(p['version'])
    low, high = integer(p['low']), integer(p['high'])
    integer(p['offset'])
    require(p['start'] < p['end'] and low < high, 'BASELINE_RANGE', '基准作用域为空')
    parent = text(p['replaces']) if correction else None
    existing = v.all('baseline')
    if correction:
        previous = v.get('baseline', parent)
        require(previous['point'] == p['point'] and previous['start'] <= p['start'] < p['end'] <= previous['end']
                and previous['low'] <= low < high <= previous['high'],
                'BASELINE_SCOPE', '更正须属于前版的测点和作用域')
        text(p['reason'])
        text(p['witness'])
    for b in existing.values():
        if b['point'] == p['point'] and b['replaces'] == parent:
            require(not (overlaps(p['start'], p['end'], b['start'], b['end'])
                         and overlaps(low, high, b['low'], b['high'])),
                    'BASELINE_BRANCH', '同一作用域存在重叠的基准分支', evidence=[b['id']])
    new = v.new('baseline', name, p['start'], {**p, 'replaces': parent})
    return {'id': name, 'before': parent, 'after': new, 'evidence': [name]}


def record(v, p):
    captured = p['captured']
    require(captured <= p['at'], 'FUTURE_READING', '采集时刻晚于登记业务时刻')
    r = rules(v, captured)
    name, device = point_device(r, p['point'])
    require(name == p['device'] and p['span'] in device['spans'], 'POINT_SCOPE', '读数归属与测点拓扑不符')
    integer(p['raw'])
    temperature = integer(p['temperature'])
    applied = v.get('baseline', p['baseline'])
    require(applied['point'] == p['point'] and inside(applied['start'], applied['end'], captured)
            and inside(applied['low'], applied['high'], temperature),
            'BASELINE_SCOPE', '采集基准与读数作用域不符')
    text(p['source'])
    row = v.new('reading', text(p['reading']), captured, {**p, 'recorded_at': p['at'], 'rule': r['id']})
    return {'id': row['id'], 'after': row, 'evidence': [row['id'], applied['id']]}


def validity(v, p):
    point_device(rules(v, p['at']), p['point'])
    text(p['reason'])
    text(p['witness'])
    if type(p['valid']) is not bool:
        raise ValueError('valid 必须为布尔值')
    selected = p.get('reading')
    if selected is not None:
        reading = v.get('reading', selected, p['at'])
        require(p['valid'] and reading['point'] == p['point'], 'POINT_SCOPE', '补证读数必须属于当前测点')
    prior = v.get('validity', p['point'], p['at'], required=False)
    item = v.put('validity', p['point'], p['at'], {**p, 'receipt': v.request})
    return {'id': p['point'], 'before': prior, 'after': item, 'evidence': [v.request]}


def point_condition(v, r, point, at, readings, flags_at=None):
    result = {'point': point, 'status': 'insufficient', 'evidence': [], 'rule': r['id']}
    flags = v.get('validity', point, at if flags_at is None else flags_at, required=False)
    candidates = readings.get(point, [])
    if candidates:
        latest = candidates[-1]['at']
        latest_rows = [row for row in candidates if row['at'] == latest]
        result.update(captured=latest, evidence=[row['id'] for row in latest_rows])
    if flags:
        result['evidence'].append(flags['receipt'])
        if not flags['valid']:
            return {**result, 'reason': 'POINT_REVOKED'}
    if not candidates:
        return {**result, 'reason': 'NO_READING'}
    row = latest_rows[-1]
    if len({(m['temperature'], m['raw']) for m in latest_rows}) > 1:
        selected = next((m for m in latest_rows if flags and m['id'] == flags.get('reading')
                         and flags['seq'] >= max(x['seq'] for x in latest_rows)), None)
        if selected is None:
            return {**result, 'reason': 'READING_CONFLICT'}
        row = selected
    expiry = time((datetime.fromisoformat(row['at']) + timedelta(seconds=r['max_age'])).isoformat())
    result.update(reading=row['id'], raw=row['raw'], temperature=row['temperature'],
                  applied_baseline=row['baseline'], valid_until=expiry)
    if at >= expiry:
        return {**result, 'reason': 'READING_EXPIRED'}
    zone = next((z for z in r['zones'] if inside(z[0], z[1], row['temperature'])), None)
    if zone is None:
        return {**result, 'reason': 'NO_TEMPERATURE_ZONE'}
    try:
        b = baseline(v, point, row['at'], row['temperature'])
    except Reject as error:
        return {**result, 'reason': error.result['code']}
    value = row['raw'] - b['offset']
    result['evidence'].append(b['id'])
    return {**result, 'baseline': b['id'], 'baseline_interval': [b['start'], b['end']],
            'temperature_zone': zone[:2], 'work_range': zone[2:], 'work': value,
            'status': 'within' if zone[2] <= value <= zone[3] else 'exceeded'}


def evaluate(v, at):
    try:
        r = rules(v, at)
    except Reject:
        return {'at': at, 'rule': None, 'devices': {}, 'lanes': {}, 'reasons': ['RULE_UNKNOWN']}
    readings = {}
    for row in v.rows('reading', at=at):
        readings.setdefault(row['point'], []).append(row)
    active = {'working', 'paused', 'needs_review'}
    orders = v.all('repair', at).values()
    devices = {}
    for name, spec in r['devices'].items():
        points = [point_condition(v, r, p, at, readings) for p in spec['points']]
        statuses = {p['status'] for p in points}
        status = next(s for s in ('exceeded', 'insufficient', 'within') if s in statuses)
        devices[name] = {'status': status, 'points': points, 'spans': spec['spans'],
                         'isolation': [o['id'] for o in orders if o['device'] == name and o['status'] in active]}
    lanes = {}
    for name, spec in r['lanes'].items():
        evidence, reasons = [], []
        blocked = False
        for device in spec['devices']:
            d = devices[device]
            for point in d['points']:
                evidence.extend(point['evidence'])
                if point['status'] != 'within':
                    reasons.append({'device': device, 'point': point['point'],
                                    'reason': point.get('reason', 'WORK_EXCEEDED')})
            blocked |= d['status'] == 'exceeded' or bool(d['isolation'])
            for order in d['isolation']:
                reasons.append({'device': device, 'order': order, 'reason': 'REPAIR_ISOLATION'})
                evidence.append(order)
        amount = spec['total']
        try:
            state = support_state(v, r, spec['span'], at)
            for point in spec['supports']:
                bands = r['spans'][spec['span']]['supports'][point]['traffic']
                amount = min(amount, [limit for threshold, limit in bands if threshold <= state['shares'][point]][-1])
            if 'receipt' in state:
                evidence.append(state['receipt'])
        except Reject as error:
            reasons.append({'reason': error.result['code']})
        status = 'blocked' if blocked else 'unknown' if reasons else 'eligible'
        lanes[name] = {'status': status, 'capacity': amount if status == 'eligible' else None,
                       'groups': spec['groups'], 'directions': spec['directions'], 'span': spec['span'],
                       'points': points, 'reasons': reasons, 'evidence': sorted(set(evidence))}
    return {'at': at, 'rule': r['id'], 'interval': [r['start'], r['end']], 'devices': devices, 'lanes': lanes}


def lane_conditions(v, at, lanes, flags_at=None):
    """Evaluate only the devices the selected lanes depend on.

    ``flags_at`` lets a caller pin the recency of validity evidence, so a
    review of an earlier instant still honours the flags on record now.
    """
    try:
        r = rules(v, at)
    except Reject:
        return {lane: {'status': 'unknown', 'reasons': [{'reason': 'RULE_UNKNOWN'}], 'evidence': []}
                for lane in lanes}
    readings = {}
    for row in v.rows('reading', at=at):
        readings.setdefault(row['point'], []).append(row)
    active = {'working', 'paused', 'needs_review'}
    orders = v.all('repair', at).values()
    selected = {}
    for lane in lanes:
        spec = r['lanes'].get(lane)
        if spec is None:
            selected[lane] = {'status': 'unknown', 'reasons': [{'reason': 'RULE_OR_LANE_UNKNOWN'}],
                              'evidence': []}
            continue
        evidence, reasons, points, blocked = [], [], [], False
        for device in spec['devices']:
            d = r['devices'][device]
            isolation = [o['id'] for o in orders if o['device'] == device and o['status'] in active]
            for point in d['points']:
                info = point_condition(v, r, point, at, readings, flags_at)
                evidence.extend(info['evidence'])
                points.append(info)
                if info['status'] != 'within':
                    reasons.append({'device': device, 'point': point,
                                    'reason': info.get('reason', 'WORK_EXCEEDED')})
                blocked |= info['status'] == 'exceeded'
            blocked |= bool(isolation)
            for order in isolation:
                reasons.append({'device': device, 'order': order, 'reason': 'REPAIR_ISOLATION'})
                evidence.append(order)
        amount = spec['total']
        try:
            state = support_state(v, r, spec['span'], at)
            for point in spec['supports']:
                bands = r['spans'][spec['span']]['supports'][point]['traffic']
                amount = min(amount, [limit for threshold, limit in bands
                                      if threshold <= state['shares'][point]][-1])
            if 'receipt' in state:
                evidence.append(state['receipt'])
        except Reject as error:
            reasons.append({'reason': error.result['code']})
        status = 'blocked' if blocked else 'unknown' if reasons else 'eligible'
        selected[lane] = {'status': status, 'capacity': amount if status == 'eligible' else None,
                          'groups': spec['groups'], 'directions': spec['directions'], 'span': spec['span'],
                          'points': points, 'reasons': reasons, 'evidence': sorted(set(evidence))}
    return selected


def publish(v, at):
    decision = evaluate(v, at)
    v.put('assessment', v.request, at, {'decision': decision})
    return decision
