"""统一交易入口：默认无账户 Paper，实盘显式启用。

运行品种以 config/公开运行配置.json 的 symbols 为唯一事实来源（当前 BTC/XAU）；
每个品种的 magic 从配置 magic 按 symbols 顺序派生，互不冲突。
"""
import argparse
import json
import hashlib
import os
from pathlib import Path
import time

from inv.backtest.engine import BacktestEngine
from inv.domain.settings import StrategySettings
from inv.paths import default_history_dir
from inv.strategy.行情自适应 import AdaptiveStrategy, FAMILIES, causal_features
from inv.strategy.turtle import DonchianTurtleStrategy, donchian_features
from inv.仓位风控 import RiskPolicy
from inv.交易会话 import TradingSession
from inv.告警通道 import send_alert
from inv.运行指标 import MetricsRecorder
from 策略研究 import public_spec, costs, summary, save, aligned_history,implementation_hash

TURTLE_FAMILIES = ('turtle', 'donchian_turtle')
TRADING_FAMILIES = FAMILIES + TURTLE_FAMILIES


def _config_value(values, key, default, caster):
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    return caster(raw)


def turtle_parameters(params):
    """从运行配置参数读取海龟参数，缺省沿用研究默认值。"""
    values = params or {}
    use_trend_filter = values.get('use_trend_filter', False)
    if isinstance(use_trend_filter, str):
        use_trend_filter = use_trend_filter.strip().lower() in {'1', 'true', 'yes', 'y', 'on'}
    return dict(
        entry_n=_config_value(values, 'entry_n', 20, int),
        exit_n=_config_value(values, 'exit_n', 10, int),
        stop_atr=_config_value(values, 'stop_atr', 2.0, float),
        use_trend_filter=bool(use_trend_filter),
        max_atr_rank=_config_value(values, 'max_atr_rank', 1.0, float),
    )


def build_strategy(family, symbol, *, features=None, params=None):
    """按策略家族构造策略；turtle 别名复用同一海龟实现。"""
    values = dict(params or {})
    if family in TURTLE_FAMILIES:
        return DonchianTurtleStrategy(family, symbol, features=features, **turtle_parameters(values))
    return AdaptiveStrategy(family, symbol, family, features=features, params=values)


def strategy_features(family, bars, params):
    """预计算因果特征；海龟使用与唐奇安研究一致的通道特征口径。"""
    if family in TURTLE_FAMILIES:
        values = turtle_parameters(params)
        return donchian_features(bars, entry_n=values['entry_n'], exit_n=values['exit_n'])
    return causal_features(bars)


def config_symbols(config):
    """返回运行配置中的品种映射（运行品种的唯一事实来源）。"""
    symbols=config.get('symbols')
    if not isinstance(symbols,dict) or not symbols:
        raise ValueError('运行配置缺少非空的 symbols 品种映射')
    return symbols


def strategy_magic(config,asset):
    """按品种在 symbols 中的顺序从基础 magic 派生独立命名空间，避免同账户多策略混用。"""
    symbols=config_symbols(config)
    if asset not in symbols:
        raise ValueError(f'品种 {asset} 不在运行配置 symbols 中')
    base=config.get('magic')
    if isinstance(base,bool) or not isinstance(base,int) or base<=0:
        raise ValueError('运行配置 magic 必须为正整数')
    return base+list(symbols).index(asset)


def bypass_magic(config,asset,family):
    """模拟盘旁路模式：按品种×家族派生独立 magic，使同一品种的趋势与网格可并行而不互相接管持仓。"""
    if family not in TRADING_FAMILIES:
        raise ValueError(f'未知策略家族：{family}')
    return strategy_magic(config,asset)+100*(TRADING_FAMILIES.index(family)+1)


