"""Physical support transfers, crew responsibility and acceptance."""
from datetime import datetime, timedelta

from .config import inside, integer, rules, support_state, text
from .observe import baseline, evaluate, point_device
from .storage import Reject, require, time
from .traffic import receipt


BEARING_STEPS = ('lift', 'remove', 'install', 'unload', 'lower', 'release')
MAX_ACCEPTANCE_ROUNDS = 4
ROUND_SIGNING_MODE = 'all_qualified_rounds'


def open_order(v, p):
    r = rules(v, p['at'])
    device = r['devices'].get(p['device'])
    require(device is not None, 'NOT_REGISTERED', '维修设备未登记')
    require(not any(o['device'] == p['device'] and o['status'] != 'accepted'
                    for o in v.all('repair').values()), 'DEVICE_ORDER', '设备已有未结工单')
    steps = list(BEARING_STEPS if device['type'] == 'bearing' else ('service-joint',))
    order = v.new('repair', text(p['order']), p['at'], {
        'device': p['device'], 'type': device['type'], 'spans': device['spans'], 'seat': device.get('seat'),
        'crew': text(p['crew']), 'status': 'pending', 'required': steps, 'steps': [], 'workers': [p['crew']],
        'temporary': [], 'part': None, 'revision': 1, 'rule': r['id'],
    })
    return {'id': order['id'], 'after': order, 'evidence': [r['id']]}


def check_order(v, p):
    order = v.get('repair', p['order'])
    require(p['at'] >= order['at'], 'STALE_ACTION', '动作时刻早于工单最新记录')
    r = rules(v, p['at'])
    device = r['devices'].get(order['device'])
    require(device is not None and all(device.get(key) == order[key] for key in ('type', 'spans', 'seat')),
            'REPAIR_TOPOLOGY', '当前拓扑与工单安装位置或范围不符')
    return order, r, device


def crew(order, p):
    require(text(p['operator']) == order['crew'], 'CREW', '操作者不是当前责任工班', crew=order['crew'])


def save(v, order, at):
    order['revision'] += 1
    return v.put('repair', order['id'], at, order)


def accept_part(v, p):
    order, r, device = check_order(v, p)
    crew(order, p)
    part = text(p['part'])
    require(order['type'] == 'bearing' and order['status'] in ('pending', 'working', 'paused')
            and not any(s['action'] == 'install' for s in order['steps']), 'PART_STATE', '当前工单不可收件')
    require(all(text(p[key]) == device[key] for key in ('series', 'interface', 'generation')),
            'PART_MISMATCH', '替件系列、座位接口或配对代次不兼容', id=order['id'],
            evidence={'rule': r['id'], 'seat': device['seat']})
    item = v.get('part', part, required=False)
    require(item is None, 'PART_CLAIMED', '实物已被其他收件或安装记录占用')
    token = receipt(v, p, 'accept-part', 'repair')
    if order['part']:
        previous = v.get('part', order['part'])
        v.put('part', previous['id'], p['at'], {**previous, 'status': 'superseded'})
    v.new('part', part, p['at'], {**p, 'status': 'qualified', 'seat': device['seat'], 'device': order['device']})
    prior = order['part']
    order['part'] = part
    save(v, order, p['at'])
    return {'id': order['id'], 'before': prior, 'after': part, 'evidence': [token, r['id']]}


def impacted(r, order):
    return {lane for lane, spec in r['lanes'].items() if order['device'] in spec['devices']}


def physical_clock(v, order, at):
    for span in order['spans']:
        state = v.get('physical_clock', span, required=False)
        require(state is None or state['at'] <= at, 'STALE_SUPPORT', '动作会倒置已确认的桥跨物理状态', span=span)
        v.put('physical_clock', span, at, {'receipt': v.request})


def old_installation(v, order, at):
    return v.get('installation', order['device'], at, required=False) or {
        'part': f'original:{order["device"]}', 'seat': order['seat']}


