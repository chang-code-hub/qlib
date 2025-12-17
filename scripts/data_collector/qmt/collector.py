import abc
import math
import sys
import copy
import time
from datetime import datetime, timezone, timedelta
import importlib
from abc import ABC
import multiprocessing
from pathlib import Path
from typing import Iterable, List

import fire
import requests
import numpy as np
import pandas as pd
from loguru import logger
from xtquant import xtdata
from dateutil.tz import tzlocal

import qlib
from qlib.data import D
from qlib.tests.data import GetData
from qlib.utils import code_to_fname, fname_to_code, exists_qlib_data
from qlib.constant import REG_CN as REGION_CN
import os

CUR_DIR = Path(__file__).resolve().parent
sys.path.append(str(CUR_DIR.parent.parent))


#
# from dump_bin import DumpDataUpdate
# from data_collector.base import BaseCollector, BaseNormalize, BaseRun, Normalize
# from data_collector.utils import (
#     deco_retry,
#     get_calendar_list,
#     get_hs_stock_symbols,
#     get_us_stock_symbols,
#     get_in_stock_symbols,
#     get_br_stock_symbols,
#     generate_minutes_calendar_from_daily,
#     calc_adjusted_price,
# )


class QMTBase(abc.ABC):
    all_indices = [
        # 大盘综合指数
        '000001.SH',  # 上证指数
        '399001.SZ',  # 深证成指
        '399006.SZ',  # 创业板指
        '000688.SH',  # 科创50

        # 沪深300系列
        '000300.SH',  # 沪深300
        '000905.SH',  # 中证500
        '000852.SH',  # 中证1000
        '000906.SH',  # 中证800
        '000985.SH',  # 中证全指
    ]

    INTERVAL_1min = "1min"
    INTERVAL_1d = "1d"
    DEFAULT_START_DATETIME_1D = '20100101'
    DEFAULT_START_DATETIME_1MIN = '20200101'
    DEFAULT_END_DATETIME_1D = pd.Timestamp(datetime.now() + pd.Timedelta(days=1)).date().strftime('%Y%m%d')
    DEFAULT_END_DATETIME_1MIN = DEFAULT_END_DATETIME_1D

    def __init__(
            self,
            start=None,
            end=None,
            interval="1d",
    ):
        if end == None:
            if interval == "d":
                end = self.DEFAULT_END_DATETIME_1D
            else:
                end = self.DEFAULT_END_DATETIME_1MIN

        if start == None:
            if interval == "d":
                start = self.DEFAULT_START_DATETIME_1D
            else:
                start = self.DEFAULT_START_DATETIME_1MIN
        self.start_datetime = start
        self.end_datetime = end
        self.interval = interval
        self.instrument_list = sorted(set(self.get_instrument_list()))

    def get_instrument_list(self) -> Iterable[str]:
        stocks = xtdata.get_stock_list_in_sector('沪深A股');
        symbols = self.all_indices + stocks
        logger.info(f"沪深A股 {len(stocks)}, 沪深指数 {len(self.all_indices)}")
        return symbols

    def get_calendar_list(self) -> Iterable[str]:
        timestamps_ms = xtdata.get_trading_dates('SH', start_time=self.start_datetime, end_time=self.end_datetime)

        # 创建UTC+8时区
        china_tz = timezone(timedelta(hours=8))

        # 批量转换
        result = [
            datetime.fromtimestamp(ts / 1000, tz=china_tz).strftime('%Y%m%d')
            for ts in timestamps_ms
        ]
        # 获取转换后的数组
        return result


class QMTCollector(QMTBase, ABC):
    def __init__(
            self,
            start=None,
            end=None,
            interval="1d",
    ):
        super(QMTCollector, self).__init__(start, end, interval)
        self.mini_symbol_map = {}

    @property
    def _timezone(self):
        return "Asia/Shanghai"

    def download_qmt_data(self, symbols, interval, start, end):
        interval = "1m" if interval in ["1m", "1min"] else interval
        interval = "1d" if interval in ["1day", "1d"] else interval
        dates = self.get_calendar_list()
        last_date = dates[-1]

        stocks_to_download = []
        for stock in symbols:
            res = xtdata.get_local_data(field_list=['open', 'suspendFlag'], stock_list=[stock], period=interval,
                                        start_time=last_date,
                                        end_time=last_date,
                                        count=1)
            df = res.get(stock)
            if (df is None
                    or df.empty):
                stocks_to_download.append(stock)
            elif ('open' not in df.columns
                  or 'suspendFlag' not in df.columns
                  or (df['suspendFlag'].iloc[0] != 1 and math.isnan(df['open'].iloc[0]))):
                stocks_to_download.append(stock)

                # 如果没有需要下载的股票，直接返回
        if not stocks_to_download:
            logger.info("没有需要补充的数据")
            return

        total = len(stocks_to_download)
        logger.info(f"补充 {total} 股票数据")
        log_step = 1 if interval == '1m' else 100
        for index, symbol in enumerate(stocks_to_download):
            xtdata.download_history_data(symbol,
                                         period=interval,
                                         start_time=start,
                                         end_time=end,
                                         # callback=None,
                                         incrementally=False)
            if index == (total - 1) or (index + 1) % log_step == 0:
                percentage = (index + 1.0) / total * 100.0
                logger.info(f"下载 {(index + 1)}/{total}({percentage:.2f}%)")

    def collector_data(self):

        _instrument_list = self.instrument_list
        _remote_interval = "1m" if self.interval == self.INTERVAL_1min else self.interval

        self.download_qmt_data(
            _instrument_list,
            interval=_remote_interval,
            start=self.start_datetime,
            end=self.end_datetime,
        )


