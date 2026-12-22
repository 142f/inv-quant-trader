# inv-quant-trader

> 面向 **BTC / ETH / XAU** 的量化交易系统：七类行情自适应策略、严格因果回测、封存研究验收、Paper 纸面会话与 MT5 实盘执行。

> 更名说明：本项目原名 `inv`，现已更名为 **inv-quant-trader**（GitHub 仓库 `142f/inv-quant-trader`）。
> 为避免破坏封存验收绑定的 `implementation_hash()` 与既有导入，**Python 包名仍保留 `inv`**，`import inv` / `from inv...` 写法不变。

## 核心能力

- **行情自适应策略**：`inv/strategy/行情自适应.py` 识别九类行情（`panic` / `breakout` / `strong_uptrend` / `strong_downtrend` / `high_volatility` / `low_volatility` / `weak_uptrend` / `weak_downtrend` / `range`），提供七类策略族：
  `fixed_grid`、`adaptive_grid`、`trend`、`breakout`、`mean_reversion`、`trend_grid`、`regime_adaptive`。
- **严格因果回测**：`inv/backtest/` 按「当前闭合 K 线计算 → 下一根开盘执行」推进，含手续费、滑点、点差、资金费率、杠杆与回撤风控。
- **封存研究流程**：`策略研究.py` 分 `development`（滚动窗口选参）与 `finalize`（封存段一次验收、禁止覆盖）两阶段。
- **纸面 & 实盘执行**：`inv/交易会话.py` 支持可恢复的 Paper 检查点；`inv/实盘适配.py` 通过 MetaTrader5 执行，带执行状态库、幂等与对账。
- **旧版网格链路**：`core/` 保留原 MT5 网格实盘执行器（`run.legacy_main`）。

## 目录结构

```text
inv-quant-trader/
├── inv/                       # 量化研究 / 回测 / 执行主包（import inv）
│   ├── strategy/              # 策略族与行情自适应
│   ├── backtest/              # 回测引擎、指标、参数优化、Walk-Forward
│   ├── domain/                # 领域模型与配置
│   ├── pipeline/              # 阶段流水线
│   ├── cli.py / __main__.py   # 统一命令行入口（python -m inv）
│   ├── doctor.py              # 环境自检
│   ├── paths.py               # 路径解析（历史行情目录等）
│   └── 交易会话.py / 实盘适配.py / 仓位风控.py / 组合验证.py / 历史行情.py 等
├── core/                      # 旧版网格实盘链路与研究基准（兼容保留）
├── config/公开运行配置.json    # 公开运行配置（品种映射、参数、风控）
├── scripts/                   # 辅助脚本（从仓库根目录执行，见 scripts/README.md）
│   ├── backtest_xau_btc.py    # XAU/BTC 只读历史回测（需登录 MT5 终端）
│   ├── 性能验证.py             # CVaR 数值一致性与性能基准
│   ├── 压力验证.py             # 持仓状态下极端冲击验证
│   ├── 研究补充验证.py         # 开发段组合、成本归因与相关性验证
│   └── README.md              # 脚本用途、命令与产物位置
├── docs/
│   ├── 项目结构说明.md         # 目录职责、路径契约与维护边界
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
python -m inv trade --mode paper --symbol BTC --timeframe D1 --family regime_adaptive
python -m inv trade --mode paper --symbol ETH --timeframe H4 --family trend --checkpoint 纸面ETH.json

# 2) 回测（按品种/周期/策略族，末 20% 封存段不参与）
python -m inv trade --mode backtest --symbol BTC --timeframe D1 --family breakout

# 3) 三资产组合回放（读取参数锁定研究）
python -m inv trade --portfolio

# 4) 策略研究（开发段选参 → 封存段验收）
python -m inv research --phase development --candidates 4
python -m inv research --phase finalize --lock 开发研究.json --output 封存验收.json

# 5) 旧版 MT5 网格执行器（core 链路，需已登录 MT5 终端）
python -m inv legacy --cycles 1
```

**兼容旧入口**：`python 交易运行.py ...`、`python 策略研究.py ...`、`python run.py ...` 用法不变。
安装后也可使用 `inv-quant doctor` 等价的 `inv-quant` 命令。

### 实盘（Live）门禁

Live 模式默认关闭，必须**同时**满足以下条件才会真正连接 MT5：

1. 显式传入 `--mode live --live-enabled`；
2. 环境变量 `MT5_LOGIN`、`MT5_PASSWORD`、`MT5_SERVER` 已设置；
3. `reports/改造验证/策略验收结论.json` 中该资产通过封存经济性与来源验收，且 `implementation_hash` 与当前源码一致；
4. `fixed_grid` 固定网格禁止实盘启用。

不满足任一条件将拒绝启动并保持 Paper。`运行状态/` 目录保存实盘执行状态，已在 `.gitignore` 中忽略。

## 封存验收与 implementation_hash（重要）

`策略研究.py::implementation_hash()` 会对以下参与策略结论的源码做哈希，外部验收结论按该哈希绑定：

- `inv/backtest/*.py`
- `inv/domain/*.py`
- `inv/strategy/*.py`
- `inv/交易会话.py`、`inv/仓位风控.py`、`inv/组合验证.py`、`inv/研究基准.py`、`inv/历史行情.py`
- `策略研究.py`

**修改以上任一文件都会使既有封存验收结论失效**（`python -m inv doctor` 会提示哈希不一致），必须重新完成开发段与封存段研究。日常工程化改动请避开这些文件。

## 配置说明

- `config/公开运行配置.json`：运行配置（`magic`、`symbols` 品种映射、`parameters` 默认参数、`risk` 风控阈值），内无密钥，可随仓库提交。
- `config/strategies.yaml`：旧版 `core/` 网格链路私有策略配置，属于敏感文件，请勿在外部传播；本地 `.secret.key`、`.env` 均已被 `.gitignore` 排除。

## 测试

```powershell
python -m pytest            # 默认仅收集 tests/，忽略 reports/logs/缓存目录
```

- CI：`.github/workflows/ci.yml` 在 `windows-latest` + Python 3.10 上运行 `python -m pytest`。
- 辅助验证脚本已统一迁入 `scripts/`，需在仓库根目录运行（例如 `python scripts/性能验证.py`）；各脚本用途与产物见 [`scripts/README.md`](scripts/README.md)。
- 运行期生成物统一放在 `reports/`、`logs/`、`运行状态/`，均已在 `.gitignore` 中忽略，不纳入版本库。

## 与 inv-trend-platform 的关系

- 两个独立仓库：`inv-trend-platform`（原名 `inv-trend-trading`）是趋势研究/监控平台；本项目是其下游，只读取其 `data/` 行情目录，反过来无依赖。
- 默认历史行情路径解析顺序见 `inv/paths.py`：环境变量 `INV_HISTORY_DIR` → 同级 `../inv-trend-platform/data` → 同级旧名 `../inv-trend-trading/data` → 旧默认值。