def transfer(v, p, action, order, r):
    span = order['spans'][0]
    state = support_state(v, r, span)
    shares, occupied = dict(state['shares']), dict(state['occupied'])
    spec = r['spans'][span]['supports']
    if action == 'release':
        point = p['point']
        require(occupied.get(point) == order['id'] and shares[point] == 0,
                'RELEASE_PENDING', '仅本工单份额归零的临时支点可解除')
        del occupied[point]
    else:
        source, target = p['from'], p['to']
        amount = integer(p['amount'], 0 if action == 'lower' else 1)
        require(source in shares and target in shares and source != target,
                'SUPPORT_POINT', '转出和转入必须是同跨不同支点')
        if action == 'lift':
            require(spec[target]['temporary'], 'LIFT_POINT', '顶升须转入临时支点')
        elif action == 'unload':
            require(occupied.get(source) == order['id'], 'UNLOAD_POINT', '卸载须从本单临时支点转出')
        elif action == 'lower':
            unloading = next((s for s in reversed(order['steps']) if s['action'] == 'unload'), None)
            require(unloading and p['unload_receipt'] == unloading['receipt']
                    and unloading['at'] <= p['at'] and p['position'] == target
                    and target == order['seat'] and not spec[target]['temporary']
                    and (amount > 0 or shares[target] > 0),
                    'LOWER_WITNESS', '回落须引用卸载见证并确认实际座位')
        for point in (source, target):
            require(occupied.get(point) in (None, order['id']), 'SUPPORT_OCCUPIED', '临时支点属于其他工单')
        if action in ('unload', 'lower') and amount:
            lanes = {lane for lane, cfg in r['lanes'].items() if cfg['span'] == span
                     and {source, target} & set(cfg['supports'])}
            blocking = [trip['id'] for trip in v.all('trip').values()
                        if trip['status'] == 'in_bridge' and lanes & set(trip['route'])]
            require(not blocking, 'VEHICLE_ON_BRIDGE', '等待相关车辆完全离桥', evidence=blocking)
        require(shares[source] >= amount and shares[target] + amount <= spec[target]['capacity'],
                'SUPPORT_CAPACITY', '支点转出份额不足或转入额度不足', evidence=shares)
        for name, device in r['devices'].items():
            if device.get('seat') == target and device['spans'] == [span]:
                mounted = v.get('installation', name, required=False)
                require(mounted is None or mounted['part'] is not None,
                        'EMPTY_SEAT', '未装入实物的座位不能承托')
        shares[source] -= amount
        shares[target] += amount
        if spec[target]['temporary'] and amount:
            occupied[target] = order['id']
            if target not in order['temporary']:
                order['temporary'].append(target)
    require(sum(shares.values()) == r['spans'][span]['total'], 'SUPPORT_TOTAL', '桥跨份额不守恒')
    return v.put('support', span, p['at'], {'shares': shares, 'occupied': occupied, 'receipt': p['receipt']})


def step(v, p):
    order, r, device = check_order(v, p)
    crew(order, p)
    action, at = p['action'], p['at']
    before = order['status']
    done = {s['action'] for s in order['steps']}
    require(before in ('pending', 'working'), 'REPAIR_STATE', '当前状态不能继续工序')
    state = None
    if action == 'pause':
        require(before == 'working', 'REPAIR_STATE', '仅施工中可暂停')
        text(p['reason'])
        order['status'] = 'paused'
    elif action == 'begin':
        require(before == 'pending' and order['type'] == 'joint', 'REPAIR_STATE', '仅待开工的伸缩装置工单可单独登记开工')
        physical_clock(v, order, at)
        order['status'] = 'working'
    else:
        require(action in order['required'], 'REPAIR_STEP', '工单不适用此工序')
        physical_clock(v, order, at)
        index = order['required'].index(action)
        require(set(order['required'][:index]) <= done, 'STEP_ORDER', '前置物理工序尚未完成')
        require(not (done & set(order['required'][index + 1:])), 'STEP_ORDER', '已有后续回执')
        require(action not in done or action in ('lift', 'unload', 'lower', 'release'),
                'STEP_DONE', '该实物工序已确认')
        if action in ('lift', 'unload', 'lower', 'release'):
            state = transfer(v, p, action, order, r)
        elif action in ('remove', 'install'):
            span = order['spans'][0]
            shares = support_state(v, r, span)['shares']
            require(shares[order['seat']] == 0, 'SEAT_LOADED', '须先确认旧座位份额为零', evidence=shares)
            if action == 'remove':
                installed = old_installation(v, order, at)
                require(installed['part'] is not None and p['part'] == installed['part'], 'INSTALLED_PART', '拆除件与安装记录不符')
                if v.get('part', p['part'], required=False):
                    old = v.get('part', p['part'])
                    v.put('part', p['part'], at, {**old, 'status': 'removed'})
                v.put('installation', order['device'], at, {'part': None, 'removed': p['part'], 'receipt': p['receipt']})
            else:
                part = v.get('part', p['part'])
                require(part['status'] == 'qualified' and part['order'] == order['id']
                        and order['part'] == p['part'] and part['seat'] == device['seat']
                        and all(part[k] == device[k] for k in ('series', 'interface', 'generation')),
                        'PART_NOT_QUALIFIED', '替件未获得本工单当前座位资格')
                require(old_installation(v, order, at)['part'] is None, 'INSTALLED_PART', '座位已有实物')
                v.put('part', part['id'], at, {**part, 'status': 'installed'})
                v.put('installation', order['device'], at, {'part': part['id'], 'seat': order['seat'], 'receipt': p['receipt']})
        elif action == 'service-joint':
            require(sorted(p['spans']) == sorted(order['spans']), 'JOINT_SCOPE', '装置见证须覆盖全部关联桥跨')
            text(p['work'])
        order['status'] = 'working'
    token = receipt(v, p, action, 'repair')
    order['steps'].append({'action': action, 'receipt': token, 'at': at, 'operator': p['operator'], 'rule': r['id']})
    save(v, order, at)
    return {'id': order['id'], 'before': before, 'after': order['status'], 'evidence': [token, r['id']],
            'support': state, 'revision': order['revision']}


