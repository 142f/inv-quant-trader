# inv-quant-trader

> 面向 **BTC / XAU（MetaTrader 5）** 的量化交易系统：v0.1 主干三策略（动量 / 海龟唐奇安 / 突破过渡对照）、严格因果回测、封存研究验收、Paper 纸面会话与 MT5 实盘执行。
>
> 运行品种以 `config/公开运行配置.json` 的 `symbols` 为唯一事实来源，当前仅 **BTC、XAU**。ETH 已移出实盘/默认运行路径，仅保留历史研究数据与封存记录。
>
> 券商品种映射（Exness MT5 模拟盘实测）：`BTC -> BTCUSDm`、`XAU -> XAUUSDm`（券商品种名带 `m` 后缀）；换券商只需改 `symbols` 映射，不要改策略源码。实盘/模拟盘前需在 MT5 终端右上角开启“算法交易”（每次重启终端后会重置为关闭）。

> 更名说明：本项目原名 `inv`，现已更名为 **inv-quant-trader**（GitHub 仓库 `142f/inv-quant-trader`）。
> 为避免破坏封存验收绑定的 `implementation_hash()` 与既有导入，**Python 包名仍保留 `inv`**，`import inv` / `from inv...` 写法不变。

## 核心能力

- **v0.1 主干策略**（`inv/strategy/factory.py` 统一构造，`TRADING_FAMILIES`）：
  - `momentum`：动量突破 + ATR 止损止盈；
  - `turtle`：唐奇安通道 20/10（可配 55/20）、反向通道离场 + ATR 吊灯移动止损、无固定止盈；
  - `breakout`：唐奇安通道突破，`breakout_take_profit_mult` 默认 2.0（设 `None`/0 关闭固定止盈），暂留作 A/B 对照。
  - 旧策略 `行情自适应`（七类策略族）、`mean_reversion`、`grid_planner` 已归档至 `archive/inv/strategy/`，不再参与主干入口与新研究；详见 `docs/v0.1策略归档清单.md`。
- **严格因果回测**：`inv/backtest/` 按「当前闭合 K 线计算 → 下一根开盘执行」推进，含手续费、滑点、点差、资金费率、杠杆与回撤风控。
- **封存研究流程**：`策略研究.py` 分 `development`（滚动窗口选参）与 `finalize`（封存段一次验收、禁止覆盖）两阶段。
- **纸面 & 实盘执行**：`inv/交易会话.py` 支持可恢复的 Paper 检查点；`inv/实盘适配.py` 通过 MetaTrader5 执行，带执行状态库、幂等与对账。
- **旧版网格链路（冻结维护）**：`core/` 保留原 MT5 网格实盘执行器（`run.legacy_main`，入口 `python -m inv legacy`），仅修复安全缺陷、不新增功能；能力重叠、迁移映射与退役三步见 [`docs/旧链路退役边界.md`](docs/旧链路退役边界.md)。`scripts/backtest_xau_btc.py` 是另一个保留的只读历史回测入口。

## 目录结构

```text
inv-quant-trader/
├── inv/                       # 量化研究 / 回测 / 执行主包（import inv）
│   ├── strategy/              # v0.1 主干策略与工厂（momentum/turtle/breakout）
│   ├── backtest/              # 回测引擎、指标、参数优化、Walk-Forward
│   ├── domain/                # 领域模型与配置
│   ├── pipeline/              # 阶段流水线
│   ├── cli.py / __main__.py   # 统一命令行入口（python -m inv）
│   ├── doctor.py              # 环境自检
│   ├── paths.py               # 路径解析（历史行情目录等）
│   └── 交易会话.py / 实盘适配.py / 仓位风控.py / 组合验证.py / 历史行情.py 等
├── core/                      # 旧版网格实盘链路与研究基准（兼容保留）
├── archive/                   # 只归档不删除：core/strategy、inv/strategy 旧策略、旧策略测试
├── config/公开运行配置.json    # 公开运行配置（品种映射、参数、风控）
├── scripts/                   # 辅助脚本（从仓库根目录执行，见 scripts/README.md）
│   ├── backtest_xau_btc.py    # XAU/BTC 只读历史回测（需登录 MT5 终端）
│   ├── 性能验证.py             # CVaR 数值一致性与性能基准
│   ├── 压力验证.py             # 持仓状态下极端冲击验证
│   ├── 研究补充验证.py         # 开发段组合、成本归因与相关性验证
│   └── README.md              # 脚本用途、命令与产物位置
├── docs/
│   ├── demo.html              # 零外部依赖离线交互式演示页（双击即开）
│   ├── 项目结构说明.md         # 目录职责、路径契约与维护边界
│   ├── 旧链路退役边界.md        # core/ 冻结状态、能力重叠、迁移映射与退役步骤
│   └── archive/               # 历史评审与验收文档
├── 交易运行.py                 # 交易入口：paper / backtest / live
├── 策略研究.py                 # 研究入口：development / finalize（哈希绑定，禁止移动）
├── run.py                     # 兼容入口：main() 转发交易运行；legacy_main() 旧版网格
├── tests/                     # 离线回归测试（pytest / unittest）
├── reports/                   # 运行时生成的研究产出与验收结论（默认不入库）
├── logs/ / 运行状态/           # 运行时日志与实盘状态（默认不入库）
└── pyproject.toml             # 打包、依赖、pytest 配置
```

