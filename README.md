# 国际黄金 (XAU/USD) & 银行积存金 (Au99.99) 量化策略研发与实时盯盘工作台 (V3.1)

零第三方依赖（纯 Python 3 标准库 + `sqlite3` WAL 模式），支持**一键切换「🌍 国际伦敦金 ($/盎司 · 4H波段 V3)」与「🏦 银行积存金 (¥/克 · 1D牛熊长拿 · 买0%/卖0.5%)」双工作台**，覆盖 **23.6 年纯净伦敦金 Bid/Ask 回测 + 23 年上海金 Au99.99 人民币克价回测**、**宏观因子与方案 A 核弹新闻风控**、**独立持久化状态机静音盯盘**以及**一键 WAL 热备跨机迁移**。

---

## 一、核心模块结构

- `storage.py`：**SQLite 行情与备份底座（`data/market.db`）**
  - WAL 并发安全，按 `(source, interval, open_ts)` 单源隔离，严禁跨源混拼；
  - 支持 `NY 17:00` 美东夏冬令时标准日切（消灭周日残缺日线）、`4H` 完整桶校验（`bar_count >= 3`）以及原生保存真实历史 `Bid/Ask` OHLC；
  - 内置 **WAL 在线热备打包**（`storage.py backup`，无需停服）与 K 线/宏观 CSV 导出。
- `data_feed.py`：单源实时行情拉取与历史回填模块
  - 国际金实时单源：`sina_xau`（`15m / 1h / 4h`）+ `eastmoney_xau`（`1d`，已对齐美东 `17:00` 日切收盘）
  - 国内人民币克价单源：`sge_au9999`（上海黄金交易所 `Au99.99` 东财主源 + 华尔街见闻兜底，覆盖 `2004–2026` 23 年 `5,581` 根日线，单位 `元/克`）
  - 23.6 年研究库：`dukascopy_xau`（`2003-05-05 ~ 2026-12-07` 纯净伦敦现货金 Bid+Ask，`1H` 142,537 根 / `4H` 35,281 根 / `1D` 6,111 根）
- `macro_feed.py`：**宏观三锚与双源财经日历 + 方案 A 新闻门控**
  - 宏观三锚（国内直连秒开）：美元指数 `DXY`（新浪）、10 年美债收益率 `US10Y`（华尔街见闻 / FRED 兜底）、2 年美债收益率 `US2Y`（美联储政策锚），自动计算相对 MA20 顺逆风评级与黄金 20 日滚动相关性；
  - 财经日历双源（华尔街见闻近14天历史+未来14天 + Forex Factory 本周官方 JSON），自动持久化归档至 SQLite `macro_events` 表；
  - **方案 A 实时风控**：对 Tier-1 核弹级美元数据（非农 NFP / CPI / Core PCE / FOMC 利率决议与鲍威尔发布会），空仓时公布前 2h ~ 后 1h 自动拦截新开仓；持仓时绝不自动收紧止损防插针，仅提前 1h 发静音预警提醒人工复核浮盈。
- `strategy.py`：**V3.1 双模式策略规则与参数配置**
  - **国际伦敦金模式 (`trend_breakout`)**：`4H` 顺势突破（3 根突破窗口防踏空）+ 仅做多 + 默认关闭 `1D` 过滤（`mtf_filter=False`，代码/看板/文档统一）+ 宽初损 `3.0×ATR` + 保本 `1.6×ATR` + 独立吊灯 `2.0×ATR` + `tp=0` 不封顶；
  - **🏦 银行积存金模式 (`jicunjin_1d`)**：上海金 `Au99.99` `1D` 日线牛熊长拿（`EMA(50, 150)` + 慢线斜率 + `1.0%` 防抖缓冲带，年均卖 ~0.6 次，入库自动清洗乌龙错价影线）、支持非对称费率（买 `0.0%` / 卖 `0.5%`）、3 档仓位上限（`100% / 65% / 45%`）与牛市专属 `EMA20` 0 费回踩定投提示。