def snapshot(v, r, order, at=None):
    states = {span: support_state(v, r, span, at) for span in order['spans']}
    lanes = impacted(r, order)
    lanes.update(lane for lane, cfg in r['lanes'].items() if cfg['span'] in states
                 and set(cfg['supports']) & set(states[cfg['span']]['occupied']))
    traffic = [t for t in v.all('trip', at).values() if set(t['route']) & lanes]
    done = {s['action'] for s in order['steps']}
    return {'revision': order['revision'], 'support': states, 'lanes': sorted(lanes),
            'unfinished': [s for s in order['required'] if s not in done], 'qualified_part': order['part'],
            'reserved': [t['id'] for t in traffic if t['status'] == 'reserved' and (at is None or t['end'] > at)],
            'in_bridge': [t['id'] for t in traffic if t['status'] == 'in_bridge']}


def handover(v, p):
    order, r, _ = check_order(v, p)
    incoming = text(p['operator'])
    require(order['status'] == 'paused' and incoming != order['crew'], 'HANDOVER_STATE', '接班组只能签收已暂停的工单')
    observed = snapshot(v, r, order)
    require(p['snapshot'] == observed, 'HANDOVER_REVISION', '交接快照已变化，须重新查询签收', evidence=observed)
    token = receipt(v, p, 'handover', 'repair')
    old = order['crew']
    v.new('handover', token, p['at'], {**observed, 'order': order['id'], 'from': old, 'to': incoming})
    order['crew'] = incoming
    order['workers'].append(incoming)
    order['status'] = 'working'
    save(v, order, p['at'])
    return {'id': order['id'], 'before': {'crew': old, 'status': 'paused'},
            'after': {'crew': incoming, 'status': 'working'}, 'evidence': [token], 'snapshot': observed}


def physical_proof(v, order, at):
    done = [s for s in order['steps'] if s['action'] in order['required']]
    require(set(order['required']) <= {s['action'] for s in done}, 'INCOMPLETE_STEPS', '缺少必需实物动作回执')
    r = rules(v, at)
    for span in order['spans']:
        state = support_state(v, r, span, at)
        require(order['id'] not in state['occupied'].values(), 'TEMPORARY_OCCUPIED', '本工单临时支点尚未实际解除')
        if order['type'] == 'bearing':
            require(order['seat'] in state['shares'] and state['shares'][order['seat']] > 0,
                    'LOWER_PENDING', '目标座位尚未恢复承托')
            require(old_installation(v, order, at)['part'] == order['part'],
                    'INSTALLED_PART', '当前实物与本单安装回执不符')
    return {'rule': r['id'], 'interval': [r['start'], r['end']], 'steps': [s['receipt'] for s in done],
            'final_at': max(s['at'] for s in done)}