目录职责、路径契约和不可移动文件清单见 [`docs/项目结构说明.md`](docs/项目结构说明.md)。

## 环境要求与安装

- Python **3.10+**（已在 3.10.11 验证）
- 虚盘/研究与实盘统一安装：

```powershell
python -m pip install -r requirements.txt
# 或者可编辑安装（推荐，附带 inv-quant 命令；Linux/macOS 自动跳过 MetaTrader5）
python -m pip install -e ".[live,test]"
```

- 历史行情：默认读取同级仓库 `../inv-trend-platform/data`（兼容旧目录名 `../inv-trend-trading/data`）；可用 `--history <目录>` 或环境变量 `INV_HISTORY_DIR` 覆盖。

## 快速开始

```powershell
# 0) 环境自检：依赖、行情目录、运行配置、封存验收与实现哈希
python -m inv doctor

# 1) 纸面运行（默认模式，无账户、不下单，可续跑检查点）
python -m inv trade --mode paper --symbol BTC --timeframe D1 --family turtle
python -m inv trade --mode paper --symbol XAU --timeframe H4 --family trend --checkpoint 纸面XAU.json

# 2) 回测（按品种/周期/策略族，末 20% 封存段不参与）
python -m inv trade --mode backtest --symbol BTC --timeframe D1 --family breakout

# 3) BTC/XAU 组合回放（读取参数锁定研究，仅保留配置内品种）
python -m inv trade --portfolio

# 4) 策略研究（开发段选参 → 封存段验收）
python -m inv research --phase development --candidates 4
python -m inv research --phase finalize --lock 开发研究.json --output 封存验收.json

# 5) 旧版 MT5 网格执行器（core 链路，已冻结维护，需已登录 MT5 终端）
python -m inv legacy --cycles 1
```

> 旧链路启动时会在 stderr 打印弃用提示；其状态、保留入口、`core.X → inv.Y` 迁移映射与退役步骤见 [`docs/旧链路退役边界.md`](docs/旧链路退役边界.md)。

**兼容旧入口**：`python 交易运行.py ...`、`python 策略研究.py ...`、`python run.py ...` 用法不变。
安装后也可使用 `inv-quant doctor` 等价的 `inv-quant` 命令。

### 实盘（Live）门禁

Live 模式默认关闭，必须**同时**满足以下条件才会真正连接 MT5：

1. 显式传入 `--mode live --live-enabled`；
2. 环境变量 `MT5_LOGIN`、`MT5_PASSWORD`、`MT5_SERVER` 已设置；
3. `reports/改造验证/策略验收结论.json` 中该资产通过封存经济性与来源验收，且 `implementation_hash` 与当前源码一致；
4. `fixed_grid` 固定网格禁止实盘启用。

不满足任一条件将拒绝启动并保持 Paper。`运行状态/` 目录保存实盘执行状态，已在 `.gitignore` 中忽略。

> **当前状态（2026-12-30 品种收敛后）**：运行品种已收敛为 BTC、XAU。既有封存验收中 BTC H4 breakout 封存 −2.41%（经济与来源均未通过），XAU 开发段无合格候选；唯一通过双门禁的 ETH D1 breakout 已随 ETH 移出运行品种。因此 **BTC/XAU 目前均无实盘候选，系统处于 Paper/研究态**，Live 门禁保持关闭，未放宽任何验收阈值。要让 BTC/XAU 具备实盘资格，需验证并重跑研究（见 `docs/重构说明_品种收敛XAU_BTC与策略隔离_20261230.md`）。
>
> **账号验证（不绕过门禁）**：`py -3.10 scripts/模拟盘链路验证.py` 只在 DEMO 账户上按最小手数走「市价开仓 → 改止损 → 平仓」闭环，验证券商合约与订单回执，不进入交易入口、不改验收结论。使用前需在 MT5 终端开启“算法交易”（Ctrl+E）；开启后**正常关闭**（不是强杀进程）终端即可记住该开关，重启后保持开启。
>
> **模拟盘策略运行开关（仅 DEMO）**：`--bypass-acceptance` 跳过封存双门禁，用命令行 `--symbol/--timeframe/--family` 与配置 `parameters` 直接在模拟账户上跑策略；连接后强制校验 `account_info().trade_mode==0`，真实账户一律拒绝，`fixed_grid` 仍被禁止；状态文件按 `运行状态/模拟盘_<品种>_<周期>_<家族>/` 隔离，同一账户可分别验证多组组合；旁路模式按「品种×家族」派生独立 magic，趋势与网格在同一品种上互不接管持仓（仅对冲账户允许同品种多策略共存）。小资金自动适配：风险预算折算不足最小手数时允许以最小手数开仓，但该手数打到止损的亏损不得超过权益×`max_daily_loss`；当前配置 `max_leverage=5`、`max_asset_exposure=5`、`max_portfolio_exposure=5`，总敞口上限 5 倍杠杆。示例：`py -3.10 -m inv trade --mode live --symbol BTC --timeframe H4 --family trend --live-enabled --bypass-acceptance --cycles 1`。

