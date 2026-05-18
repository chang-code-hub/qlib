# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import sys
import copy
from pathlib import Path
from typing import Iterable, Union

import fire
import numpy as np
import pandas as pd
from loguru import logger
from xtquant import xtdata

CUR_DIR = Path(__file__).resolve().parent
QLIB_DATA_DIR = Path.home() / ".qlib" / "qlib_data"
sys.path.append(str(CUR_DIR.parent.parent))

from dump_bin import DumpDataAll
from data_collector.base import BaseCollector, BaseNormalize, BaseRun, Normalize
from data_collector.utils import generate_minutes_calendar_from_daily


class QMTBase:
    INDEX_SECTORS = [
        # (代码, QMT板块名称, instruments文件名)
        ("000001.SH", "上证指数", "szzz"),
        ("399001.SZ", "深证成指", "szcz"),
        ("399006.SZ", "创业板指", "cybz"),
        ("000688.SH", "科创50", "kc50"),
        ("000300.SH", "沪深300", "csi300"),
        ("000905.SH", "中证500", "csi500"),
        ("000852.SH", "中证1000", "csi1000"),
        ("000906.SH", "中证800", "csi800"),
        ("000985.SH", "中证全指", "csiall"),
    ]
    all_indices = [s[0] for s in INDEX_SECTORS]


