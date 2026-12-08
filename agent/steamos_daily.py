"""Run the project’s existing daily preset with the SteamOS viewport controller."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

FAILURE_NODES = {'Env_AgentLost_Stop', 'Env_AccountUnavailable_Stop', 'Global_Null_Panic'}


def merge(target, patch):
    for key, value in patch.items():
        if isinstance(target.get(key), dict) and isinstance(value, dict):
            merge(target[key], value)
        else:
            target[key] = value


def substitutions(value, fields):
    if isinstance(value, dict):
        return {key: substitutions(item, fields) for key, item in value.items()}
    if isinstance(value, list):
        return [substitutions(item, fields) for item in value]
    if isinstance(value, str):
        for key, replacement in fields.items():
            marker = '{' + key + '}'
            if value == marker:
                return replacement
            value = value.replace(marker, str(replacement))
    return value


def apply_option(override, options, name, selected):
    option = options[name]
    if option.get('type') == 'input':
        values = {}
        for field in option['inputs']:
            value = field.get('default', '')
            kind = field.get('pipeline_type', 'string')
            if kind == 'int':
                value = int(value)
            elif kind == 'float':
                value = float(value)
            values[field['name']] = value
        merge(override, substitutions(option.get('pipeline_override', {}), values))
        return
    cases = option['cases']
    multiple = option.get('type') == 'checkbox'
    default = option.get('default_case', [] if multiple else cases[0]['name'])
    enabled = selected.get(name, default)
    enabled = enabled if isinstance(enabled, list) else [enabled]
    matched = [case for case in cases if case['name'] in enabled]
    if len(matched) != len(enabled):
        raise ValueError(f"选项 {name} 的预设值无效：{enabled}")
    for case in matched:
        merge(override, substitutions(case.get('pipeline_override', {}), {}))
        for nested in case.get('option', []):
            apply_option(override, options, nested, selected)


def task_queue(project, preset, requested, resume_from=None, option_overrides=None):
    definitions = {task['name']: task for task in project['task']}
    preset_tasks = next(item['task'] for item in project['preset'] if item['name'] == preset)
    values = {item['name']: item.get('option', {}) for item in preset_tasks}
    for name, options in (option_overrides or {}).items():
        values[name] = {**values.get(name, {}), **options}
    names = requested or [item['name'] for item in preset_tasks if item.get('enabled', True)]
    if resume_from:
        if resume_from not in names:
            raise ValueError(f"预设没有启用任务 {resume_from}")
        resume_index = names.index(resume_from)
        setup = {'多存档', '库存记账'}
        names = [name for name in names[:resume_index] if name in setup] + names[resume_index:]
    for name in names:
        task = definitions[name]
        override = substitutions(task.get('pipeline_override', {}), {})
        for option in [*project.get('global_option', []), *task.get('option', [])]:
            apply_option(override, project['option'], option, values.get(name, {}))
        yield name, task['entry'], override


@contextmanager
def agent_connection(resource, controller, tasker, root):
    from maa.agent_client import AgentClient

    client = AgentClient()
    client.set_timeout(15000)
    if not client.identifier or not client.bind(resource) or not client.register_sink(resource, controller, tasker):
        raise RuntimeError("无法创建 MFABD2 Agent 通道")
    environment = {**os.environ, 'PI_CLIENT_NAME': 'MaaPiCli'}
    child = subprocess.Popen([sys.executable, '-u', str(root / 'agent/main.py'), client.identifier],
                             cwd=root, env=environment, start_new_session=True)
    try:
        if not client.connect():
            raise RuntimeError("无法连接 MFABD2 Agent")
        yield
    finally:
        try:
            if client.connected and child.poll() is None:
                client.disconnect()
        finally:
            if child.poll() is None:
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=5)


def run(root, project, queue, *, expected_node=None):
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit
    from steamos_controller import GamescopeController

    Toolkit.init_option(str(root))
    controller = GamescopeController()
    if not controller.set_screenshot_target_short_side(720) or not controller.post_connection().wait().succeeded:
        raise RuntimeError("无法连接 Gamescope 控制器")
    if not controller.post_screencap().wait().succeeded:
        raise RuntimeError(controller.error or "无法取得游戏画面")

    resource = Resource()
    for layer in project['resource'][0]['path']:
        if not resource.post_bundle(root / layer).wait().succeeded:
            raise RuntimeError(f"无法加载资源 {layer}")
    tasker = Tasker()
    if not tasker.bind(resource, controller):
        raise RuntimeError("无法绑定 MFABD2 控制器和资源")

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with agent_connection(resource, controller, tasker, root):
        try:
            for name, entry, override in queue:
                controller.check_focus()
                print(f"[开始] {name}", flush=True)
                job = tasker.post_task(entry, override)
                while not job.done:
                    controller.check_focus()
                    time.sleep(0.5)
                controller.check_focus()
                detail = job.get()
                nodes = [node.name for node in detail.nodes if node] if detail else []
                # Upstream can report success after timing out and taking its default on_error branch.
                failed = FAILURE_NODES.intersection(nodes) or nodes[-1:] == ['Global_Null']
                succeeded = job.succeeded and bool(nodes) and not failed
                if expected_node:
                    succeeded = succeeded and expected_node in nodes
                print(f"[{'通过' if succeeded else '未通过'}] {name} 末尾节点={nodes[-12:]}", flush=True)
                if not succeeded:
                    return 1
        finally:
            tasker.post_stop().wait()
            controller.inactive()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preset', default='日常-尽快完成')
    parser.add_argument('--ledger', choices=('Yes', 'No'), help='覆盖库存盘点与记账开关')
    parser.add_argument('--ledger-scope', choices=('按规则', '每次全盘'), help='覆盖库存盘点范围')
    parser.add_argument('--ledger-report', choices=('Yes', 'No'), help='覆盖库存报表开关')
    parser.add_argument('--stone', choices=('补短', '火', '水', '风', '光', '暗'), help='覆盖每日结算的圣石洞穴属性')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--task', action='append', help='按指定顺序运行一个或多个 MFABD2 任务名')
    selection.add_argument('--from-task', help='初始化存档与记账后，从预设中的指定任务继续')
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument('--probe', action='store_true', help='只验证 Agent 和游戏画面识别')
    probes.add_argument('--probe-input', action='store_true', help='从箱庭点击主页并确认进入')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    os.chdir(root)
    os.environ.setdefault('MAAFW_BINARY_PATH', str(root / 'runtimes/linux-x64/native'))
    project = json.loads((root / 'interface.json').read_text(encoding='utf-8'))
    expected_node = None
    if args.probe or args.probe_input:
        expected_node = 'DeckProbeHome' if args.probe_input else 'DeckProbeScreen'
        screen_check = ('And', 'all_of', ['Global_ToSandBox_Enter']) if args.probe_input else (
            'Or', 'any_of', ['Global_ToSandBox_Enter', 'Global_ToHomePage_Enter'])
        algorithm, candidates_key, candidates = screen_check
        override = {
            'DeckProbe': {'action': 'DoNothing', 'next': ['DeckProbeAgent'], 'timeout': 2000, 'on_error': []},
            'DeckProbeAgent': {'recognition': 'Custom', 'custom_recognition': 'AgentPing',
                               'action': 'DoNothing', 'next': ['DeckProbeScreen'], 'timeout': 3000, 'on_error': []},
            'DeckProbeScreen': {'recognition': algorithm, candidates_key: candidates,
                                'action': 'DoNothing', 'next': [], 'on_error': []},
        }
        if args.probe_input:
            override['DeckProbeScreen'].update(next=['Global_ToHomePage_HomeButton'], timeout=2000)
            override['Global_ToHomePage_HomeButton'] = {'next': ['DeckProbeHome'], 'on_error': [], 'timeout': 6000}
            override['DeckProbeHome'] = {'recognition': 'And', 'all_of': ['Global_ToHomePage_Enter'],
                                         'action': 'DoNothing', 'next': [], 'on_error': []}
        queue = [('点击并确认进入主页' if args.probe_input else 'Agent 和游戏画面检查', 'DeckProbe', override)]
    else:
        overrides = {
            '库存记账': {'记账盘点': args.ledger, '记账盘点范围': args.ledger_scope, '记账报表': args.ledger_report},
            '[日常]每日结算': {'每日结算-圣石洞穴属性': args.stone},
        }
        overrides = {name: {key: value for key, value in options.items() if value is not None}
                     for name, options in overrides.items()}
        try:
            queue = list(task_queue(project, args.preset, args.task, args.from_task, overrides))
        except (KeyError, StopIteration, ValueError) as exc:
            parser.error(f'无法加载预设或任务：{exc}')
    try:
        return run(root, project, queue, expected_node=expected_node)
    except (RuntimeError, OSError) as exc:
        print(f"[停止] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
