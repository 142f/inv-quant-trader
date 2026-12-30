# scripts 辅助脚本

以下脚本用于离线验证与专项研究，**均需在仓库根目录运行**。它们不被 `inv-quant` 打包，也不会被 CI 自动执行。

| 脚本 | 用途 | 典型命令 | 产物 |
|---|---|---|---|
| `backtest_xau_btc.py` | XAU/BTC 只读历史回测（需已登录 MT5 终端） | `python scripts/backtest_xau_btc.py --xau-suffix .a --btc-suffix .a` | `reports/backtests/` |
| `性能验证.py` | 固定输入下校验 CVaR 数值一致性和性能 | `python scripts/性能验证.py` | `reports/改造验证/性能基准.json` |
| `压力验证.py` | 已持仓条件下的跳空、波动与成本冲击验证 | `python scripts/压力验证.py` | `reports/改造验证/压力测试.json` |
| `研究补充验证.py` | 开发段组合、成本归因和资产相关性验证 | `python scripts/研究补充验证.py --lock 第二轮研究.json` | `reports/改造验证/研究补充验证.json` |
| `唐奇安增强研究.py` | 海龟唐奇安 20/10、55/20 与趋势过滤增强多品种对照（含 3 折 Walk-Forward 与 1x/2x/3x 成本） | `python scripts/唐奇安增强研究.py --timeframe D1` | `reports/改造验证/唐奇安增强研究.json` |
| `模拟盘链路验证.py` | 账号验证：仅 DEMO 账户，最小手数走「市价开仓 → 改止损 → 平仓」闭环（不放开 live 门禁） | `py -3.10 scripts/模拟盘链路验证.py` | `运行状态/模拟盘验证/链路验证状态.json` |

说明：

- 脚本会自动把仓库根目录加入 `sys.path`，因此直接以文件路径运行时也能导入 `inv`、`core` 与根入口模块。
- 相对路径输出以当前工作目录为准；请从仓库根目录调用。
- 运行 `研究补充验证.py` 前，请确认 `reports/改造验证/第二轮研究.json` 存在，或通过 `--lock` 指定已存在的锁定研究文件。
- 这些脚本不参与封存哈希；修改它们不会使既有 `implementation_hash()` 失效，但仍应保持结果口径与 `策略研究.py` 一致。