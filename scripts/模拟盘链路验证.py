# -*- coding: utf-8 -*-
"""模拟盘 MT5 下单链路验证（只允许 DEMO 账户，真实账户拒绝运行）。

背景：BTC/XAU 尚未通过封存验收双门禁，交易入口 ``python -m inv trade --mode live``
按设计保持关闭。本脚本用于「账号验证」阶段：直接在模拟账户上用项目自己的
MT5Adapter / ExecutionService 走一遍「市价开仓 → 修改止损 → 市价平仓 → 对账」
最小闭环，确认券商合约、成交模式、最小手数与订单回执可用。

它不进入策略运行入口、不修改验收结论、不绕过或放宽 live 门禁。

安全约束：
- 仅当 account_info().trade_mode == 0（DEMO）时运行，真实账户直接退出；
- 仅按券商最小手数（通常 0.01）下单，验证后立即平掉本脚本产生的持仓；
- 凭证只从环境变量 MT5_LOGIN / MT5_PASSWORD / MT5_SERVER 读取，不打印、不落盘；
- 使用独立状态文件 运行状态/模拟盘验证/链路验证状态.json，不污染实盘运行状态。
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from inv.实盘适配 import MT5Adapter
from inv.执行状态库 import ExecutionStateStore

DONE_RETCODES = (10008, 10009, 10010)


def _filling(info):
    """与实盘适配器一致的成交模式选择：优先 FOK，其次 IOC，最后 RETURN。"""
    return 0 if info.filling_mode & 1 else (1 if info.filling_mode & 2 else 2)


def _round_price(price, info):
    step = info.trade_tick_size or info.point
    return round(round(price / step) * step, info.digits)


def validate_demo_account(account, terminal):
    """只在模拟账户、USD 币种、已开启算法交易时放行。"""
    if int(getattr(account, 'trade_mode', -1)) != 0:
        raise RuntimeError('仅允许在模拟账户（trade_mode=0）运行；当前不是模拟账户，已拒绝')
    if getattr(account, 'currency', '') != 'USD':
        raise RuntimeError(f"仅支持 USD 账户；当前币种为 {getattr(account, 'currency', '')}")
    if not bool(getattr(terminal, 'trade_allowed', False)):
        raise RuntimeError('MT5 终端未开启算法交易：请在 MT5 中点击“算法交易”按钮（快捷键 Ctrl+E）后重试')


def _find_position(mt5, symbol, magic, comment):
    for item in (mt5.positions_get(symbol=symbol) or []):
        if getattr(item, 'magic', None) == magic and getattr(item, 'comment', '') == comment:
            return item
    return None


def _verify_symbol(mt5, adapter, strategy_id, symbol, magic, step):
    """对单个品种执行最小闭环验证，结果写入 step 字典；返回是否全部成功。"""
    if not mt5.symbol_select(symbol, True):
        step['error'] = '品种不可用，请核对公开品种映射'
        return False
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or tick.ask <= 0 or tick.bid <= 0:
        step['error'] = '行情快照不可用'
        return False
    if abs(int(time.time()) - int(tick.time)) > 300:
        step['error'] = '行情已过期（可能休市），请在交易时段重试'
        return False
    existing = [p for p in (mt5.positions_get(symbol=symbol) or []) if getattr(p, 'magic', None) == magic]
    if existing:
        step['error'] = '该品种当前已有本策略持仓，跳过以免叠加'
        return False

    service = adapter.service
    service.set_live_permission(strategy_id, True)
    service.begin_cycle(strategy_id, 100)

    distance = max(info.trade_stops_level, info.trade_freeze_level) * info.point
    volume = info.volume_min
    price = tick.ask
    sl = _round_price(price - max(distance * 2, price * 0.03), info)
    tp = _round_price(price + max(distance * 2, price * 0.06), info)
    step['volume'] = float(volume)

    stamp = int(time.time())
    key_open = f'模拟盘验证:{strategy_id}:{stamp}:open'
    request = dict(action=1, symbol=symbol, magic=magic, type=0, volume=volume, price=price,
                   sl=sl, tp=tp, deviation=20, type_time=0, type_filling=_filling(info))
    result = adapter.submit(key_open, request, strategy_id)
    step['open_retcode'] = int(result.retcode)
    step['open_comment'] = result.comment
    if int(result.retcode) not in DONE_RETCODES:
        step['error'] = '开仓未成交'
        return False

    token = 'inv' + hashlib.sha256(key_open.encode()).hexdigest()[:20]
    position = None
    for _ in range(10):
        position = _find_position(mt5, symbol, magic, token)
        if position is not None:
            break
        time.sleep(0.3)
    if position is None:
        step['error'] = '开仓返回成功但未查到对应持仓，请人工核对'
        return False
    ticket = int(position.ticket)
    step['ticket'] = ticket

    # 第一步：修改止损（验证 action=6 修改保护单）。
    tick = mt5.symbol_info_tick(symbol)
    new_sl = _round_price(tick.bid - max(distance * 2, tick.bid * 0.005), info)
    key_sl = f'模拟盘验证:{strategy_id}:{stamp}:trail'
    result = adapter.submit(key_sl, dict(action=6, position=ticket, symbol=symbol, magic=magic,
                                         sl=new_sl, tp=position.tp), strategy_id)
    step['trail_retcode'] = int(result.retcode)
    step['trail_comment'] = result.comment
    updated = None
    for _ in range(10):
        updated = _find_position(mt5, symbol, magic, token)
        if updated is not None and abs(updated.sl - new_sl) <= max(info.trade_tick_size, 1e-12):
            break
        time.sleep(0.3)
    step['sl_updated'] = bool(updated is not None and abs(updated.sl - new_sl) <= max(info.trade_tick_size, 1e-12))

    # 第二步：市价平仓（验证 action=1 反向单关闭持仓）。
    tick = mt5.symbol_info_tick(symbol)
    key_close = f'模拟盘验证:{strategy_id}:{stamp}:close'
    result = adapter.submit(key_close, dict(action=1, position=ticket, symbol=symbol, magic=magic,
                                            type=1, volume=float(position.volume), price=tick.bid,
                                            deviation=20, type_filling=_filling(info)), strategy_id)
    step['close_retcode'] = int(result.retcode)
    step['close_comment'] = result.comment
    left = True
    for _ in range(10):
        left = _find_position(mt5, symbol, magic, token)
        if left is None:
            break
        time.sleep(0.3)
    step['closed'] = left is None
    step['ok'] = bool(step['sl_updated'] and step['closed']
                      and step['trail_retcode'] in DONE_RETCODES and step['close_retcode'] in DONE_RETCODES)
    return step['ok']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'config' / '公开运行配置.json'))
    parser.add_argument('--symbols', default='', help='只验证指定资产（BTC 或 XAU，逗号分隔）；默认配置内全部品种')
    parser.add_argument('--state', default=str(ROOT / '运行状态' / '模拟盘验证' / '链路验证状态.json'))
    args = parser.parse_args(argv)

    for name in ('MT5_LOGIN', 'MT5_PASSWORD', 'MT5_SERVER'):
        if not os.environ.get(name):
            print(f'缺少环境变量 {name}，请先在用户环境变量中配置 MT5 模拟账户凭证')
            return 2
    try:
        import MetaTrader5 as mt5
    except ImportError as exc:
        print(f'缺少 MetaTrader5 依赖：{exc}')
        return 2

    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    symbols = config['symbols']
    assets = [a.strip() for a in args.symbols.split(',') if a.strip()] or list(symbols)
    unknown = [a for a in assets if a not in symbols]
    if unknown:
        print(f'未知资产：{unknown}；配置内仅 {list(symbols)}')
        return 2
    base_magic = int(config['magic'])

    if not mt5.initialize(login=int(os.environ['MT5_LOGIN']), password=os.environ['MT5_PASSWORD'],
                          server=os.environ['MT5_SERVER']):
        print('MT5 初始化失败，请核对终端是否运行、凭证与服务器名（不输出凭证）')
        return 3

    store = None
    try:
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        if terminal is None or account is None:
            print('终端或账户信息不可用，停止验证')
            return 3
        try:
            validate_demo_account(account, terminal)
        except RuntimeError as exc:
            print(f'拒绝运行：{exc}')
            return 4

        print(f"[信息] 模拟账户确认：trade_mode=DEMO，币种={account.currency}，余额={account.balance:.2f}，"
              f"杠杆=1:{account.leverage}，持仓模式={getattr(account, 'margin_mode', '?')}")

        Path(args.state).parent.mkdir(parents=True, exist_ok=True)
        store = ExecutionStateStore(Path(args.state), exclusive=True)
        adapter = MT5Adapter(mt5, store, enabled=True)

        exit_code = 0
        for index, asset in enumerate(symbols):
            if asset not in assets:
                continue
            symbol = symbols[asset]
            magic = base_magic + index
            strategy_id = f'{magic}:{symbol}'
            step = {'asset': asset, 'symbol': symbol, 'magic': magic, 'ok': False}
            try:
                _verify_symbol(mt5, adapter, strategy_id, symbol, magic, step)
            except RuntimeError as exc:
                step['error'] = str(exc)
                step['ok'] = False
            if not step['ok']:
                exit_code = 1
            print(json.dumps(step, ensure_ascii=False))
        print(json.dumps({'验证结果': '全部通过' if exit_code == 0 else '存在失败步骤',
                          '说明': '仅模拟账户链路验证，不改变 live 门禁与封存验收结论'},
                         ensure_ascii=False))
        return exit_code
    finally:
        if store is not None:
            store.close()
        mt5.shutdown()


if __name__ == '__main__':
    raise SystemExit(main())