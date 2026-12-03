"""Immutable topology and synthetic rule packages."""
from .storage import InputError, Reject, require, time


def integer(value, minimum=None):
    if type(value) is not int or (minimum is not None and value < minimum):
        raise InputError(f'需要整数，最小值为 {minimum}：{value}')
    return value


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise InputError('需要非空字符串')
    return value


def inside(start, end, point):
    return start <= point < end


def overlaps(a, b, c, d):
    return a < d and c < b


def validate(p):
    text(p['bridge'])
    if p['start'] >= p['end'] or not p['spans'] or not p['zones']:
        raise InputError('版本区间、桥跨或温区为空')
    integer(p['max_age'], 1)
    for i, zone in enumerate(p['zones']):
        lo, hi, low, high = map(integer, zone)
        if lo >= hi or low > high or any(overlaps(lo, hi, z[0], z[1]) for z in p['zones'][:i]):
            raise InputError('温区重叠或区间无效')
    for span, spec in p['spans'].items():
        text(span)
        total = integer(spec['total'], 1)
        if sum(integer(s['initial'], 0) for s in spec['supports'].values()) != total:
            raise InputError('初始份额与桥跨总量不符')
        for point, support in spec['supports'].items():
            text(point)
            if (type(support['temporary']) is not bool or
                    support['initial'] > integer(support['capacity'], 0) or
                    (support['temporary'] and support['initial'])):
                raise InputError('初始支点额度无效')
            bands = support['traffic']
            thresholds = [integer(b[0], 0) for b in bands]
            if not thresholds or thresholds[0] != 0 or thresholds != sorted(set(thresholds)):
                raise InputError('支点通行额度分档必须从零开始递增')
            for threshold, limit in bands:
                if threshold > support['capacity']:
                    raise InputError('支点分档超过支承额度')
                integer(limit, 0)
    order = p['span_order']
    if len(order) != len(p['spans']) or set(order) != set(p['spans']):
        raise InputError('桥跨顺序须覆盖全部桥跨')
    points = set()
    seats = set()
    for name, device in p['devices'].items():
        text(name)
        spans = device['spans']
        if not spans or not set(spans) <= p['spans'].keys() or not device['points']:
            raise InputError('设备缺少桥跨或必需测点')
        if device['type'] == 'bearing':
            if len(spans) != 1 or device['seat'] not in p['spans'][spans[0]]['supports']:
                raise InputError('支座须绑定单跨支点')
            place = (spans[0], device['seat'])
            if place in seats or p['spans'][spans[0]]['supports'][device['seat']]['temporary']:
                raise InputError('支座安装位置须为唯一永久支点')
            seats.add(place)
            for key in ('series', 'interface', 'generation'):
                text(device[key])
        elif (device['type'] != 'joint' or len(spans) > 2 or len(set(spans)) != len(spans)
              or (len(spans) == 2 and abs(order.index(spans[0]) - order.index(spans[1])) != 1)):
            raise InputError('伸缩装置须位于相邻桥跨')
        for point in device['points']:
            if text(point) in points:
                raise InputError('测点只能绑定一个设备')
            points.add(point)
    for lane, spec in p['lanes'].items():
        text(lane)
        if (spec['span'] not in p['spans'] or not spec['directions'] or not spec['devices']
                or not spec['supports'] or not set(spec['supports']) <= p['spans'][spec['span']]['supports'].keys()
                or any(d not in p['devices'] or spec['span'] not in p['devices'][d]['spans']
                       for d in spec['devices'])):
            raise InputError('车道依赖与所属桥跨不一致')
        integer(spec['total'], 0)
        if not spec['groups']:
            raise InputError('车道缺少轴组分类')
        for key, limit in spec['groups'].items():
            text(key)
            integer(limit, 0)
        for direction in spec['directions']:
            if direction not in ('forward', 'reverse'):
                raise InputError('方向须为 forward 或 reverse')


def register(v, p):
    validate(p)
    other = list(v.all('rules').values())
    require(all(r['bridge'] == p['bridge'] for r in other), 'BRIDGE_SCOPE', '首版仅支持单桥')
    require(not any(overlaps(p['start'], p['end'], r['start'], r['end']) for r in other),
            'RULE_OVERLAP', '规则版本有效期重叠')
    v.new('rules', text(p['version']), p['start'], p)
    return {'id': p['version'], 'after': 'registered'}


def rules(v, at):
    applicable = [r for r in v.all('rules', at).values() if inside(r['start'], r['end'], at)]
    require(len(applicable) == 1, 'RULE_UNKNOWN', '该业务时刻缺少核准的规则版本', at=at)
    return applicable[0]


def support_state(v, r, span, at=None):
    spec = r['spans'][span]
    state = v.get('support', span, at, required=False)
    if state:
        shares = {point: state['shares'].get(point, 0) for point in spec['supports']}
        require(sum(shares.values()) == sum(state['shares'].values()) == spec['total']
                and all(point in spec['supports'] and spec['supports'][point]['temporary']
                        for point in state['occupied'])
                and all(amount <= spec['supports'][point]['capacity'] for point, amount in shares.items()),
                'SUPPORT_VERSION', '本规则版本未覆盖已确认的实际支承')
        return {**state, 'shares': shares}
    return {'shares': {key: s['initial'] for key, s in spec['supports'].items()}, 'occupied': {}}


# 首版换版仅允许调整支点容量与通行分档、车道总额和轴组限额；
# 支点身份、设备归属、路线拓扑和测量规则必须原样沿用。
_FIXED_SUPPORT_FIELDS = ('initial', 'temporary')