class QMTNormalize(QMTBase, ABC):

    def __init__(
            self,
            start=None,
            end=None,
            interval="1d",
            output_dir='./qlib_data'
    ):
        super(QMTNormalize, self).__init__(start, end, interval)
        self.output_dir = output_dir

    @staticmethod
    def calc_change(df: pd.DataFrame, last_close: float) -> pd.Series:
        df = df.copy()
        _tmp_series = df["close"].ffill()
        _tmp_shift_series = _tmp_series.shift(1)
        if last_close is not None:
            _tmp_shift_series.iloc[0] = float(last_close)
        change_series = _tmp_series / _tmp_shift_series - 1
        return change_series

    def normalize(self) -> pd.DataFrame:
        # normalize
        symbols = self.get_calendar_list()

        # 获取数据
        data_dict = {}
        for symbol in symbols:
            data = xtdata.get_market_data(
                field_list=['open', 'high', 'low', 'close', 'volume', 'amount'],
                stock_list=[symbol],
                period=self.interval,
                start_time=self.start_datetime,
                end_time=self.end_datetime,
                count=-1
            )
            data_dict[symbol] = pd.DataFrame({
                '$open': data['open'].flatten(),
                '$high': data['high'].flatten(),
                '$low': data['low'].flatten(),
                '$close': data['close'].flatten(),
                '$volume': data['volume'].flatten(),
                '$amount': data['amount'].flatten()
            }, index=data['time'])

    def convert_to_qlib_format(self, data_dict):
        """
        将QMT数据转换为QLib格式
        """
        # 创建目录结构
        calendar_dir = os.path.join(self.output_dir, 'calendars')
        features_dir = os.path.join(self.output_dir, 'features')
        os.makedirs(calendar_dir, exist_ok=True)
        os.makedirs(features_dir, exist_ok=True)

        all_dates = set()

        # 处理每个股票
        for symbol, df in data_dict.items():
            # 处理股票代码格式
            qlib_symbol = symbol.replace('.', '_')  # 000001.SZ -> 000001_SZ

            # 创建股票目录
            stock_dir = os.path.join(features_dir, qlib_symbol)
            os.makedirs(stock_dir, exist_ok=True)

            # 保存数据为parquet格式（QLib支持的格式）
            df.to_parquet(os.path.join(stock_dir, f'{qlib_symbol}.parquet'))

            # 收集所有日期
            all_dates.update(df.index.strftime('%Y-%m-%d').tolist())

        # 生成日历文件
        calendar_dates = sorted(list(all_dates))
        with open(os.path.join(calendar_dir, 'day.txt'), 'w') as f:
            f.write('\n'.join(calendar_dates))

        # 生成instrument文件
        instruments = [f"{s.replace('.', '_')}" for s in data_dict.keys()]
        instruments_dir = os.path.join(self.output_dir, 'instruments')
        os.makedirs(instruments_dir, exist_ok=True)

        # 按市场分类
        sh_stocks = [s for s in instruments if s.endswith('_SH')]
        sz_stocks = [s for s in instruments if s.endswith('_SZ')]

        # 上证
        with open(os.path.join(instruments_dir, 'all.txt'), 'w') as f:
            f.write('\n'.join(instruments))

        with open(os.path.join(instruments_dir, 'csi300.txt'), 'w') as f:
            f.write('\n'.join(sh_stocks[:100] + sz_stocks[:200]))  # 示例

        return self.output_dir