def portfolio_weights(config):
    """组合模式资金权重：可配置，缺省按运行品种等权；权重和≤1，未分配部分保持现金。"""
    symbols=list(config_symbols(config))
    raw=config.get('portfolio_weights')
    if raw is None:
        return {asset:1/len(symbols) for asset in symbols}
    if not isinstance(raw,dict):
        raise ValueError('portfolio_weights 必须为映射')
    extra=sorted(set(raw)-set(symbols))
    if extra:
        raise ValueError(f'portfolio_weights 含未配置品种：{extra}')
    weights={}
    for asset in symbols:
        if asset not in raw:
            raise ValueError(f'portfolio_weights 缺少品种权重：{asset}')
        value=raw[asset]
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not (0<=float(value)<=1):
            raise ValueError(f'品种 {asset} 的组合权重必须在 [0,1] 内')
        weights[asset]=float(value)
    total=sum(weights.values())
    if total<=0:
        raise ValueError('portfolio_weights 至少需要一个正权重')
    if total>1+1e-9:
        raise ValueError('portfolio_weights 权重之和不得超过 1')
    return weights


def accepted_candidates(decisions,symbols,current_hash):
    """只接纳运行配置内、经济与来源双门禁通过且实现哈希一致的封存候选。"""
    accepted={}
    for asset in symbols:
        row=decisions.get(asset) if isinstance(decisions,dict) else None
        if not isinstance(row,dict):
            continue
        if row.get('economic_pass') and row.get('provenance_pass') and row.get('implementation_hash')==current_hash:
            choice=row.get('research_candidate')
            if isinstance(choice,dict):
                accepted[asset]=choice
    return accepted


def live_portfolio_plan(config,accepted,weights):
    """返回组合实盘执行计划：按配置品种顺序给出 (品种, 独立magic, 资金权重, 封存候选)。"""
    plan=[]
    for asset in config_symbols(config):
        choice=accepted.get(asset)
        if not choice:
            continue
        plan.append((asset,strategy_magic(config,asset),weights[asset],choice))
    return plan


