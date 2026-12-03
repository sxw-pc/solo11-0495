"""Command dispatch and atomic cross-subsystem consequences."""
from . import config, followup, observe, repair, traffic
from .storage import InputError, Reject


COMMANDS = {
    'configure': '登记不可变拓扑及规则版本',
    'observe baseline': '登记初始基准',
    'observe correct-baseline': '追加有见证的基准更正',
    'observe record': '登记原始读数',
    'observe validity': '撤销测点信任或明确补证',
    'observe assess': '发布设备和车道条件',
    'repair open': '建立维修工单',
    'repair accept-part': '核对并登记替件',
    'repair step': '登记已见证的实物动作或暂停',
    'repair handover': '接班组签收实际交接快照',
    'repair submit': '形成待验收结论',
    'repair accept': '独立复核并签收',
    'traffic reserve': '登记车辆并提交全路线预约',
    'traffic review': '协调员重新复核窗口',
    'traffic enter': '登记驶入见证',
    'traffic clear-segment': '按序登记车道清空见证',
    'traffic exit': '登记完全离桥见证',
    'traffic cancel': '取消尚未驶入的预约',
    'followup review': '登记超限事件待核录像与对时证据',
    'followup clock': '补录可靠的对时记录',
    'followup claim': '领取当前回访事项',
    'followup close': '办结已领取的回访事项',
}


def mutate(store, request, command, payload):
    if command not in COMMANDS or not isinstance(payload, dict):
        raise InputError('命令必须使用已登记的操作和 JSON 对象')
    def handle(v, p):
        domain = command.split()[0]
        key, kind = {'configure': ('version', 'rules'), 'observe': ('reading', 'reading'),
                     'repair': ('order', 'repair'), 'traffic': ('trip', 'trip'),
                     'followup': ('review', None)}.get(domain, (None, None))
        identifier = p.get(key)
        existing = v.get(kind, identifier, required=False) if isinstance(identifier, str) else None
        try:
            return dispatch(v, command, p)
        except Reject as error:
            if identifier is not None:
                error.result.setdefault('id', identifier)
            if existing and 'status' in existing:
                error.result.setdefault('before', existing['status'])
                error.result.setdefault('after', existing['status'])
            raise

    return store.command(request, command, payload, handle)


def dispatch(v, command, p):
    if command == 'configure':
        return config.register(v, p)
    at = p['at']
    domain, action = command.split()
    if domain == 'followup':
        if action == 'review':
            return followup.register(v, p)
        if action == 'clock':
            return followup.clock(v, p)
        return followup.claim(v, p) if action == 'claim' else followup.close(v, p)
    if domain == 'traffic':
        return traffic.reserve(v, p) if action == 'reserve' else traffic.act(v, p, action)
    if action == 'assess':
        decision = observe.publish(v, at)
        return {'after': decision, 'evidence': {k: lane['evidence'] for k, lane in decision['lanes'].items()}}
    devices = set()
    support_span = None
    changed_supports = set()
    if domain == 'observe':
        if action in ('baseline', 'correct-baseline'):
            result = observe.add_baseline(v, p, action == 'correct-baseline')
        elif action == 'validity':
            result = observe.validity(v, p)
        else:
            result = observe.record(v, p)
        for version in v.all('rules').values():
            devices.update(name for name, dev in version['devices'].items() if p['point'] in dev['points'])
    else:
        if action == 'open':
            return repair.open_order(v, p)
        if action == 'accept-part':
            return repair.accept_part(v, p)
        if action == 'handover':
            return repair.handover(v, p)
        if action == 'step':
            result = repair.step(v, p)
            if result['support'] is not None:
                support_span = v.get('repair', p['order'])['spans'][0]
                changed_supports = {p.get('from'), p.get('to'), p.get('point')}
                version = config.rules(v, at)
                devices.update(name for name, d in version['devices'].items()
                               if support_span in d['spans'] and d.get('seat') in changed_supports)
        else:
            result = repair.finish(v, p, action)
        devices.add(v.get('repair', p['order'])['device'])
    lane_names = {name for version in v.all('rules').values() for name, lane in version['lanes'].items()
                  if set(lane['devices']) & devices or (lane['span'] == support_span
                                                       and set(lane['supports']) & changed_supports)}
    repair.refresh(v, at, devices)
    traffic.refresh(v, at, lane_names)
    effective = max([at] + [row['at'] for kind in ('reading', 'validity', 'trip', 'repair', 'support') for row in v.rows(kind)])
    decision = observe.publish(v, effective)
    followups = followup.refresh(v, effective)
    output = {'decision_id': v.request, 'followups': followups}
    if domain == 'observe' and action in ('record', 'validity', 'correct-baseline'):
        output.update(followup.public_view(v, effective))
    return {**result, **output, 'affected_lanes': {name: data for name, data in decision['lanes'].items()
                                                   if name in lane_names}}