def _require_identical(label, old, new):
    require(old == new, 'RULE_STRUCTURE', '换版不得改动支点身份、设备归属、路线拓扑或测量规则',
            field=label, old=old, new=new)


def compatible_structure(old, new):
    require(old['bridge'] == new['bridge'], 'RULE_STRUCTURE', '换版不得改变桥标识',
            field='bridge', old=old['bridge'], new=new['bridge'])
    _require_identical('span_order', old['span_order'], new['span_order'])
    _require_identical('zones', old['zones'], new['zones'])
    _require_identical('max_age', old['max_age'], new['max_age'])
    _require_identical('spans.keys', sorted(old['spans']), sorted(new['spans']))
    for span in old['span_order']:
        old_spec, new_spec = old['spans'][span], new['spans'][span]
        _require_identical(f'spans.{span}.total', old_spec['total'], new_spec['total'])
        _require_identical(f'spans.{span}.supports.keys',
                           sorted(old_spec['supports']), sorted(new_spec['supports']))
        for point, old_point in old_spec['supports'].items():
            new_point = new_spec['supports'][point]
            for field in _FIXED_SUPPORT_FIELDS:
                _require_identical(f'spans.{span}.supports.{point}.{field}',
                                   old_point[field], new_point[field])
    _require_identical('devices', old['devices'], new['devices'])
    _require_identical('lanes.keys', sorted(old['lanes']), sorted(new['lanes']))
    for lane, old_lane in old['lanes'].items():
        new_lane = new['lanes'][lane]
        for field in ('span', 'devices', 'supports', 'directions'):
            _require_identical(f'lanes.{lane}.{field}', old_lane[field], new_lane[field])


def replace_rule(v, p):
    """正式换版：在当前版本区间尾部由继任版本接续，区间交接精确到生效时刻。"""
    from . import traffic
    at = time(p['at'])
    window_start, window_end = time(p['window_start']), time(p['window_end'])
    require(window_start <= at < window_end, 'AUTH_WINDOW',
            '本次业务时刻不在授权换版时间范围内（左闭右开）',
            at=at, window=[window_start, window_end])
    old = rules(v, at)
    require(text(p['current_version']) == old['version'], 'RULE_CURRENT',
            '申请接替的当前版本与该时刻有效版本不符',
            current=old['version'], requested=p.get('current_version'))
    require('replaced_by' not in old, 'RULE_ALREADY_REPLACED',
            '当前版本已在后续时刻被接替，已登记的业务动作不能倒签换版', at=at)
    candidate = p['successor']
    if not isinstance(candidate, dict):
        raise InputError('successor 必须是完整规则版本对象')
    new = {**candidate, 'start': time(candidate['start']), 'end': time(candidate['end'])}
    validate(new)
    require(new['start'] == at, 'REPLACE_EFFECTIVE_AT',
            '继任版本起点必须等于本次换版业务时刻，区间交接精确到生效时刻',
            effective=new['start'], at=at)
    require(text(new['version']) != old['version'], 'RULE_VERSION', '继任版本号不得与当前版本相同')
    require(v.get('rules', new['version'], required=False) is None, 'DUPLICATE',
            f'规则版本编号已使用：{new["version"]}')
    require(new['bridge'] == old['bridge'], 'BRIDGE_SCOPE', '首版仅支持单桥')
    require(not any(r['id'] != old['version'] and overlaps(at, new['end'], r['start'], r['end'])
                    for r in v.all('rules').values()),
            'RULE_OVERLAP', '继任区间与其他已登记规则版本重叠')
    compatible_structure(old, new)
    # 换版前先用实际支承（含维修临时支点占用）核新版容量；不兼容则整单退回，旧版继续有效。
    for span in old['span_order']:
        support_state(v, new, span, at)
    v.put('rules', old['version'], old['start'], {**old, 'end': at, 'replaced_by': new['version']})
    v.new('rules', new['version'], at, {**new, 'replaces': old['version']})
    # 桥上车辆：每条尚未清空的车道都必须在新版下容纳其方向、各轴组与总需求，否则硬挡换版。
    blocked = traffic.in_bridge_replacement_check(v, at)
    require(not blocked, 'REPLACE_OCCUPANCY', '桥上车辆在继任规则下失去通行资格，须先实际清段',
            blocked=blocked)
    failures = traffic.reserved_replacement_failures(v, at)
    affected = [{'trip': trip['id'], 'window': [trip['start'], trip['end']], 'reason': proof}
                for trip, proof in failures]
    if failures:
        suggested = max(trip['end'] for trip, _ in failures)
        # 固定取舍：授权内可以等全部受影响预约走完则延期，避免撤回已通知司机的承诺。
        if at < suggested < window_end:
            raise Reject('REPLACE_DEFERRED', '存在已通知司机的预约，授权内可等待其走完后再换版',
                         rule=old['version'], successor=new['version'], effective_at=at,
                         affected_promises=affected, suggested_at=suggested,
                         window=[window_start, window_end],
                         reason='授权窗口内存在可等待的受影响承诺，按固定取舍保留原承诺并延期换版')
        for trip, proof in failures:
            v.put('trip', trip['id'], at, {**trip, 'status': 'needs_reschedule'})
            traffic.disposition(v, trip, at, 'withdrawn', proof)
    return {'id': new['version'], 'before': old['version'], 'after': 'effective',
            'rule': new['version'], 'previous_rule': old['version'], 'effective_at': at,
            'interval': [at, new['end']], 'affected_promises': affected,
            'reason': '授权内无法等待受影响承诺走完，立即启用继任规则并撤回失去资格的预约'
            if failures else '桥上无车且无受影响承诺，立即启用继任规则'}