## 封存验收与 implementation_hash（重要）

`策略研究.py::implementation_hash()` 会对以下参与策略结论的源码做哈希，外部验收结论按该哈希绑定：

- `inv/backtest/*.py`
- `inv/domain/*.py`
- `inv/strategy/*.py`
- `inv/交易会话.py`、`inv/仓位风控.py`、`inv/组合验证.py`、`inv/研究基准.py`、`inv/历史行情.py`
- `策略研究.py`

**修改以上任一文件都会使既有封存验收结论失效**（`python -m inv doctor` 会提示哈希不一致），必须重新完成开发段与封存段研究。日常工程化改动请避开这些文件。

## 配置说明

- `config/公开运行配置.json`：运行配置（`magic`、`symbols` 品种映射（运行品种唯一事实来源）、`portfolio_weights` 组合资金权重、`parameters` 默认参数、`risk` 风控阈值），内无密钥，可随仓库提交。每品种的实盘 magic = `magic` + 该品种在 `symbols` 中的序号；组合权重之和 ≤ 1，未分配部分保持现金，单资产模式使用全部权益（allocation=1.0）。
- 组合回放 `inv/组合验证.py::portfolio_replay` 与实盘共用权重与账户级口径：权重优先级为显式 `weights` > `config.portfolio_weights`（未传 config 时默认读取本文件）> 按入选资产等权；资产集合按 `config.symbols` 白名单过滤（ETH 默认不回放），每资产预算为 `initial_equity × 权重`，并按汇总 gross 评估组合敞口与近似共享保证金。返回 `asset_budget`（每资产预算 dict）、`budget_per_asset`、`weights`、`shared_margin_peak`、`portfolio_liquidation_count`、`policy` 等字段；旧的标量 `asset_budget=initial/3` 已改为 dict（全仓无外部断言引用）。
- `config/strategies.yaml`：旧版 `core/` 网格链路私有策略配置，属于敏感文件，请勿在外部传播；本地 `.secret.key`、`.env` 均已被 `.gitignore` 排除。

## 测试

```powershell
python -m pytest            # 默认仅收集 tests/，忽略 reports/logs/缓存目录
```

- CI：`.github/workflows/ci.yml` 在 `windows-latest` + Python 3.10/3.11 矩阵上安装 `.[live,test]`，运行 `pytest --cov=inv --cov-report=term-missing` 与 `ruff check inv tests`（规则仅基础语法/未定义名等，见 `pyproject.toml`）。
- 组合回放权重/共享保证金、HTML 报告可复现元数据、研究基准零/正常/单调输入等离线契约测试集中在 `tests/test_组合与工程化.py`，不依赖真实行情文件。
- 覆盖率配置见 `pyproject.toml` 的 `[tool.coverage.run]`/`[tool.coverage.report]`；本地未安装 `pytest-cov` 时可跳过覆盖率参数，不影响普通测试。
- 辅助验证脚本已统一迁入 `scripts/`，需在仓库根目录运行（例如 `python scripts/性能验证.py`）；各脚本用途与产物见 [`scripts/README.md`](scripts/README.md)。
- 运行期生成物统一放在 `reports/`、`logs/`、`运行状态/`，均已在 `.gitignore` 中忽略，不纳入版本库。

## 与 inv-trend-platform 的关系

- 两个独立仓库：`inv-trend-platform`（原名 `inv-trend-trading`）是趋势研究/监控平台；本项目是其下游，只读取其 `data/` 行情目录，反过来无依赖。
- 默认历史行情路径解析顺序见 `inv/paths.py`：环境变量 `INV_HISTORY_DIR` → 同级 `../inv-trend-platform/data` → 同级旧名 `../inv-trend-trading/data` → 旧默认值。