def acceptance_evidence(v, order, at, proof):
    """Decide the post-work observation for a whole latest measurement group."""
    decision = evaluate(v, at)
    device = decision['devices'].get(order['device'])
    require(device and device['status'] == 'within'
            and all(point['captured'] > proof['final_at'] for point in device['points']),
            'POST_WORK_OBSERVATION', '目标设备缺少实物动作完成后的可信观测', evidence=device)
    require(not (set(device['isolation']) - {order['id']}), 'OTHER_ISOLATION', '同设备仍有其他工单隔离')
    return decision, device


def verify_round(v, order, points, signed_at, final_at, check_at, fresh_after=None):
    """Check one complete measurement round against evidence known at check time.

    Ownership, baseline and temperature zone are resolved at each reading's own
    capture time; the post-work order and the reading age are judged at the
    original signing time, so a later investigation cannot refresh the clock.
    """
    require(isinstance(points, dict) and points, 'ROUND_FORMAT', '轮次须为测点到原始读数编号的映射')
    signed_rule = rules(v, signed_at)
    device = signed_rule['devices'].get(order['device'])
    require(device is not None and set(points) == set(device['points']),
            'ROUND_INCOMPLETE', '轮次须覆盖该设备的全部必需测点', required=device and device['points'])
    verified = {'points': {}, 'captured': {}, 'readings': [], 'work': {}, 'evidence': []}
    for point in device['points']:
        rid = points[point]
        require(isinstance(rid, str) and rid.strip(), 'ROUND_FORMAT', '读数编号须为非空字符串')
        row = v.get('reading', rid)
        require(row['point'] == point and row['device'] == order['device'], 'ROUND_SCOPE', '读数归属与测点拓扑不符',
                point=point, reading=rid)
        captured, temperature = row['at'], row['temperature']
        require(captured <= signed_at, 'ROUND_LATE', '签收后才采集的读数不能作为签收依据', reading=rid)
        require(captured > final_at, 'ROUND_BEFORE_WORK', '轮次须在最后一道必需实物动作之后采集', reading=rid)
        if fresh_after is not None:
            require(captured > fresh_after, 'ROUND_STALE', '解除须使用发现问题后重新采集的读数', reading=rid)
        try:
            captured_rule = rules(v, captured)
            name, spec = point_device(captured_rule, point)
        except Reject as error:
            raise Reject(**{**error.result, 'reading': rid})
        require(name == order['device'] and row['span'] in spec['spans'], 'ROUND_SCOPE',
                '读数归属与采集时刻的测点拓扑不符', reading=rid)
        try:
            applied = baseline(v, point, captured, temperature)
        except Reject as error:
            raise Reject(**{**error.result, 'reading': rid})
        zone = next((z for z in captured_rule['zones'] if inside(z[0], z[1], temperature)), None)
        require(zone is not None, 'NO_TEMPERATURE_ZONE', '轮次读数温度未落入核准温区', reading=rid)
        value = row['raw'] - applied['offset']
        require(zone[2] <= value <= zone[3], 'WORK_EXCEEDED', '轮次证据的工作刻度超出余量',
                reading=rid, work=value, work_range=zone[2:])
        expiry = time((datetime.fromisoformat(captured)
                       + timedelta(seconds=captured_rule['max_age'])).isoformat())
        require(signed_at < expiry, 'READING_EXPIRED', '轮次读数在签收时已超过有效期', reading=rid)
        rows = [x for x in v.rows('reading', at=check_at) if x['point'] == point and x['at'] == captured]
        if len({(x['temperature'], x['raw']) for x in rows}) > 1:
            flags = v.get('validity', point, check_at, required=False)
            selected = next((x for x in rows if flags and flags['valid'] and x['id'] == flags.get('reading')
                             and flags['seq'] >= max(y['seq'] for y in rows)), None)
            require(selected is not None, 'READING_CONFLICT', '同刻异值未提供选读见证',
                    reading=rid, conflicting=sorted(x['id'] for x in rows))
            require(selected['id'] == rid, 'READING_CONFLICT', '签收用的是另一份同刻读数',
                    reading=rid, selected=selected['id'])
        flags = v.get('validity', point, check_at, required=False)
        require(not (flags and not flags['valid'] and flags['seq'] >= row['seq']),
                'POINT_REVOKED', '测点在该轮证据之后被撤销', reading=rid)
        verified['points'][point] = rid
        verified['captured'][point] = captured
        verified['readings'].append(rid)
        verified['work'][point] = value
        verified['evidence'].extend([rid, applied['id']])
    return verified