class QMTCollector(BaseCollector, QMTBase):
    def __init__(
        self,
        save_dir,
        start=None,
        end=None,
        interval="1d",
        max_workers=1,
        max_collector_count=2,
        delay=0,
        check_data_length=None,
        limit_nums=None,
        sector="沪深A股,沪深ETF,沪深指数",
    ):
        logger.info(
            f"QMTCollector init: save_dir={save_dir}, start={start}, end={end}, "
            f"interval={interval}, max_workers={max_workers}, max_collector_count={max_collector_count}, "
            f"delay={delay}, check_data_length={check_data_length}, limit_nums={limit_nums}, sector={sector}"
        )
        self.sector = sector
        super().__init__(
            save_dir=save_dir,
            start=start,
            end=end,
            interval=interval,
            max_workers=max_workers,
            max_collector_count=max_collector_count,
            delay=delay,
            check_data_length=check_data_length,
            limit_nums=limit_nums,
        )
        # QMT 接口使用 yyyyMMdd 格式
        self._qmt_start = self.start_datetime.strftime("%Y%m%d")
        self._qmt_end = self.end_datetime.strftime("%Y%m%d")

    def get_instrument_list(self):
        sectors = [s.strip() for s in self.sector.split(",")]
        stocks = []
        for sec in sectors:
            stocks.extend(xtdata.get_stock_list_in_sector(sec))
        stocks = sorted(set(stocks))
        symbols = self.all_indices + stocks
        logger.info(f"{self.sector} {len(stocks)}, 沪深指数 {len(self.all_indices)}")
        return symbols

    def normalize_symbol(self, symbol: str):
        # 000001.SZ -> sz000001
        code, exchange = symbol.split(".")
        return f"{exchange.lower()}{code}"

    def normalize_end_datetime(self, end_datetime):
        """覆盖默认 end：16点后取今天，否则取上一个已收盘的交易日"""
        if end_datetime is not None:
            return pd.Timestamp(str(end_datetime))

        now = pd.Timestamp.now(tz="Asia/Shanghai")
        if now.hour >= 16:
            return now.normalize().tz_localize(None)

        # 16点前，取上一个交易日
        start_str = (now - pd.Timedelta(days=14)).strftime("%Y%m%d")
        end_str = now.strftime("%Y%m%d")
        recent_dates = xtdata.get_trading_dates("SH", start_time=start_str, end_time=end_str)
        trading_days = [
            pd.Timestamp(ts, unit="ms", tz="UTC").tz_convert("Asia/Shanghai").tz_localize(None)
            for ts in recent_dates
        ]
        today = now.normalize().tz_localize(None)
        if today in trading_days and len(trading_days) >= 2:
            return trading_days[-2]
        elif trading_days:
            return trading_days[-1]
        return today

    def _download_qmt_data(self):
        """先将缺失数据批量下载到 QMT 本地缓存"""
        _remote_interval = "1m" if self.interval in ["1m", "1min"] else "1d"

        def _has_data(stock_code, check_time):
            # 分钟级数据 start_time == end_time 会返回空，end_time 需往后延一天
            end_time = (pd.Timestamp(check_time) + pd.Timedelta(days=1)).strftime("%Y%m%d") if _remote_interval == "1m" else check_time
            res = xtdata.get_local_data(
                field_list=["open", "suspendFlag"],
                stock_list=[stock_code],
                period=_remote_interval,
                start_time=check_time,
                end_time=end_time,
                count=1,
            )
            df = res.get(stock_code)
            if df is None or df.empty:
                return False
            if "open" not in df.columns or "suspendFlag" not in df.columns:
                return False
            if df["suspendFlag"].iloc[0] != 1 and np.isnan(df["open"].iloc[0]):
                return False
            return True

        # 获取 [_qmt_start, _qmt_end] 内的实际交易日，避免 start/end 本身不是交易日导致误判
        trading_dates = xtdata.get_trading_dates("SH", start_time=self._qmt_start, end_time=self._qmt_end)
        if not trading_dates:
            logger.info("该时间段内无交易日，无需下载")
            return
        first_day = pd.Timestamp(trading_dates[0], unit="ms", tz="UTC").tz_convert("Asia/Shanghai").strftime("%Y%m%d")
        last_day = pd.Timestamp(trading_dates[-1], unit="ms", tz="UTC").tz_convert("Asia/Shanghai").strftime("%Y%m%d")

        stocks_to_download = []
        for stock in self.instrument_list:
            # 如果 first_day 早于上市日期，用上市日期代替，避免新股误判为数据缺失
            check_first = first_day
            try:
                info = xtdata.get_instrument_detail(stock)
                open_date = info.get("OpenDate")
                if open_date and int(open_date) > 0 and int(open_date) > int(first_day):
                    check_first = str(open_date)
            except Exception:
                pass

            if _remote_interval == "1m":
                if not _has_data(stock, last_day):
                    stocks_to_download.append(stock)
            elif not _has_data(stock, check_first) or not _has_data(stock, last_day):
                stocks_to_download.append(stock)

        if not stocks_to_download:
            logger.info("没有需要补充的数据")
            return

        total = len(stocks_to_download)
        logger.info(f"补充 {total} 支股票/指数到 QMT 本地缓存")
        log_step = 1 if _remote_interval == "1m" else 100
        for index, symbol in enumerate(stocks_to_download):
            xtdata.download_history_data(
                symbol,
                period=_remote_interval,
                start_time=self._qmt_start,
                end_time=self._qmt_end,
                incrementally=True,
            )
            if index == (total - 1) or (index + 1) % log_step == 0:
                percentage = (index + 1.0) / total * 100.0
                logger.info(f"下载 {(index + 1)}/{total}({percentage:.2f}%)")

    def get_data(
        self, symbol: str, interval: str, start_datetime: pd.Timestamp, end_datetime: pd.Timestamp
    ) -> pd.DataFrame:
        _remote_interval = "1m" if interval in ["1m", "1min"] else "1d"
        start_str = start_datetime.strftime("%Y%m%d")
        end_str = end_datetime.strftime("%Y%m%d")

        res = xtdata.get_local_data(
            field_list=["time", "open", "high", "low", "close", "volume", "amount"],
            stock_list=[symbol],
            period=_remote_interval,
            start_time=start_str,
            end_time=end_str,
            count=-1,
            dividend_type="front_ratio",
        )

        # get_local_data 返回格式: {stock_code: DataFrame(columns=field_list)}
        df = res.get(symbol)
        if df is None or df.empty:
            return pd.DataFrame()

        # QMT 返回的毫秒时间戳是 UTC，需先转北京时间再格式化
        dt_utc = pd.to_datetime(df["time"].values, unit="ms", utc=True)
        dt_bj = dt_utc.tz_convert("Asia/Shanghai")

        df = pd.DataFrame(
            {
                "date": dt_bj,
                "open": df["open"].values,
                "high": df["high"].values,
                "low": df["low"].values,
                "close": df["close"].values,
                "volume": df["volume"].values,
                "amount": df["amount"].values,
            }
        )

        if _remote_interval == "1d":
            df["date"] = df["date"].dt.strftime("%Y-%m-%d")
        else:
            df["date"] = df["date"].dt.strftime("%Y-%m-%d %H:%M:%S")

        return df

    def save_instrument(self, symbol, df: pd.DataFrame):
        if df is None or df.empty:
            logger.warning(f"{symbol} is empty")
            return

        from qlib.utils import code_to_fname

        symbol = self.normalize_symbol(symbol)
        symbol = code_to_fname(symbol)
        instrument_path = self.save_dir.joinpath(f"{symbol}.csv")
        df["symbol"] = symbol

        if instrument_path.exists():
            try:
                old_df = pd.read_csv(instrument_path)
                if not old_df.empty and "date" in old_df.columns:
                    # 合并新旧数据，按日期去重（新数据优先），排序后保存
                    combined = pd.concat([old_df, df], ignore_index=True)
                    combined = combined.drop_duplicates(subset=["date"], keep="last")
                    combined = combined.sort_values("date").reset_index(drop=True)
                    combined.to_csv(instrument_path, index=False)
                    return
            except Exception:
                pass
            # 读取旧文件失败时，删除旧文件并用新数据覆盖
            instrument_path.unlink()

        df.to_csv(instrument_path, index=False)

    def collector_data(self):
        logger.info(
            f"collector_data start: interval={self.interval}, start={self.start_datetime}, "
            f"end={self.end_datetime}, sector={self.sector}, instrument_count={len(self.instrument_list)}"
        )
        # 先下载到 QMT 本地缓存
        self._download_qmt_data()
        # 再调用父类方法读取并保存 CSV
        super().collector_data()
        logger.info("collector_data done")


