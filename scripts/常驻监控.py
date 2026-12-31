# -*- coding: utf-8 -*-
"""常驻监控：按固定间隔顺序检查配置的策略组合（默认仅 BTC H4 breakout）。

每个策略仍用独立子进程调用 `python -m inv trade --mode live ... --cycles 1` 执行：
状态文件、magic、风控各自独立；本脚本只负责定时触发、汇总状态、心跳与告警。
同一根 H4 内重复触发只会返回“等待下一根收盘”，不会重复下单。
`--config` 可指定运行配置；B 组对照需传入含 breakout_take_profit_mult=null 的公开配置。

用法：
    py -3.10 scripts/常驻监控.py --interval 30            # 常驻运行
    py -3.10 scripts/常驻监控.py --once                   # 只执行一轮后退出（测试用）
    py -3.10 scripts/常驻监控.py --alert-test             # 自检告警通道
    py -3.10 scripts/常驻监控.py --metrics                # 展示本地交易指标聚合
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from inv.告警通道 import send_alert
from inv.运行指标 import summarize_metrics

STATUS_DIR = ROOT / '运行状态' / '常驻监控'
STATUS_PATH = STATUS_DIR / '状态.json'
HEARTBEAT_PATH = STATUS_DIR / '心跳.json'
JOURNAL_PATH = STATUS_DIR / '监控记录.jsonl'
PID_PATH = STATUS_DIR / '监控进程.pid'
CST = timezone(timedelta(hours=8))
REQUIRED_ENV = ('MT5_LOGIN', 'MT5_PASSWORD', 'MT5_SERVER')
DEFAULT_FAILURE_THRESHOLD = 3


def now_text():
    return datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')


def pid_alive(pid):
    """在 Windows 上用 tasklist 判断进程是否仍存活。"""
    try:
        out = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                             capture_output=True, text=True, timeout=10).stdout
        return str(pid) in out
    except Exception:
        return False


def acquire_pid():
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    if PID_PATH.exists():
        try:
            old = int(PID_PATH.read_text(encoding='utf-8').strip())
        except Exception:
            old = 0
        if old and old != os.getpid() and pid_alive(old):
            raise SystemExit(f'已有常驻监控进程在运行（PID {old}），不再重复启动')
    PID_PATH.write_text(str(os.getpid()), encoding='utf-8')


def release_pid():
    try:
        if PID_PATH.exists() and PID_PATH.read_text(encoding='utf-8').strip() == str(os.getpid()):
            PID_PATH.unlink()
    except Exception:
        pass


def parse_result(stdout_text):
    for line in reversed((stdout_text or '').strip().splitlines()):
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and 'status' in obj:
            return obj
    return None


def run_combo(python, symbol, family, timeframe, *, config=None, max_retries=1,
              backoff_seconds=5.0, sleep=time.sleep):
    cmd = [python, '-m', 'inv', 'trade', '--mode', 'live', '--symbol', symbol,
           '--timeframe', timeframe, '--family', family, '--live-enabled',
           '--bypass-acceptance', '--cycles', '1']
    if config:
        cmd.extend(['--config', str(config)])
    started = time.time()
    record = dict(time=now_text(), combo=f'{symbol}:{family}', symbol=symbol, family=family,
                  timeframe=timeframe, attempts=0)
    last_error = ''
    last_returncode = -1
    last_payload = None

    for attempt in range(max_retries + 1):
        record['attempts'] = attempt + 1
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                                  encoding='utf-8', errors='replace', timeout=300)
            payload = parse_result(proc.stdout)
            last_returncode = proc.returncode
            last_payload = payload
            if proc.returncode == 0 and payload is not None:
                record.update(returncode=proc.returncode, status=payload.get('status', '完成'),
                              payload=payload, error='', elapsed=round(time.time() - started, 2))
                return record
            tail = ((proc.stderr or '') + '\n' + (proc.stdout or '')).strip().splitlines()
            last_error = tail[-1][:400] if tail else f'退出码 {proc.returncode}'
        except subprocess.TimeoutExpired:
            last_returncode = -1
            last_payload = {}
            last_error = '子进程超过 300 秒未返回'
        except Exception as exc:  # 常驻程序不因单次异常退出
            last_returncode = -1
            last_payload = {}
            last_error = str(exc)[:400]

        if attempt < max_retries:
            delay = min(float(backoff_seconds) * (2 ** attempt), 60.0)
            record['retry_after_seconds'] = delay
            if delay > 0:
                sleep(delay)

    record.update(returncode=last_returncode, status='失败', payload=last_payload or {},
                  error=last_error, elapsed=round(time.time() - started, 2))
    return record


def write_status(status):
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_PATH.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(STATUS_PATH)


def write_heartbeat(*, round_no, consecutive_failures, last_success_ts,
                    status='running', pid=None, updated_at=None):
    """原子写入心跳；doctor 默认按 timestamp 判断是否过期。"""
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    heartbeat = {
        'timestamp': time.time(),
        'time': updated_at or now_text(),
        'pid': pid if pid is not None else os.getpid(),
        'round': round_no,
        'status': status,
        'last_success_time': last_success_ts,
        'last_success_at': datetime.fromtimestamp(last_success_ts, CST).strftime('%Y-%m-%d %H:%M:%S')
        if last_success_ts else '',
        'consecutive_failures': consecutive_failures,
    }
    tmp = HEARTBEAT_PATH.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(heartbeat, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(HEARTBEAT_PATH)
    return heartbeat


def append_journal(record):
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    with JOURNAL_PATH.open('a', encoding='utf-8') as fp:
        fp.write(json.dumps(record, ensure_ascii=False) + '\n')


def _is_failed_record(record):
    return record.get('returncode') != 0 or record.get('status') in ('失败', '超时') or bool(record.get('error'))


def main(argv=None):
    parser = argparse.ArgumentParser(description='常驻监控（默认仅 BTC H4 breakout；XAU 需显式指定）')
    parser.add_argument('--interval', type=float, default=30, help='每轮间隔秒数（默认 30）')
    parser.add_argument('--symbols', default='BTC')
    parser.add_argument('--families', default='breakout')
    parser.add_argument('--timeframe', default='H4')
    parser.add_argument('--config', default=None,
                        help='传给交易入口的公开运行配置（缺省用入口默认配置）')
    parser.add_argument('--once', action='store_true', help='只执行一轮后退出（测试用）')
    parser.add_argument('--watchdog', action=argparse.BooleanOptionalAction, default=True,
                        help='子进程崩溃/超时后有限退避重启（默认开启，--no-watchdog 关闭）')
    parser.add_argument('--max-retries', type=int, default=1, help='单个组合失败后的额外重试次数（默认 1）')
    parser.add_argument('--retry-backoff', type=float, default=5.0, help='首次重试退避秒数（默认 5）')
    parser.add_argument('--failure-threshold', type=int, default=DEFAULT_FAILURE_THRESHOLD,
                        help='连续失败告警阈值（默认 3）')
    parser.add_argument('--alert-test', action='store_true', help='发送一条告警自检消息后退出')
    parser.add_argument('--metrics', action='store_true', help='输出交易指标聚合后退出')
    parser.add_argument('--metrics-dir', default=None, help='指标目录（默认 运行状态/指标）')
    args = parser.parse_args(argv)

    if args.alert_test:
        result = send_alert('INFO', '告警通道自检', '常驻监控告警通道测试消息；不会影响交易流程。',
                            context={'source': '常驻监控'}, key='monitor-alert-test')
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.metrics:
        print(json.dumps(summarize_metrics(args.metrics_dir), ensure_ascii=False, indent=2))
        return 0

    if args.interval < 5:
        parser.error('--interval 不能小于 5 秒')
    if args.max_retries < 0 or args.failure_threshold < 1:
        parser.error('重试次数和失败阈值必须为非负/正整数')
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        parser.error('缺少 MT5 登录环境变量：' + '、'.join(missing))
    symbols = [item.strip() for item in args.symbols.split(',') if item.strip()]
    families = [item.strip() for item in args.families.split(',') if item.strip()]
    combos = [(symbol, family) for symbol in symbols for family in families]
    if not combos:
        parser.error('没有可监控的策略组合')

    python = sys.executable
    if not args.once:
        acquire_pid()
    status = dict(pid=os.getpid(), interval=args.interval, timeframe=args.timeframe,
                  started_at=now_text(), updated_at=now_text(), sweeps=0, strategies={})
    failure_streak = 0
    last_success_ts = None
    try:
        while True:
            sweep_started = time.time()
            status['updated_at'] = now_text()
            for symbol, family in combos:
                record = run_combo(
                    python, symbol, family, args.timeframe,
                    config=args.config,
                    max_retries=args.max_retries if args.watchdog else 0,
                    backoff_seconds=args.retry_backoff,
                )
                append_journal(record)
                failed = _is_failed_record(record)
                if failed:
                    failure_streak += 1
                    level = 'P0' if record.get('status') == '超时' else 'P1'
                    send_alert(level, f'常驻监控子进程{record.get("status", "失败")}',
                               f'{record["combo"]}：{record.get("error", "")}',
                               context={'combo': record['combo'], 'returncode': record.get('returncode'),
                                        'attempts': record.get('attempts'),
                                        'elapsed': record.get('elapsed')},
                               key=f'monitor-failure:{record["combo"]}:{failure_streak}')
                    if failure_streak >= args.failure_threshold:
                        send_alert('P0', '常驻监控连续失败',
                                  f'{record["combo"]} 已连续失败 {failure_streak} 次，请立即检查 MT5 连接、状态文件与券商回执。',
                                  context={'combo': record['combo'], 'failure_streak': failure_streak},
                                  key=f'monitor-consecutive:{record["combo"]}')
                else:
                    failure_streak = 0
                    last_success_ts = time.time()
                status['strategies'][record['combo']] = dict(
                    symbol=symbol, family=family, timeframe=args.timeframe,
                    last_run_at=record['time'], status=record['status'], payload=record['payload'],
                    elapsed=record['elapsed'], returncode=record['returncode'], error=record['error'],
                    attempts=record.get('attempts', 1),
                    state_dir=f'运行状态/模拟盘_{symbol}_{args.timeframe}_{family}')
                write_status(status)
                write_heartbeat(round_no=status['sweeps'] + 1,
                                consecutive_failures=failure_streak,
                                last_success_ts=last_success_ts)
                detail = record['payload'] if record['payload'] else record['error']
                print(f"[{record['time']}] {record['combo']} -> {record['status']} {detail}", flush=True)
            status['sweeps'] += 1
            status['updated_at'] = now_text()
            status['last_sweep_elapsed'] = round(time.time() - sweep_started, 2)
            write_status(status)
            write_heartbeat(round_no=status['sweeps'], consecutive_failures=failure_streak,
                            last_success_ts=last_success_ts)
            if args.once:
                break
            time.sleep(max(1.0, args.interval - (time.time() - sweep_started)))
    except KeyboardInterrupt:
        print(f'[{now_text()}] 收到中断，常驻监控退出', flush=True)
        write_heartbeat(round_no=status.get('sweeps', 0), consecutive_failures=failure_streak,
                        last_success_ts=last_success_ts, status='stopped')
    except Exception as exc:
        send_alert('P0', '常驻监控异常退出', f'监控主循环发生未捕获异常：{type(exc).__name__}: {exc}',
                   context={'pid': os.getpid()}, key='monitor-process-exit')
        write_heartbeat(round_no=status.get('sweeps', 0), consecutive_failures=failure_streak,
                        last_success_ts=last_success_ts, status='error')
        raise
    finally:
        if not args.once:
            release_pid()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
