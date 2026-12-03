"""Read-only queries over business time and knowledge time."""
from . import observe, repair
from .config import rules
from .storage import View, require


def explain(v, at, known=None, seq=None):
    cutoff = View(v.store, known=known, cutoff=seq)
    publications = v.rows('assessment', at=at)
    exact = [p for p in publications if p['at'] == at]
    original = exact[0] if exact else publications[-1] if publications else None
    return {'at': at, 'known_at': known, 'known_seq': seq, 'original': original,
            'recomputed': observe.evaluate(cutoff, at),
            'published': publications, 'visible_publications': cutoff.rows('assessment', at=at),
            'repairs': cutoff.all('repair', at), 'trips': cutoff.all('trip', at)}


def query(v, domain, identifier, at):
    if domain == 'observe':
        return {'decision': observe.evaluate(v, at),
                'readings': [row for row in v.rows('reading', at=at)
                             if identifier is None or identifier in (row['id'], row['point'], row['device'], row['span'])],
                'baselines': [row for row in v.rows('baseline', at=at)
                              if identifier is None or identifier in (row['id'], row['point'])],
                'validity': v.rows('validity', at=at)}
    kind = 'repair' if domain == 'repair' else 'trip'
    records = v.all(kind, at)
    if identifier:
        require(identifier in records, 'NOT_REGISTERED', f'该时刻无记录：{identifier}')
        records = {identifier: records[identifier]}
    result = {'records': records, 'revisions': v.rows(kind, identifier, at)}
    selected = set(records)
    if domain == 'repair':
        r = rules(v, at)
        result.update(snapshots={k: repair.snapshot(v, r, order, at) for k, order in records.items()},
                      parts=[row for row in v.all('part', at).values() if row['order'] in selected],
                      installations={k: row for k, row in v.all('installation', at).items()
                                     if any(o['device'] == k for o in records.values())},
                      handovers=[row for row in v.rows('handover', at=at) if row['order'] in selected],
                      acceptance=[row for row in v.rows('acceptance', at=at) if row['order'] in selected],
                      receipts=[row for row in v.rows('receipt', at=at) if row.get('order') in selected])
    else:
        plan_rows = [row for row in v.all('reschedule_plan', at).values()
                     if identifier is None or identifier in row['id']
                     or any(item['trip'] == identifier for item in row['allocation'])]
        result.update(movements=[row for row in v.rows('movement', at=at) if row['trip'] in selected],
                      receipts=[row for row in v.rows('receipt', at=at) if row.get('trip') in selected],
                      dispositions=[row for row in v.rows('traffic_disposition', at=at) if row['trip'] in selected],
                      reschedule_plans=plan_rows,
                      occupancy={k: row['route'][row['cleared']:] for k, row in records.items()
                                 if row['status'] == 'in_bridge'},
                      promises={k: {'route': row['route'], 'window': [row['start'], row['end']]}
                                for k, row in records.items() if row['status'] == 'reserved' and at < row['end']})
    return result