def _strategy_settings(symbol,magic,params):
    return StrategySettings(symbol,magic,entry_threshold=params['entry'],
                            stop_loss_atr=params['stop'],take_profit_atr=params['stop']*2)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=['paper','backtest','live'],default='paper')
    parser.add_argument('--symbol',default=None,
                        help='交易品种代码（必须存在于运行配置 symbols 中；缺省取配置顺序第一个）')
    parser.add_argument('--timeframe',choices=['D1','H4'],default='D1')
    parser.add_argument('--family',choices=TRADING_FAMILIES,default='regime_adaptive')
    parser.add_argument('--config',default='config/公开运行配置.json')
    parser.add_argument('--history',default=default_history_dir(),
                        help='历史行情数据目录（默认取环境变量 INV_HISTORY_DIR，否则使用同级 inv-trend-platform/data，兼容旧名 inv-trend-trading/data）')
    parser.add_argument('--cycles',type=int,default=1)
    parser.add_argument('--interval',type=float,default=1)
    parser.add_argument('--max-seconds',type=float,default=0)
    parser.add_argument('--live-enabled',action='store_true')
    parser.add_argument('--bypass-acceptance',dest='bypass_acceptance',action='store_true',
                        help='仅限 MT5 模拟账户（DEMO）：跳过封存双门禁，用命令行家族/周期与配置参数运行；真实账户连接后会被拒绝')
    parser.add_argument('--checkpoint',help='Paper检查点路径，可从此前检查点恢复')
    parser.add_argument('--portfolio',action='store_true',help='使用锁定策略运行同一账户多品种组合')
    parser.add_argument('--selection-lock',default='reports/改造验证/参数锁定研究.json')
    parser.add_argument('--acceptance',default='reports/改造验证/策略验收结论.json')
    args=parser.parse_args(argv)
    if args.cycles<1 or args.interval<0 or args.max_seconds<0: parser.error('运行次数或间隔无效')
    config=json.loads(Path(args.config).read_text(encoding='utf-8'))
    try:
        symbols=config_symbols(config)
        weights=portfolio_weights(config)
        strategy_magic(config,next(iter(symbols)))
    except (KeyError,TypeError,ValueError) as exc:
        parser.error(f'运行配置无效：{exc}')
    # 品种白名单只来自运行配置；不再接受未配置品种（ETH 已移出运行品种，仅保留历史研究记录）。
    if args.symbol is None:
        args.symbol=next(iter(symbols))
    if args.symbol not in symbols:
        parser.error(f"不支持的品种：{args.symbol}；当前运行配置仅启用 {'、'.join(symbols)}"
                     "（可在 config/公开运行配置.json 调整，新增品种需重新通过封存验收）")
    params=config['parameters']
    policy=RiskPolicy(**config['risk'])
    # 模拟盘旁路：按家族派生独立 magic，趋势与网格在 BTC/XAU 上可同时持仓互不干扰。
    magic=bypass_magic(config,args.symbol,args.family) if (args.mode=='live' and args.bypass_acceptance) \
        else strategy_magic(config,args.symbol)
    configuration=dict(config=config,asset=args.symbol,timeframe=args.timeframe,family=args.family,portfolio=args.portfolio,
                       magic=magic,implementation=implementation_hash())
    if args.portfolio:
        locked=json.loads(Path(args.selection_lock).read_text(encoding='utf-8'))
        configuration['selection']={asset:choice for asset,choice in locked['selection'].items() if asset in symbols}
    fingerprint=hashlib.sha256(json.dumps(configuration,sort_keys=True).encode()).hexdigest()
    broker_symbol=symbols[args.symbol]
    settings=_strategy_settings(broker_symbol,magic,params)
    if args.mode=='live':
        if not args.live_enabled: parser.error('Live 必须显式指定 --live-enabled')
        if args.bypass_acceptance:
            # 仅限模拟账户的开关：跳过封存双门禁，直接用命令行家族/周期与配置参数；
            # 连接 MT5 后会强制校验 trade_mode==0（DEMO），真实账户一律拒绝。
            if args.family=='fixed_grid': parser.error('固定网格仅供研究比较，禁止启用（含模拟盘）')
            template={'family':args.family,'timeframe':args.timeframe,'params':dict(params)}
            if args.portfolio:
                accepted={asset:dict(template) for asset in symbols if weights.get(asset,0)>0}
                if not accepted: parser.error('组合权重中没有正权重品种')
            else:
                accepted={args.symbol:dict(template)}
            configuration['acceptance_bypassed']=True
        else:
            if args.family=='fixed_grid': parser.error('固定网格仅供研究比较，禁止实盘启用')
            decisions=json.loads(Path(args.acceptance).read_text(encoding='utf-8'))
            accepted=accepted_candidates(decisions,symbols,implementation_hash())
            if args.portfolio:
                accepted={asset:choice for asset,choice in accepted.items()
                          if configuration['selection'].get(asset)==choice}
                if not accepted:
                    send_alert('INFO','实盘门禁拒绝','没有同时通过封存经济与来源验收的组合候选，保持 Paper',
                               context={'mode':'live','portfolio':True},key='live-gate-rejected')
                    parser.error('没有同时通过封存经济与来源验收的组合候选，保持 Paper')
                for asset in accepted:
                    if weights.get(asset,0)<=0:
                        parser.error(f'{asset} 已通过验收但组合权重为 0，请先在配置中设置正权重')
            else:
                choice=accepted.get(args.symbol)
                if not choice or choice['family']!=args.family or choice['timeframe']!=args.timeframe:
                    send_alert('INFO','实盘门禁拒绝','该资产／策略／周期未通过封存经济与来源验收，保持 Paper',
                               context={'mode':'live','symbol':args.symbol,'family':args.family,
                                        'timeframe':args.timeframe},key='live-gate-rejected')
                    parser.error('该资产／策略／周期未通过封存经济与来源验收，保持 Paper')
                params=choice['params']
                settings=_strategy_settings(broker_symbol,magic,params)
            configuration['accepted_selection']=accepted
        fingerprint=hashlib.sha256(json.dumps(configuration,sort_keys=True).encode()).hexdigest()
        # 仅实盘分支加载 MT5；不调用旧 Security，不读取 .env 或策略密钥。
        import MetaTrader5 as mt5
        from inv.执行状态库 import ExecutionStateStore
        from inv.实盘适配 import MT5Adapter,LiveRunner
        names=('MT5_LOGIN','MT5_PASSWORD','MT5_SERVER')
        if not all(os.environ.get(name) for name in names): parser.error('需要 MT5_LOGIN、MT5_PASSWORD、MT5_SERVER 环境变量')
        if not mt5.initialize(login=int(os.environ['MT5_LOGIN']),password=os.environ['MT5_PASSWORD'],server=os.environ['MT5_SERVER']):
            send_alert('P0','MT5连接失败','MT5 初始化或登录失败；未输出账号、密码或服务器地址',
                       context={'mode':'live','symbol':args.symbol},key='mt5-initialize-failed')
            raise RuntimeError('MT5 登录失败；不输出账号或凭证')
        store=None
        try:
            if args.bypass_acceptance:
                bypass_account=mt5.account_info()
                if bypass_account is None: raise RuntimeError('无法读取账户信息，拒绝跳过验收运行')
                if int(getattr(bypass_account,'trade_mode',-1))!=0:
                    raise RuntimeError('--bypass-acceptance 仅允许 MT5 模拟账户（DEMO）；当前账户不是模拟账户，已拒绝')
            if not mt5.symbol_select(broker_symbol,True): raise RuntimeError('品种不可用，请核对公开品种映射')
            identity=hashlib.sha256((os.environ['MT5_LOGIN']+'@'+os.environ['MT5_SERVER']).encode()).hexdigest()[:16]
            if args.bypass_acceptance:
                # 旁路模式按「模拟盘/品种/周期/家族」隔离状态文件，方便在同一账户上逐条验证不同组合；
                # 仍使用独占锁，防止同一组合并发多进程。
                scope=f"模拟盘_{args.symbol}_{args.timeframe}_{args.family}" if not args.portfolio \
                    else f"模拟盘_组合_{args.timeframe}_{args.family}"
                state_path=Path('运行状态')/scope/f'账户_{identity}_执行状态.json'
            else:
                state_path=Path('运行状态')/f'账户_{identity}_执行状态.json'
            store=ExecutionStateStore(state_path,exclusive=True)
            prior=store.get('configuration_hash')
            if prior is not None and prior!=fingerprint:
                raise RuntimeError('运行配置与持久化状态不一致，请先核对已有持仓与状态后再迁移配置')
            store.set('configuration_hash',fingerprint)
            store.flush()
            adapter=MT5Adapter(mt5,store,enabled=True)
            metrics=MetricsRecorder()
            runners=[]
            if args.portfolio:
                # 按配置品种顺序处理，保证每策略 magic 与权重稳定；未通过验收的品种保持现金。
                for asset,asset_magic,weight,choice in live_portfolio_plan(config,accepted,weights):
                    name=symbols[asset]
                    if not mt5.symbol_select(name,True): raise RuntimeError('组合品种不可用')
                    parameters=choice['params']
                    if args.bypass_acceptance:
                        asset_magic=bypass_magic(config,asset,choice['family'])
                    asset_settings=_strategy_settings(name,asset_magic,parameters)
                    strategy=build_strategy(choice['family'],name,params=parameters)
                    runners.append(LiveRunner(mt5,adapter,strategy,asset_settings,timeframe=choice['timeframe'],
                                              policy=policy,allocation=weight,min_lot_fallback=args.bypass_acceptance,
                                              allow_other_magic=args.bypass_acceptance,metrics=metrics))
                if not runners: raise RuntimeError('锁定研究没有合格候选，组合保持现金')
            else:
                strategy=build_strategy(args.family,broker_symbol,params=params)
                # 单资产模式使用全部账户权益。
                runners=[LiveRunner(mt5,adapter,strategy,settings,timeframe=args.timeframe,policy=policy,allocation=1.0,
                                    min_lot_fallback=args.bypass_acceptance,allow_other_magic=args.bypass_acceptance,
                                    metrics=metrics)]
            start=time.monotonic()
            failures=0
            for i in range(args.cycles):
                if args.max_seconds and time.monotonic()-start>=args.max_seconds: break
                try:
                    for runner in runners:
                        print(json.dumps(runner.cycle(),ensure_ascii=False))
                    failures=0
                except (RuntimeError,ConnectionError) as exc:
                    failures+=1
                    print(f'运行暂停：{exc}')
                    if failures>=3 or i+1==args.cycles: raise
                    # 重连后仍须恢复状态并对账；未知订单不会因重连重发。
                    if mt5.account_info() is None:
                        mt5.shutdown()
                        if not mt5.initialize(login=int(os.environ['MT5_LOGIN']),password=os.environ['MT5_PASSWORD'],server=os.environ['MT5_SERVER']):
                            continue
                if i+1<args.cycles: time.sleep(args.interval)
        finally:
            if store is not None: store.close()
            mt5.shutdown()
        return 0
    if args.portfolio:
        from inv.组合验证 import portfolio_replay
        locked=json.loads(Path(args.selection_lock).read_text(encoding='utf-8'))
        selection={asset:choice for asset,choice in locked['selection'].items() if asset in symbols}
        history=aligned_history(args.history)
        start=max(d['start'] for d in locked['datasets'].values())
        end=min(d['seal_time'] for d in locked['datasets'].values())-1
        result=portfolio_replay(history,selection,start_time=start,end_time=end,spec_factory=public_spec,cost_factory=costs)
        save('组合运行验证.json',result)
        print(json.dumps({k:v for k,v in result.items() if k!='daily_equity'},ensure_ascii=False))
        return 0
    bars,_=aligned_history(args.history)[(args.symbol,args.timeframe)]
    bars=bars[:int(len(bars)*.8)]
    source='真实历史开发段，末20%未访问策略计算'
    features=strategy_features(args.family,bars,params)
    strategy=build_strategy(args.family,broker_symbol,features=features,params=params)
    engine=BacktestEngine(initial_equity=5000,risk_policy=policy,**costs(args.symbol))
    if args.mode=='paper':
        checkpoint=Path(args.checkpoint) if args.checkpoint else None
        if checkpoint and checkpoint.exists():
            payload=json.loads(checkpoint.read_text(encoding='utf-8'))
            if payload.get('configuration_hash')!=fingerprint:
                raise ValueError('Paper检查点配置不匹配，不能直接复用旧状态')
            session=TradingSession.restore(payload,engine,strategy,settings,public_spec(args.symbol))
        else:
            session=TradingSession(engine,strategy,settings,public_spec(args.symbol))
        for bar in bars:
            if session.last_time is None or bar.timestamp>session.last_time: session.on_bar(bar)
        if checkpoint:
            from inv.执行状态库 import ExecutionStateStore
            store=ExecutionStateStore(checkpoint)
            store.values={**session.checkpoint(),'configuration_hash':fingerprint}
            store.flush()
        result=session.result()
    else:
        result=engine.run(strategy,bars,settings,public_spec(args.symbol))
    payload=dict(mode=args.mode,source=source,asset=args.symbol,timeframe=args.timeframe,family=args.family,metrics=summary(result))
    save('运行验证.json',payload)
    print(json.dumps(payload,ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__': raise SystemExit(main())