def sign_rounds(v, order, candidates, signed_at, final_at, check_at=None, fresh_after=None, strict=False):
    require(isinstance(candidates, list) and 0 < len(candidates) <= MAX_ACCEPTANCE_ROUNDS,
            'ROUND_COUNT', f'候选轮次须为 1 至 {MAX_ACCEPTANCE_ROUNDS} 份')
    signed, rejected = [], []
    for index, candidate in enumerate(candidates):
        label = candidate.get('round') if isinstance(candidate, dict) else None
        label = label if isinstance(label, str) and label.strip() else str(index + 1)
        try:
            verified = verify_round(v, order, candidate.get('points') if isinstance(candidate, dict) else None,
                                    signed_at, final_at, check_at or signed_at, fresh_after)
        except Reject as error:
            if strict:
                raise
            rejected.append({'round': label, **error.result})
            continue
        signed.append({'round': label, **verified})
    require(signed, 'ROUND_INVALID', '没有一份轮次可作为签收依据', rejected=rejected)
    return signed, rejected


def finish(v, p, action):
    order, _, _ = check_order(v, p)
    before = order['status']
    if action == 'submit':
        crew(order, p)
        require(not order.get('invalidated'), 'RELEASE_REQUIRED', '签收证据已失效，须由独立复核员重新核验解除')
        require(before in ('working', 'needs_review'), 'REPAIR_STATE', '当前工单不可形成待验收结论')
        status = 'awaiting_acceptance'
    else:
        require(before == 'awaiting_acceptance', 'REPAIR_STATE', '缺少有效的待验收结论')
        require(text(p['operator']) not in order['workers'], 'REVIEWER', '复核员须独立于施工责任工班')
        status = 'accepted'
    proof = physical_proof(v, order, p['at'])
    signed, rejected = None, []
    if action == 'submit':
        decision, device = acceptance_evidence(v, order, p['at'], proof)
        proof.update(interval=decision['interval'], observations=device['points'])
    elif p.get('rounds') is None:
        # Existing accept calls keep the current entry: the whole measurement
        # group adopted at signing time is the sole signed basis.
        decision, device = acceptance_evidence(v, order, p['at'], proof)
        proof.update(interval=decision['interval'], observations=device['points'])
        selected = {point['point']: point['reading'] for point in device['points']}
        signed, rejected = sign_rounds(v, order, [{'round': 'whole-group', 'points': selected}],
                                       p['at'], proof['final_at'], check_at=p['at'])
    else:
        require(not (set(evaluate(v, p['at'])['devices'][order['device']]['isolation']) - {order['id']}),
                'OTHER_ISOLATION', '同设备仍有其他工单隔离')
        signed, rejected = sign_rounds(v, order, p['rounds'], p['at'], proof['final_at'], check_at=p['at'])
    token = receipt(v, p, action, 'repair')
    record = {'order': order['id'], 'status': status, 'evidence': proof, 'prior': order.get('conclusion')}
    if signed:
        record.update(signed_rounds=signed, rejected_rounds=rejected,
                      acceptance_mode=ROUND_SIGNING_MODE, signed_at=p['at'])
        proof = {**proof, 'signed_rounds': signed, 'acceptance_mode': ROUND_SIGNING_MODE}
        order.update(acceptance_rounds=signed, acceptance_mode=ROUND_SIGNING_MODE, signed_at=p['at'],
                     rejected_rounds=rejected)
    v.new('acceptance', token, p['at'], record)
    order.update(status=status, conclusion=token)
    save(v, order, p['at'])
    return {'id': order['id'], 'before': before, 'after': status, 'receipt': token, 'evidence': proof,
            'acceptance_mode': order.get('acceptance_mode'), 'signed_rounds': signed or []}


