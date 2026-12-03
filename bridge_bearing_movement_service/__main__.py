"""Offline JSON CLI."""
import argparse
import json
import sqlite3
from pathlib import Path

from . import history
from .service import COMMANDS, mutate
from .storage import InputError, Reject, Store, View, dump, now, require, time


ROOT = Path(__file__).resolve().parents[1]


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InputError(f'命令参数错误：{message}')


def mutation_args(parser):
    parser.add_argument('--request-id', required=True, help='幂等请求编号')
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument('--data', help='JSON 对象')
    inputs.add_argument('--file', type=Path, help='包含 JSON 对象的 UTF-8 文件')


def parser():
    root = Parser(prog='bridge_bearing_movement_service', description='桥跨支承交接与模拟重载通行台账')
    root.add_argument('--db', type=Path, required=True, help='SQLite 文件')
    sub = root.add_subparsers(dest='domain', required=True)
    init = sub.add_parser('init', help='迁移数据库并登记默认拓扑')
    init.add_argument('--empty', action='store_true', help='仅迁移，随后可登记自定义拓扑')
    demo = sub.add_parser('demo', help='在空业务库演示合成案例')
    demo.add_argument('--case', choices=('all', 'normal', 'failure'), default='all')
    mutation_args(sub.add_parser('configure', help=COMMANDS['configure']))
    mutation_args(sub.add_parser('replace', help=COMMANDS['configure replace'],
                                 description=COMMANDS['configure replace']))
    explain = sub.add_parser('explain', help='原决定及双时间重算')
    explain.add_argument('--at', required=True)
    explain.add_argument('--known-at')
    explain.add_argument('--known-seq', type=int, help='同一入库时刻的提交序号上界')
    for domain in ('observe', 'repair', 'traffic'):
        operations = sub.add_parser(domain, help={'observe': '观测', 'repair': '维修', 'traffic': '通行'}[domain])
        actions = operations.add_subparsers(dest='action', required=True)
        for key, description in COMMANDS.items():
            if key.startswith(domain + ' '):
                mutation_args(actions.add_parser(key.split()[1], help=description, description=description))
        query = actions.add_parser('query', help='查阅事实、状态及证据')
        query.add_argument('--id')
        query.add_argument('--at', default=None)
    return root


def initialize(store, empty=False):
    store.migrate()
    if empty:
        return {'code': 'OK', 'message': '数据库迁移完成'}
    data = json.loads((ROOT / 'fixtures' / 'topology.json').read_text(encoding='utf-8'))
    return mutate(store, 'init:topology', 'configure', data)


def demo(store, case):
    store.migrate()
    if store.db.execute("SELECT 1 FROM requests WHERE id <> 'init:topology' LIMIT 1").fetchone():
        raise Reject('DEMO_NOT_EMPTY', '演示须使用空业务库')
    initial = initialize(store)
    if initial['code'] != 'OK':
        return initial
    results = []
    for name in (('normal', 'failure') if case == 'all' else (case,)):
        cases = json.loads((ROOT / 'fixtures' / f'{name}.json').read_text(encoding='utf-8'))
        for item in cases:
            result = mutate(store, item['request'], item['command'], item['data'])
            require(result['code'] == item['expect'], 'DEMO_ASSERTION', '演示结果码与案例不符',
                    expected=item['expect'], actual=result)
            for field, expected in item['checks'].items():
                actual = result
                for component in field.split('.'):
                    if isinstance(actual, list):
                        actual = actual[int(component)]
                    else:
                        actual = actual[component]
                require(actual == expected, 'DEMO_ASSERTION', '演示状态与案例不符',
                        request=item['request'], field=field, expected=expected, actual=actual)
            results.append({'command': item['command'], **result})
    return {'code': 'OK', 'message': '演示已完成', 'results': results}


def execute(args):
    with Store(args.db) as store:
        if args.domain == 'init':
            return initialize(store, args.empty)
        if args.domain == 'demo':
            return demo(store, args.case)
        if args.domain == 'explain' or getattr(args, 'action', None) == 'query':
            store.db.execute('BEGIN')
            view = View(store)
            if args.domain == 'explain':
                result = history.explain(view, time(args.at), time(args.known_at) if args.known_at else None,
                                         args.known_seq)
            else:
                result = history.query(view, args.domain, args.id, time(args.at) if args.at else now())
            return {'code': 'OK', 'message': '查询完成', **result}
        data = json.loads(args.file.read_text(encoding='utf-8') if args.file else args.data)
        if args.domain == 'replace':
            command = 'configure replace'
        elif args.domain == 'configure':
            command = 'configure'
        else:
            command = f'{args.domain} {args.action}'
        return mutate(store, args.request_id, command, data)


def main(argv=None):
    try:
        result = execute(parser().parse_args(argv))
        status = 0 if result['code'] == 'OK' else 1
    except Reject as error:
        result, status = error.result, 1
    except (InputError, ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError) as error:
        result, status = {'code': 'INPUT_ERROR', 'message': f'输入无效：{error}'}, 2
    except sqlite3.Error as error:
        result, status = {'code': 'STORAGE_RETRY', 'message': f'存储操作未确认，可用原请求重试：{error}'}, 3
    print(dump(result))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
