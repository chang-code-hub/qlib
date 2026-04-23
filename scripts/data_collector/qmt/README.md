# Collect Data From Mini-QMT

> 该 collector 通过 [Mini-QMT](https://www.thinktrader.net/) 的 `xtquant` 接口获取 A 股历史行情数据，并转换为 qlib 格式。
>
> **前提条件**：已安装 QMT 客户端（极简模式），且 `xtquant` 包可用。

## Requirements

```bash
pip install -r requirements.txt
```

> `xtquant` 由 QMT 客户端提供，不在 PyPI 上，无需通过 pip 安装。确保 QMT 极简模式已启动即可。

## 数据流程

整体分为三步：

1. **download_data**：从 QMT 本地缓存下载/读取原始数据，保存为 CSV
2. **normalize_data**：标准化数据（计算 change、对齐交易日历等）
3. **dump_bin**：将标准化后的 CSV 转换为 qlib 的 `.bin` 格式

---

## Collector Data

### 1. Download

下载原始数据到 `source_dir`（日频默认 `~/.qlib/qlib_data/source/`，分钟级默认 `~/.qlib/qlib_data/source_1min/`）。

```bash
# 日线数据（全部 A 股 + 主要指数）
python scripts/data_collector/qmt/collector.py download_data --interval 1d

# 分钟线数据
python scripts/data_collector/qmt/collector.py download_data --interval 1min

# 指定板块（如科创50，快速调试）
python scripts/data_collector/qmt/collector.py download_data --interval 1d --sector 科创50 --limit_nums 20

# 指定时间范围
python scripts/data_collector/qmt/collector.py download_data --interval 1d --start 2020-01-01
```

**参数说明：**

| 参数 | 说明 | 默认值 |
|---|---|---|
| `source_dir` | 原始数据保存目录 | 日频:`~/.qlib/qlib_data/source/`, 分钟:`~/.qlib/qlib_data/source_1min/` |
| `interval` | 频率，`1d` 或 `1min` | `1d` |
| `start` | 开始日期（含） | 日线:`2010-01-01`, 分钟:`2020-01-01` |
| `end` | 结束日期（不含） | 明天 |
| `sector` | QMT 板块名称 | `沪深A股` |
| `limit_nums` | 限制股票数量（调试用） | `None` |
| `max_workers` | 并发数 | `1` |

> **注意**：QMT 的数据下载是同步阻塞的，`max_workers > 1` 可能会导致 QMT 接口不稳定，建议保持默认。

### 2. Normalize

对原始 CSV 进行标准化处理，输出到 `normalize_dir`（日频默认 `~/.qlib/qlib_data/normalize/`，分钟级默认 `~/.qlib/qlib_data/normalize_1min/`）。

```bash
# 日线标准化
python scripts/data_collector/qmt/collector.py normalize_data --interval 1d

# 分钟线标准化
python scripts/data_collector/qmt/collector.py normalize_data --interval 1min
```

### 3. Dump Bin

将标准化后的数据转为 qlib 可用的 `.bin` 格式。

```bash
# 日线转 bin（默认输出到 ~/.qlib/qlib_data/cn_data）
python scripts/data_collector/qmt/collector.py dump_bin --freq day

# 分钟线转 bin（默认输出到 ~/.qlib/qlib_data/cn_data_1min）
python scripts/data_collector/qmt/collector.py dump_bin --interval 1min --freq 1min

# 指定输出目录
python scripts/data_collector/qmt/collector.py dump_bin \
    --qlib_dir /custom/path/to/qlib_data --freq day
```

### 4. Dump Index Instruments

为每个板块/指数生成成分股 instruments 文件（如 `csi300.txt`、`csi500.txt` 等），供 `D.instruments("csi300")` 使用。

```bash
# 默认使用 ~/.qlib/qlib_data/cn_data
python scripts/data_collector/qmt/collector.py dump_index_instruments

# 指定目录
python scripts/data_collector/qmt/collector.py dump_index_instruments \
    --qlib_dir ~/.qlib/qlib_data/cn_data
```

生成的文件：
- `instruments/csi300.txt` — 沪深300成分股
- `instruments/csi500.txt` — 中证500成分股
- `instruments/csi1000.txt` — 中证1000成分股
- `instruments/csi800.txt` — 中证800成分股
- `instruments/csiall.txt` — 中证全指成分股
- `instruments/sh000001.txt` — 上证指数成分股
- `instruments/sh000688.txt` — 科创50成分股
- `instruments/sz399001.txt` — 深证成指成分股
- `instruments/sz399006.txt` — 创业板指成分股

### 完整示例

```bash
# 下载科创50的日线数据（快速验证）
python scripts/data_collector/qmt/collector.py download_data \
    --interval 1d --start 2024-01-01 --end 2024-03-01 \
    --sector 科创50 --limit_nums 20

# 标准化
python scripts/data_collector/qmt/collector.py normalize_data --interval 1d

# 转 bin（输出到 ~/.qlib/qlib_data/cn_data）
python scripts/data_collector/qmt/collector.py dump_bin --freq day

# 使用 qlib 加载验证
python -c "
import qlib
from qlib.data import D
qlib.init(provider_uri='~/.qlib/qlib_data/cn_data')
print(D.features(D.instruments('all'), ['\$close'], freq='day').head())
"
```

---

## VSCode 调试

项目已配置好 `launch.json`，可直接在 VSCode 中按 `F5` 调试：

| 配置名 | 说明 |
|---|---|
| `QMT: download_data 1d` | 下载日线 |
| `QMT: download_data 1min` | 下载分钟线 |
| `QMT: normalize_data 1d` | 日线标准化 |
| `QMT: normalize_data 1min` | 分钟线标准化 |
| `QMT: dump_bin 1d` | 日线转 bin |
| `QMT: dump_bin 1min` | 分钟线转 bin |
| `QMT: download_data 科创50 1d (快速)` | 科创50快速调试 |