class Run(abc.ABC):
    def __init__(self, interval="1d"):
        self._cur_module = importlib.import_module("collector")
        self.interval = interval

    @property
    def region(self):
        return f"CN"

    @property
    def collector_class_name(self):
        return f"QMTCollector"

    @property
    def normalize_class_name(self):
        return f"QMTNormalize"
        # return f"QMTNormalize{self.interval}"

    # 将start和end转换为yyyyMMdd格式
    def convert_to_yyyymmdd(self, date_str):
        """将日期字符串转换为yyyyMMdd格式"""
        if isinstance(date_str, str):
            # 如果已经是yyyyMMdd格式，直接返回
            if len(date_str) == 8 and date_str.isdigit():
                return date_str
            # 否则尝试解析并格式化
            try:
                parsed_date = pd.Timestamp(date_str)
                return parsed_date.strftime("%Y%m%d")
            except Exception:
                # 如果解析失败，保持原样
                return date_str
        elif isinstance(date_str, (pd.Timestamp, datetime)):
            return date_str.strftime("%Y%m%d")
        elif date_str:
            return str(date_str)
        return date_str

    def download_data(
            self,
            start=None,
            end=None,
            **kwargs,
    ):
        if self.interval == "1d" and pd.Timestamp(end) > pd.Timestamp(datetime.now().strftime("%Y-%m-%d")):
            raise ValueError(f"end_date: {end} is greater than the current date.")

        # 转换start和end参数
        converted_start = self.convert_to_yyyymmdd(start)
        converted_end = self.convert_to_yyyymmdd(end)

        _class = getattr(self._cur_module, self.collector_class_name)
        _class(
            start=converted_start,
            end=converted_end,
            interval=self.interval,
            **kwargs,
        ).collector_data()

    def normalize_data(
            self,
            start=None,
            end=None,
            output_dir: str = None,
            **kwargs,
    ):
        if self.interval == "1d" and pd.Timestamp(end) > pd.Timestamp(datetime.now().strftime("%Y-%m-%d")):
            raise ValueError(f"end_date: {end} is greater than the current date.")
        converted_start = self.convert_to_yyyymmdd(start)
        converted_end = self.convert_to_yyyymmdd(end)
        _class = getattr(self._cur_module, self.normalize_class_name)
        _class(
            start=converted_start,
            end=converted_end,
            output_dir=output_dir,
            interval=self.interval,
            **kwargs,
        ).normalize()

    #
    # def update_data_to_bin(
    #         self,
    #         qlib_data_1d_dir: str,
    #         end_date: str = None,
    #
    #         exists_skip: bool = False,
    # ):
    #     """update yahoo data to bin
    #
    #     Parameters
    #     ----------
    #     qlib_data_1d_dir: str
    #         the qlib data to be updated for yahoo, usually from: https://github.com/microsoft/qlib/tree/main/scripts#download-cn-data
    #
    #     end_date: str
    #         end datetime, default ``pd.Timestamp(trading_date + pd.Timedelta(days=1))``; open interval(excluding end)
    #     exists_skip: bool
    #         exists skip, by default False
    #     Notes
    #     -----
    #         If the data in qlib_data_dir is incomplete, np.nan will be populated to trading_date for the previous trading day
    #
    #     Examples
    #     -------
    #         $ python collector.py update_data_to_bin --qlib_data_1d_dir <user data dir> --trading_date <start date> --end_date <end date>
    #     """
    #
    #     if self.interval.lower() != "1d":
    #         logger.warning(f"currently supports 1d data updates: --interval 1d")
    #
    #     # download qlib 1d data
    #     qlib_data_1d_dir = str(Path(qlib_data_1d_dir).expanduser().resolve())
    #     if not exists_qlib_data(qlib_data_1d_dir):
    #         GetData().qlib_data(
    #             target_dir=qlib_data_1d_dir, interval=self.interval, region=self.region, exists_skip=exists_skip
    #         )
    #
    #     # start/end date
    #     calendar_df = pd.read_csv(Path(qlib_data_1d_dir).joinpath("calendars/day.txt"))
    #     trading_date = (pd.Timestamp(calendar_df.iloc[-1, 0]) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    #
    #     if end_date is None:
    #         end_date = (pd.Timestamp(trading_date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    #
    #     # download data from yahoo
    #     # NOTE: when downloading data from QMTFinance, max_workers is recommended to be 1
    #     self.download_data(start=trading_date, end=end_date)
    #     # NOTE: a larger max_workers setting here would be faster
    #     self.max_workers = (
    #         max(multiprocessing.cpu_count() - 2, 1)
    #         if self.max_workers is None or self.max_workers <= 1
    #         else self.max_workers
    #     )
    #     # normalize data
    #     self.normalize_data_1d_extend(qlib_data_1d_dir)
    #
    #     # dump bin
    #     _dump = DumpDataUpdate(
    #         data_path=self.normalize_dir,
    #         qlib_dir=qlib_data_1d_dir,
    #         exclude_fields="symbol,date",
    #         max_workers=self.max_workers,
    #     )
    #     _dump.dump()
    #
    #     # parse index
    #     _region = self.region.lower()
    #     if _region not in ["cn", "us"]:
    #         logger.warning(f"Unsupported region: region={_region}, component downloads will be ignored")
    #         return
    #     index_list = ["CSI100", "CSI300"] if _region == "cn" else ["SP500", "NASDAQ100", "DJIA", "SP400"]
    #     get_instruments = getattr(
    #         importlib.import_module(f"data_collector.{_region}_index.collector"), "get_instruments"
    #     )
    #     for _index in index_list:
    #         get_instruments(str(qlib_data_1d_dir), _index, market_index=f"{_region}_index")


if __name__ == "__main__":
    fire.Fire(Run)