def release(v, p):
    order, _, device = check_order(v, p)
    before = order['status']
    require(before == 'needs_review' and order.get('invalidated'), 'RELEASE_REQUIRED',
            '当前工单没有可解除的签收证据失效')
    require(isinstance(p.get('invalidated'), str) and p['invalidated'] == order['conclusion'],
            'STALE_INVALIDATION', '须明确引用当前失效记录，旧记录或缺失引用不能解除')
    record = v.get('acceptance', p['invalidated'])
    require(record['order'] == order['id'] and record['status'] == 'invalidated',
            'STALE_INVALIDATION', '引用记录不是本工单当前的签收证据失效')
    require(text(p['operator']) not in order['workers'], 'REVIEWER', '解除须由施工责任工班之外的独立复核员签认')
    proof = physical_proof(v, order, p['at'])
    signed, _ = sign_rounds(v, order, p.get('rounds'), p['at'], proof['final_at'], check_at=p['at'],
                            fresh_after=record['at'], strict=True)
    token = receipt(v, p, 'release', 'repair')
    v.new('acceptance', token, p['at'], {'order': order['id'], 'status': 'accepted', 'prior': p['invalidated'],
                                        'released_from': p['invalidated'], 'evidence': proof,
                                        'signed_rounds': signed, 'acceptance_mode': ROUND_SIGNING_MODE,
                                        'signed_at': p['at'], 'trigger': record.get('failures')})
    order.update(status='accepted', conclusion=token, acceptance_rounds=signed,
                 acceptance_mode=ROUND_SIGNING_MODE, signed_at=p['at'], invalidated=None)
    save(v, order, p['at'])
    return {'id': order['id'], 'before': before, 'after': 'accepted', 'receipt': token,
            'evidence': proof, 'released_from': p['invalidated'], 'signed_rounds': signed}


def final_action_at(order):
    return max(s['at'] for s in order['steps'] if s['action'] in order['required'])


def invalidate(v, order, effective, failures):
    token = f'{v.seq}:{order["id"]}:invalidated'
    v.new('acceptance', token, effective, {'order': order['id'], 'status': 'invalidated',
                                          'prior': order['conclusion'], 'signed_at': order.get('signed_at'),
                                          'signed_rounds': order.get('acceptance_rounds', []),
                                          'failures': failures, 'evidence': [f.get('reading') for f in failures
                                                                             if f.get('reading')]})
    order.update(status='needs_review', conclusion=token, invalidated=token)
    save(v, order, effective)


def recheck(v, order, at):
    """Re-examine the rounds actually covered by the signature with today's facts.

    Multi-round signing keeps an independent basis: only when no signed round
    survives does the acceptance lose all support.
    """
    signed_at = order.get('signed_at')
    if not order.get('acceptance_rounds') or not signed_at:
        return []
    final_at = final_action_at(order)
    failures, valid = [], 0
    for signed in order['acceptance_rounds']:
        try:
            verify_round(v, order, signed['points'], signed_at, final_at, check_at=at)
        except Reject as error:
            failures.append({'round': signed.get('round'), **error.result})
        else:
            valid += 1
    return failures if valid == 0 else []


def round_report(v, order, at):
    signed_at = order.get('signed_at')
    if not order.get('acceptance_rounds') or not signed_at:
        return []
    final_at = final_action_at(order)
    report = []
    for signed in order['acceptance_rounds']:
        entry = {'round': signed.get('round'), 'points': signed['points'], 'captured': signed.get('captured')}
        try:
            verify_round(v, order, signed['points'], signed_at, final_at, check_at=at)
        except Reject as error:
            report.append({**entry, 'status': 'invalid', **error.result})
        else:
            report.append({**entry, 'status': 'available'})
    return report


def refresh(v, at, devices):
    for order in v.all('repair').values():
        if order['device'] not in devices:
            continue
        effective = max(at, order['at'])
        if order['status'] == 'awaiting_acceptance':
            try:
                acceptance_evidence(v, order, effective, physical_proof(v, order, effective))
            except Reject as error:
                token = f'{v.seq}:{order["id"]}:withdrawn'
                v.new('acceptance', token, effective, {'order': order['id'], 'status': 'withdrawn',
                                                      'prior': order['conclusion'], 'evidence': error.result})
                order.update(status='needs_review', conclusion=token)
                save(v, order, effective)
        elif order['status'] == 'accepted':
            failures = recheck(v, order, at)
            if failures:
                invalidate(v, order, effective, failures)