class QMTNormalize(BaseNormalize):
    COLUMNS = ["open", "close", "high", "low", "volume"]

    def __init__(self, date_field_name: str = "date", symbol_field_name: str = "symbol", **kwargs):
        super().__init__(date_field_name=date_field_name, symbol_field_name=symbol_field_name, **kwargs)

    @staticmethod
    def calc_change(df: pd.DataFrame, last_close: float) -> pd.Series:
        df = df.copy()
        _tmp_series = df["close"].ffill()
        _tmp_shift_series = _tmp_series.shift(1)
        if last_close is not None:
            _tmp_shift_series.iloc[0] = float(last_close)
        change_series = _tmp_series / _tmp_shift_series - 1
        return change_series

    def _get_calendar_list(self) -> Iterable[pd.Timestamp]:
        _interval = self.kwargs.get("interval", "1d")
        _remote_interval = "1m" if _interval in ["1m", "1min"] else "1d"
        _start = self.kwargs.get("start_datetime") or "20100101"
        _end = self.kwargs.get("end_datetime") or "20990101"
        timestamps_ms = xtdata.get_trading_dates("SH", start_time=_start, end_time=_end)
        # QMT 返回的毫秒时间戳是 UTC，需转北京时间后再 naive 化，与 source CSV 对齐
        daily_calendar = sorted(set(
            pd.Timestamp(ts, unit="ms", tz="UTC").tz_convert("Asia/Shanghai").tz_localize(None)
            for ts in timestamps_ms
        ))

        if _remote_interval == "1d":
            return daily_calendar

        return generate_minutes_calendar_from_daily(
            daily_calendar, freq="1min", am_range=("09:30:00", "11:29:00"), pm_range=("13:00:00", "14:59:00")
        )

    @staticmethod
    def normalize_qmt(
        df: pd.DataFrame,
        calendar_list: list = None,
        date_field_name: str = "date",
        symbol_field_name: str = "symbol",
        last_close: float = None,
    ):
        if df.empty:
            return df

        symbol = df.loc[df[symbol_field_name].first_valid_index(), symbol_field_name]
        columns = copy.deepcopy(QMTNormalize.COLUMNS)
        df = df.copy()
        df.set_index(date_field_name, inplace=True)
        df.index = pd.to_datetime(df.index)
        df = df[~df.index.duplicated(keep="first")]

        if calendar_list is not None:
            _start = pd.Timestamp(df.index.min()).normalize()
            _end = pd.Timestamp(df.index.max()).normalize() + pd.Timedelta(days=1)
            filtered_calendar = [c for c in calendar_list if _start <= c < _end]
            df = df.reindex(filtered_calendar)

        df.sort_index(inplace=True)
        df.loc[(df["volume"] <= 0) | np.isnan(df["volume"]), list(set(df.columns) - {symbol_field_name})] = np.nan

        df["change"] = QMTNormalize.calc_change(df, last_close)

        columns += ["change"]
        df.loc[(df["volume"] <= 0) | np.isnan(df["volume"]), columns] = np.nan

        df[symbol_field_name] = symbol
        df.index.names = [date_field_name]
        return df.reset_index()

    def normalize(self, df: pd.DataFrame) -> pd.DataFrame:
        df = self.normalize_qmt(df, self._calendar_list, self._date_field_name, self._symbol_field_name)
        return df


