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

INTERRUPTION_NODES = {
    'Env_AgentLost_Stop': '与 MFABD2 Agent 的通信已中断。',
    'Env_AccountUnavailable_Stop': 'MFABD2 账号配置不可用。',
    'StartGame_GameIsMaint': '游戏服务器暂时不可用。',
}
FAILURE_NODES = {
    'Global_Null_Panic': '游戏页面恢复失败',
    'Global_ToHomePage_Stuck': '多次尝试后仍回不到主页',
    'Global_ToSandBox_Stuck': '多次尝试后仍回不到箱庭',
    'Global_BackToQC_Stuck': '无法切到快速卡带的玩法页签',
    'StartGame_Stuck': '游戏启动画面卡住',
    'SteamOS_Equip_Worn': '游戏提示无法分解正在穿戴中的装备',
}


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
        yield client, child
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


def steamos_equip_overrides(resource, override):
    # A positive cooldown check distinguishes a normal skip from a failed entry.
    if override.get('Equip_Daily_Switch', {}).get('recognition', 'CheckCoolDown') == 'CheckCoolDown':
        entry = override.setdefault('Equip_HomePage', {})
        candidates = entry.get('next', (resource.get_node_data('Equip_HomePage') or {}).get('next', []))
        entry['next'] = [*candidates, 'SteamOS_Equip_AlreadyDone']
        override['SteamOS_Equip_AlreadyDone'] = {
            'recognition': 'Custom', 'custom_recognition': 'CheckCoolDown',
            'custom_recognition_param': {'match': 'all_done', 'targets': [
                {'card_name': 'Equip_Daily', 'cycle_type': 'g_daily'},
            ]},
            'action': 'DoNothing', 'pre_delay': 0, 'post_delay': 0,
        }

    # Check the game's refusal before attempting another click on the same control.
    for name in ('Equip_EquipDec', 'Equip_EquipUp_Action'):
        node = override.setdefault(name, {})
        candidates = node.get('next', (resource.get_node_data(name) or {}).get('next', []))
        node['next'] = ['SteamOS_Equip_Worn', *candidates]
    # The direct dismantle action normally returns to its caller without a next node.
    override['Equip_EquipDec']['next'].append('SteamOS_Equip_Return')
    override['SteamOS_Equip_Return'] = {'action': 'DoNothing', 'pre_delay': 0, 'post_delay': 0}
    override['SteamOS_Equip_Worn'] = {
        'recognition': 'OCR',
        'expected': ['(?:无法|無法|不能)分解.*(?:穿戴|裝備|装備)', '(?:穿戴|裝備|装備).*不能分解'],
        'action': 'StopTask', 'pre_delay': 0, 'post_delay': 0,
    }


def steamos_weekly_overrides(override):
    # The Deck renders the quick card artwork at a smaller size than ADB.
    # Match the artwork inside the card so locks and pins don't affect recognition.
    override.setdefault('Fishing_PackIn', {}).update(
        roi=[18, 556, 1227, 104],
        template=['Qcard_Fishing_SteamOS.png', 'Qcard_Fishing.png'],
        threshold=[0.78, 0.70],
    )
    quick_card = override.setdefault('Fishing_QuickCart', {})
    quick_card['anchor'] = {**quick_card.get('anchor', {}), 'QCPack': 'SteamOS_Fishing_CardGate'}
    override['SteamOS_Fishing_CardGate'] = {
        'recognition': 'Or', 'any_of': ['Fishing_PackIn'],
        'action': 'DoNothing', 'pre_delay': 0, 'post_delay': 0,
        'next': ['SteamOS_Fishing_Locked', 'Fishing_PackIn'],
    }
    override['SteamOS_Fishing_Locked'] = {
        'recognition': 'And',
        'all_of': [
            {'sub_name': 'FishingCard', 'recognition': 'TemplateMatch',
             'roi': [18, 556, 1227, 104], 'template': ['Qcard_Fishing_SteamOS.png'], 'threshold': 0.78},
            {'recognition': 'TemplateMatch', 'roi': 'FishingCard', 'roi_offset': [-22, -17, -34, -12],
             'template': ['Qcard_Fishing_SteamOS_LockedCorner.png'], 'threshold': 0.94},
        ],
        'action': 'StopTask', 'pre_delay': 0, 'post_delay': 0,
    }