- `backtest.py`：**机构级回测与统计验证引擎**
  - 支持真实历史 `Bid/Ask` 变动点差撮合（`use_bid_ask=True`）、非对称百分比费率、两大体检指标（`total_fees_usd` 累计手续费 & `max_underwater_days` 最长水下不赚钱天数）、`eval_start_ts` 预热隔离、`now_ts` 未收盘 K 线禁开仓、`settle_at_end` 窗口期末结算与保守盘中最大回撤；
  - 内置：滚动 Walk-Forward（支持 `sl_grid × trail_grid` 按 Calmar 高原选参）、嵌套滚动 Walk-Forward（结构选择进样本外）、蒙特卡洛随机入场基准、环形 Block Bootstrap 置信区间与 Bailey & López de Prado Deflated Sharpe Ratio（DSR）。
- `live_server.py` & `build_dashboard.py`：**双市场二合一本地实时看板（`http://127.0.0.1:8765`）+ 独立状态机静音盯盘**
  - 顶部一键切换 **🌍 国际伦敦金模式** 与 **🏦 银行积存金模式**（直接展示「当前国内金价 ¥/克 ｜ 牛熊防守线 EMA150 ｜ 安全垫元/克」与 0 费定投提示点，且牛熊判定严格锚定已收盘日线防盘中闪烁），直连 Python `/api/backtest` 绝不静默降级；
  - 持仓状态独立持久化至 `data/monitor_state.json`，支持增量 `last_checked_closed_ts` 游标与休眠 30 分钟过期信号拦截，Mac 桌面通知完全静音。
- `test_engine.py`：**15 项全自动回归测试**（覆盖 4H 状态机 100% 逐笔一致性、未收盘触损平仓、方案 A 新闻拦截、NY 17:00 聚合、真实 Bid/Ask、银行积存金真实费率与 0 费定投、3 根突破窗口与东财 1D 日切对齐、跨平台 SSL 与状态文件容灾）。
- `research_v3_frontier.py` / `research_audit_v2.py` / `run_analysis.py`：23.6 年多维严谨核验与消融研究脚本。
- `STRATEGY_DOC.md`：策略数学规则、参数速查与完整 V1 → V3 迭代记录。

---

## 二、常用命令

```bash
# 1. 启动本地实时看板 (http://127.0.0.1:8765) + 后台 4H 静音盯盘服务
python3 live_server.py --port 8765

#    防 Mac 休眠挂机启动
caffeinate -i python3 live_server.py --port 8765

# 2. 运行全部 15 项自动化回归测试
python3 test_engine.py

# 3. 查看 SQLite 库内各单源分区统计
python3 storage.py info

# 4. WAL 在线热备并生成一键跨机迁移包 (.tar.gz，约 13 MB，无需停服)
python3 storage.py backup
#    (连同原始导入 CSV 一起打包并自定义输出路径)
python3 storage.py backup --include-raw --out ~/Desktop/gold-quant-full.tar.gz

# 5. 导出 K 线或宏观数据为通用 CSV
python3 storage.py export-csv --source dukascopy_xau --interval 4h --out export_4h.csv
python3 storage.py export-macro --table events --out macro_events.csv
python3 storage.py export-macro --table series --out macro_series.csv

# 6. 运行 V3 23.6年完整核验（双成本口径 + 21年Calmar滚动WF + 随机对照 + Bootstrap + DSR）
python3 research_v3_frontier.py
```

---

## 三、备份、跨机迁移与数据补齐指南

### 3.1 一键安全热备（推荐，无需停服）

由于本地数据库 `data/market.db` 开启了 SQLite **WAL 并发模式**，**切勿在服务运行中直接拖拷 `data/market.db`**（最近写入可能停留在临时 `-wal` 日志里导致漏数，也切勿把运行中的 `data/` 目录直接放进 iCloud/Dropbox 实时同步）。

请统一使用内置热备命令（底层调用 `sqlite3.Connection.backup()` 并自动执行 `PRAGMA integrity_check`）：

```bash
# 默认输出至 backups/gold-quant-backup-YYYYMMDD-HHMMSS.tar.gz（约 13.5 MB）
python3 storage.py backup

# 可选：连同 data/raw_imports/ 原始历史 CSV 一起打包并指定输出路径
python3 storage.py backup --include-raw --out ~/Desktop/gold-quant-full.tar.gz
```