class QMTNormalize1d(QMTNormalize):
    pass


class QMTNormalize1min(QMTNormalize):
    pass


class Run(BaseRun):
    def __init__(self, source_dir=None, normalize_dir=None, max_workers=1, interval="1d"):
        if source_dir is None:
            source_dir = QLIB_DATA_DIR / ("source" if interval == "1d" else "source_1min")
        if normalize_dir is None:
            normalize_dir = QLIB_DATA_DIR / ("normalize" if interval == "1d" else "normalize_1min")
        logger.info(
            f"Run init: source_dir={source_dir}, normalize_dir={normalize_dir}, "
            f"max_workers={max_workers}, interval={interval}"
        )
        super().__init__(source_dir, normalize_dir, max_workers, interval)

    @property
    def collector_class_name(self):
        return "QMTCollector"

    @property
    def normalize_class_name(self):
        return f"QMTNormalize{self.interval.capitalize()}"

    @property
    def default_base_dir(self):
        return CUR_DIR

    def download_data(
        self,
        max_collector_count=2,
        delay=0,
        start=None,
        end=None,
        check_data_length=None,
        limit_nums=None,
        sector="沪深A股,沪深ETF,沪深指数",
    ):
        logger.info(
            f"download_data: max_collector_count={max_collector_count}, delay={delay}, start={start}, "
            f"end={end}, check_data_length={check_data_length}, limit_nums={limit_nums}, sector={sector}"
        )
        if self.interval == "1d" and pd.Timestamp(end) > pd.Timestamp(pd.Timestamp.now().strftime("%Y-%m-%d")):
            raise ValueError(f"end_date: {end} is greater than the current date.")

        super().download_data(
            max_collector_count=max_collector_count,
            delay=delay,
            start=start,
            end=end,
            check_data_length=check_data_length,
            limit_nums=limit_nums,
            sector=sector,
        )
        logger.info("download_data done")

    def normalize_data(self, date_field_name: str = "date", symbol_field_name: str = "symbol", **kwargs):
        logger.info(
            f"normalize_data: source_dir={self.source_dir}, normalize_dir={self.normalize_dir}, "
            f"date_field_name={date_field_name}, symbol_field_name={symbol_field_name}, kwargs={kwargs}"
        )
        _class = getattr(self._cur_module, self.normalize_class_name)
        yc = Normalize(
            source_dir=self.source_dir,
            target_dir=self.normalize_dir,
            normalize_class=_class,
            max_workers=self.max_workers,
            date_field_name=date_field_name,
            symbol_field_name=symbol_field_name,
            interval=self.interval,
            start_datetime=kwargs.get("start"),
            end_datetime=kwargs.get("end"),
            **kwargs,
        )
        yc.normalize()
        logger.info("normalize_data done")

    def dump_bin(
        self,
        qlib_dir: str = None,
        freq: str = None,
        exclude_fields: str = "symbol,date",
        max_workers: int = 16,
    ):
        """将 normalize 后的 CSV 转为 qlib bin 格式"""
        if qlib_dir is None:
            qlib_dir = (
                "~/.qlib/qlib_data/cn_data"
                if self.interval == "1d"
                else "~/.qlib/qlib_data/cn_data_1min"
            )
        logger.info(
            f"dump_bin: normalize_dir={self.normalize_dir}, qlib_dir={qlib_dir}, "
            f"freq={freq}, exclude_fields={exclude_fields}, max_workers={max_workers}"
        )
        _freq = freq or ("day" if self.interval == "1d" else "1min")
        _dump = DumpDataAll(
            data_path=self.normalize_dir,
            qlib_dir=qlib_dir,
            freq=_freq,
            max_workers=max_workers,
            date_field_name="date",
            symbol_field_name="symbol",
            exclude_fields=exclude_fields,
        )
        _dump.dump()
        logger.info("dump_bin done")

    @staticmethod
    def dump_index_instruments(qlib_dir: Union[str, list]):
        """为每个板块/指数生成成分股 instruments 文件

        支持传入单个路径或多个路径，会自动分发到对应的 instruments 目录。
        """
        if isinstance(qlib_dir, str):
            qlib_dirs = [qlib_dir]
        else:
            qlib_dirs = qlib_dir

        for qd in qlib_dirs:
            logger.info(f"dump_index_instruments: qlib_dir={qd}")
            path = Path(qd).expanduser().resolve()
            if path.name == "instruments":
                instruments_dir = path
            else:
                instruments_dir = path / "instruments"
            instruments_dir.mkdir(parents=True, exist_ok=True)

            # 读取 all.txt 获取每个 symbol 的 start/end
            all_txt = instruments_dir / "all.txt"
            symbol_dates = {}
            if all_txt.exists():
                with open(all_txt, "r", encoding="utf-8") as f:
                    for line in f:
                        parts = line.strip().split("\t")
                        if len(parts) >= 3:
                            symbol_dates[parts[0]] = (parts[1], parts[2])

            for _, sector_name, index_name in QMTBase.INDEX_SECTORS:
                try:
                    stocks = xtdata.get_stock_list_in_sector(sector_name)
                    if not stocks:
                        continue

                    out_path = instruments_dir / f"{index_name}.txt"

                    lines = []
                    for stock in sorted(stocks):
                        s_code, s_ex = stock.split(".")
                        qlib_symbol = f"{s_ex.upper()}{s_code}"
                        start, end = symbol_dates.get(qlib_symbol, ("2000-01-01", "2099-12-31"))
                        lines.append(f"{qlib_symbol}\t{start}\t{end}")

                    with open(out_path, "w", encoding="utf-8") as f:
                        f.write("\n".join(lines))

                    logger.info(f"{sector_name} ({index_name}): {len(stocks)} 只成分股写入 {out_path.name}")
                except Exception as e:
                    logger.warning(f"获取 {sector_name} 成分股失败: {e}")
        logger.info("dump_index_instruments done")


if __name__ == "__main__":
    fire.Fire(Run)