def steamos_quest_list_overrides(resource, override):
    # Add a SteamOS-only home button recognizer; keep the upstream quest nodes intact.
    original_start = resource.get_node_data('RewardsDaily_Start') or {}
    start = override.setdefault('RewardsDaily_Start', {})
    candidates = list(start.get('next', original_start.get('next', [])))
    for index, candidate in enumerate(candidates):
        name = candidate.get('name') if isinstance(candidate, dict) else candidate
        if name == 'RewardsDaily_DailyReward':
            candidates.insert(index, 'SteamOS_RewardsDaily_Button')
            break
    else:
        return
    start['next'] = candidates

    override['SteamOS_RewardsDaily_Button'] = {
        'recognition': 'And',
        'all_of': [
            {'sub_name': 'OCR', 'recognition': 'OCR', 'roi': [430, 664, 62, 32],
             'expected': ['任务', '任務']},
            'Sub_Ocr_Enable_Clr',
        ],
        'action': 'Click',
        'post_delay': 1200,
        'next': ['RewardsDaily_GetDailyReward', 'SteamOS_RewardsDaily_Page',
                 '[JumpBack]Global_WaitingForLoading'],
    }
    page = dict(resource.get_node_data('RewardsDaily_GetDailyReward') or {})
    page.update(override.get('RewardsDaily_GetDailyReward', {}))
    if isinstance(page.get('recognition'), dict):
        recognition = page['recognition']
        page['recognition'] = {**recognition, 'param': {**recognition.get('param', {}), 'roi': [170, 14, 165, 52]}}
    else:
        page['roi'] = [170, 14, 165, 52]
    override['SteamOS_RewardsDaily_Page'] = page


def run(root, project, queue, *, expected_node=None, continue_on_error=False, report_skips=False):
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
    if continue_on_error:
        print(f"[显示] {controller.display}", flush=True)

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
    failed_count = 0
    with agent_connection(resource, controller, tasker, root) as (client, child):
        try:
            for name, entry, override in queue:
                controller.check_focus()
                if child.poll() is not None or not client.connected:
                    raise RuntimeError('与 MFABD2 Agent 的通信已中断。')
                if continue_on_error and entry == 'Equip_HomePage':
                    steamos_equip_overrides(resource, override)
                if report_skips and continue_on_error and entry == 'Weekly_Start':
                    steamos_weekly_overrides(override)
                if report_skips and continue_on_error and entry == 'RewardsDaily_Start':
                    steamos_quest_list_overrides(resource, override)
                print(f"[开始] {name}", flush=True)
                job = tasker.post_task(entry, override)
                while not job.done:
                    controller.check_focus()
                    if child.poll() is not None:
                        raise RuntimeError('MFABD2 Agent 已退出。')
                    time.sleep(0.5)
                controller.check_focus()
                detail = job.get()
                nodes = [node.name for node in detail.nodes if node and node.name] if detail else []
                interruption = next((INTERRUPTION_NODES[node] for node in reversed(nodes)
                                     if node in INTERRUPTION_NODES), None)
                if interruption:
                    raise RuntimeError(interruption)
                # Upstream can report success after timing out and taking its default on_error branch.
                reason = next((FAILURE_NODES[node] for node in reversed(nodes) if node in FAILURE_NODES), None)
                if not reason and report_skips and entry == 'Weekly_Start' and 'SteamOS_Fishing_Locked' in nodes:
                    print(f"[跳过] {name} 原因=钓鱼卡带未解锁 末尾节点={nodes[-12:]}", flush=True)
                    continue
                if not reason and nodes[-1:] == ['Global_Null']:
                    reason = '未能识别预期的游戏画面'
                if not reason and (not job.succeeded or not nodes or (expected_node and expected_node not in nodes)):
                    reason = 'MFABD2 未确认任务完成'
                if reason:
                    failed_count += 1
                    print(f"[未通过] {name} 原因={reason} 末尾节点={nodes[-12:]}", flush=True)
                else:
                    outcome = '跳过' if nodes[-1:] == ['SteamOS_Equip_AlreadyDone'] else '通过'
                    print(f"[{outcome}] {name} 末尾节点={nodes[-12:]}", flush=True)
                if reason and not continue_on_error:
                    return 1
        finally:
            tasker.post_stop().wait()
            controller.inactive()
    return 3 if failed_count else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preset', default='日常-尽快完成')
    parser.add_argument('--continue-on-error', action='store_true', help='单项任务失败时继续后续任务')
    parser.add_argument('--report-skips', action='store_true',
                        help='Report configured SteamOS-only skips without changing upstream task nodes.')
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
        return run(root, project, queue, expected_node=expected_node,
                   continue_on_error=args.continue_on_error and expected_node is None,
                   report_skips=args.report_skips and expected_node is None)
    except (RuntimeError, OSError) as exc:
        print(f"[停止] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