每个备份包内含：全部代码、文档、`dashboard.html`、热备校验通过的 `data/market.db`、实盘状态机 `data/monitor_state.json`、弹窗日志 `data/alerts.log` 以及独立说明文件 `RESTORE_GUIDE.txt`。

---

### 3.2 迁移到新电脑

- **场景 A（GitHub 克隆一键部署，推荐）**：
  ```bash
  git clone https://github.com/jeanyan666/Gold_Investment_Trading_Workbench.git
  cd Gold_Investment_Trading_Workbench
  # 解压仓库内置的 WAL 热备数据（还原 data/market.db，含 23.6年伦敦金 + 23年上海金 Au99.99）
  tar -xzf backups/gold-quant-latest.tar.gz --strip-components=1 gold-quant/data
  python3 live_server.py --port 8765
  ```
  浏览器打开 `http://127.0.0.1:8765` 即可原样接续全部 23.6 年研究数据、宏观日历归档与实时状态机。

- **场景 A2：离线拷贝备份包从零部署（无需 Git）**
  将 `backups/gold-quant-backup-*.tar.gz` 拷到任意安装 Python 3.9+ 的 Mac / Linux / Windows 电脑：
  ```bash
  tar -xzf gold-quant-backup-YYYYMMDD-HHMMSS.tar.gz
  cd gold-quant
  python3 live_server.py --port 8765
  ```

- **场景 B：合并到另一台电脑已有的 `market.db`（保留两边数据、自动去重）**
  1. 先停掉目标电脑的 `live_server.py`；
  2. 若只需**直接覆盖**：用热备包里的 `data/market.db` 覆盖目标库，并删除旧的 `data/market.db-wal` / `data/market.db-shm`；
  3. 若需**无损合并**：将热备出来的库改名放至 `data/import_src.db`，执行：
     ```bash
     sqlite3 data/market.db "
       ATTACH DATABASE 'data/import_src.db' AS src;
       INSERT OR IGNORE INTO bars SELECT * FROM src.bars;
       INSERT OR IGNORE INTO macro_events SELECT * FROM src.macro_events;
       INSERT OR IGNORE INTO macro_series SELECT * FROM src.macro_series;
       DETACH DATABASE src;
     "
     ```

- **场景 C：仅搬运数据文件或单表 CSV**
  - 只搬全部历史与宏观数据：拿热备包里的 **`data/market.db`** 单文件即可（若当下持有仓位，一并带上 `data/monitor_state.json`）；
  - 导出/导入单个数据源 CSV：
    ```bash
    python3 storage.py export-csv --source sina_xau --interval 4h --out sina_4h.csv
    python3 storage.py import-csv --file sina_4h.csv --source sina_xau --interval 4h --tz 8
    ```

---

### 3.3 停机间隔自动补齐说明

新电脑启动 `live_server.py` 后，实盘与宏观源会自动增量补齐停机期间缺失的数据（按主键去重）：

| 数据源 / 周期 | 启动自动补齐 | 最大无缺口间隔 |
| :--- | :---: | :--- |
| **`sina_xau` `4H`（实盘主力）** | ✅ | **约 7.5 个月以内**（单次拉取最新 ~1,023 根） |
| `sina_xau` `1H` / `15m` | ✅ | 约 **2 个月** / **14 天** 以内 |
| `eastmoney_xau` `1D` | ✅ | 约 **4 年** 以内 |
| `sge_au9999` `1D`（银行积存金人民币克价） | ✅ | **全历史 23 年**（单次直拉 2004 至今） |
| 宏观三锚（`DXY / US10Y / US2Y`） | ✅ | 约 **6 个月** 以内 |
| 财经日历（`macro_events`） | ✅ | 过去 **14 天** + 未来 14 天 |
| 研究库 `dukascopy_xau` | ❌（离线研究库） | 不影响实盘，需要更新时重新导入 CSV 即可 |

> 停机期间错过的历史买点（收盘超过 `30` 分钟）会被过期保护机制自动跳过，绝不追单；若带着持仓搬家，补齐 `4H` K 线后状态机会逐根核对止损与保本/吊灯推进。
