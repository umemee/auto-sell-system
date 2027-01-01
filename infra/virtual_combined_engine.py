# infra/virtual_combined_engine.py
"""
[Virtual Combined Engine - Paper Trading Track]
전략1(EMA)과 전략2(Alpha)의 독립 신호를 단일 타임라인으로 통합하여,
SharedCapitalManager(FIFO 공유 자본 풀, seed=1.0)를 통해
실시간 1분봉 데이터로부터 가상 체결 및 스킵을 집행/영속화하는 엔진.

특징:
1. 실계좌 KIS 주문 API 전면 배제 (가상 시뮬레이터로만 구동)
2. 실전 주문 평가/전송이 완전히 끝난 직후 on_candle() 훅 실행 (실전 지연 0ms 보장)
3. 전략1(EMA) 슬롯 0.5 고정 vs 전략2(Alpha) 잔여 가용자본 스윕
4. ZERO_QTY_ROUNDING 및 INSUFFICIENT_CAPITAL 스킵 사유 정확히 기록
5. logs/paper/ 디렉터리에 paper_trades_YYYYMMDD.csv, paper_trades_YYYYMMDD.jsonl, skipped_signals.csv 영속화
"""

import os
import csv
import json
import time
import datetime
import pytz
from pathlib import Path
from typing import Dict, Any, Optional, List
import pandas as pd
import numpy as np

from config import Config
from infra.utils import get_logger, round_price
from infra.paper_execution_engine import VirtualExecutionEngine
from strategy import EmaStrategy

try:
    from infra.capital_manager import SharedCapitalManager
except ImportError:
    from capital_manager import SharedCapitalManager


class AlphaLiveAdapter:
    """
    [Alpha Live Strategy Adapter]
    Alpha01 (Pre-market Path Regime) 및 Alpha02 (OR-10 Breakout)의
    실시간 1분봉 진입/청산 조건을 평가하는 어댑터.
    (alpha_portfolio_engine.py 원본 로직 동결 이식)
    """
    def __init__(self):
        self.logger = get_logger("AlphaLiveAdapter")
        self.universe_min_price = 1.00
        self.universe_max_price = 5.00
        self.trading_window_start = "08:30:00"
        self.trading_window_end = "09:20:00"
        self.a01_cutoff_time = "08:45:00"
        self.a01_early_paths = ("C", "D")
        self.a01_late_paths = ("A", "C", "D")
        self.a02_or_window_bars = 10
        self.a02_max_range_pct = 4.00
        self.tp_pct = getattr(Config, 'ALPHA_TP_PCT', 0.040)
        self.sl_pct = getattr(Config, 'ALPHA_SL_PCT', -0.10)
        self.max_hold_min = getattr(Config, 'ALPHA_TIME_CUT_MINUTES', 45)
        
        self.or10_cache = {}  # {ticker: {'or_high': float, 'or_low': float, 'range_pct': float, 'date': str}}
        self.triggered_today = set()
        self.current_top3_tickers = set()
        self._surge_ranks_updated = False
        self.last_evaluated_bar = {}  # {ticker: "YYYY-MM-DD_HHMM"} 완성봉 중복 평가 방지

    def daily_reset(self):
        self.or10_cache.clear()
        self.triggered_today.clear()
        self.current_top3_tickers.clear()
        self._surge_ranks_updated = False
        self.last_evaluated_bar.clear()

    @staticmethod
    def _parse_bar_hm(val) -> int:
        s = str(val).replace(':', '').strip()
        if not s:
            return -1
        try:
            if len(s) <= 4:
                return int(s)
            return int(s[:4]) if len(s) >= 6 else int(s[:-2])
        except Exception:
            return -1

    def _get_completed_df(self, df: pd.DataFrame, now_et: Optional[datetime.datetime] = None) -> pd.DataFrame:
        """
        [Look-ahead Bias 원천 차단 & 백테스트 1:1 동기화]
        실전 루프(:02~:05초)에서 KIS API가 반환하는 마지막 행(현재 분의 2~4초짜리 미완성 캔들)을 격리하고,
        완성된 1분봉(t < now_hm)만 추출하여 반환합니다.
        """
        if df is None or df.empty:
            return pd.DataFrame()
        out = df.copy()
        if 'time' in out.columns:
            out['_hm'] = out['time'].apply(self._parse_bar_hm)
        elif isinstance(out.index, pd.DatetimeIndex):
            out['_hm'] = out.index.hour * 100 + out.index.minute
        else:
            out['_hm'] = -1

        if 'date' in out.columns:
            out['_date_num'] = out['date'].astype(str).str.replace('-', '').str.strip()
        elif isinstance(out.index, pd.DatetimeIndex):
            out['_date_num'] = out.index.strftime('%Y%m%d')
        else:
            out['_date_num'] = now_et.strftime('%Y%m%d') if now_et is not None else ''

        if now_et is not None and (out['_hm'] >= 0).any():
            today_num = now_et.strftime('%Y%m%d')
            now_hm = now_et.hour * 100 + now_et.minute
            # 당일 현재 진행 중인 미완성 분봉(_hm >= now_hm) 제거
            mask_unfinished = (out['_date_num'] == today_num) & (out['_hm'] >= now_hm)
            if mask_unfinished.any() and (~mask_unfinished).any():
                out = out[~mask_unfinished].reset_index(drop=True)
        return out

    def update_surge_ranks(self, target_dfs: Dict[str, Any], now_time: Optional[datetime.datetime] = None):
        """
        [필터 1] 실시간 당일 상승률 Top 3 대장주 맵 갱신 (08_customizable_backtest.py 및 main.py 동기화)
        - 대상: 직전 5개 완성 분봉 누적 거래량 >= 50,000주 (ALPHA_SURGE_MIN_VOL_5M)
        - 기준: 당일 시초가 대비 완성 분봉 누적 상승률 양수(cum_ret > 0) 상위 3위 이내
        """
        now_et = None
        if now_time is not None:
            if hasattr(now_time, 'tzinfo') and now_time.tzinfo is not None:
                now_et = now_time.astimezone(pytz.timezone('US/Eastern'))
            else:
                now_et = pytz.timezone('US/Eastern').localize(now_time)

        records = []
        min_vol_5m = getattr(Config, 'ALPHA_SURGE_MIN_VOL_5M', 50000.0)
        for sym, item in target_dfs.items():
            raw_df = item[0] if isinstance(item, tuple) else item
            if raw_df is None or raw_df.empty or len(raw_df) < 5:
                continue
            try:
                df = self._get_completed_df(raw_df, now_et)
                if df.empty or len(df) < 5:
                    continue
                today_date = str(df.iloc[-1]['_date_num']) if '_date_num' in df.columns else None
                today_df = df[df['_date_num'] == today_date] if today_date else df
                if '_hm' in today_df.columns and (today_df['_hm'] >= 0).any():
                    today_session = today_df[(today_df['_hm'] >= 400) & (today_df['_hm'] <= 1559)]
                    if not today_session.empty:
                        today_df = today_session
                if len(today_df) < 5:
                    continue
                open_p = float(today_df.iloc[0]['open'])
                if open_p <= 0:
                    continue
                last_bar = today_df.iloc[-1]
                curr_c = float(last_bar['close'])
                cum_ret = (curr_c - open_p) / open_p * 100.0
                vol_5m = float(today_df['volume'].astype(float).iloc[-5:].sum()) if 'volume' in today_df.columns else float(min_vol_5m)
                if vol_5m >= min_vol_5m and cum_ret > 0:
                    records.append({'ticker': sym, 'cum_ret': cum_ret})
            except Exception:
                continue

        self._surge_ranks_updated = True
        if not records:
            self.current_top3_tickers = set()
            return

        df_rec = pd.DataFrame(records)
        df_rec['rank'] = df_rec['cum_ret'].rank(ascending=False, method='first')
        max_rank = getattr(Config, 'ALPHA_SURGE_RANK_MAX', 3)
        top_df = df_rec[df_rec['rank'] <= max_rank]
        self.current_top3_tickers = set(top_df['ticker'].tolist())

    def check_entry(self, ticker: str, df: pd.DataFrame, now_time: datetime.datetime, is_surge_top3: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        """
        완성된 직전 1분봉 데이터로부터 Alpha01 및 Alpha02 진입 타점을 확인 (백테스트 extract_alpha_candidates_for_day 1:1 동기화).
        [2026-10-16 감사 및 2026-11-07 완성봉 패리티 반영] 4대 핵심 필터 + 스파이크 가드 엄격 적용:
        1. Top 3 Surge Rank (is_surge_top3 or ticker in current_top3_tickers)
        2. EMA 50 양(+)기울기 (ema_50_slope > 0)
        3. 직전 완성봉 EMA 50 지지 터치 및 양봉 마감 (low <= ema_50 <= high and close > open)
        4. 가격대 엄격 캡핑 ($1.00 <= price <= $5.00)
        """
        if df is None or df.empty or len(df) < 5:
            return None

        # 타임존 보정 (미국 동부시간 기준)
        if hasattr(now_time, 'tzinfo') and now_time.tzinfo is not None:
            now_et = now_time.astimezone(pytz.timezone('US/Eastern'))
        else:
            now_et = pytz.timezone('US/Eastern').localize(now_time)

        t_str = now_et.strftime("%H:%M:%S")
        d_str = now_et.strftime("%Y-%m-%d")
        today_num = now_et.strftime("%Y%m%d")

        # 전략별 진입 허용 시작 시간 (ET 기준) 검사 (기본 08시 = KST 21:00)
        alpha_start_hour = getattr(Config, 'ALPHA_ENTRY_START_HOUR_ET', 8)
        if now_et.hour < alpha_start_hour:
            return None

        # 거래 윈도우 검사 (08:30:00 ~ 09:20:59 - 09:19 완성봉을 09:20:02에 평가 가능하도록 허용)
        if not (self.trading_window_start <= t_str < "09:21:00"):
            return None

        # 미완성 현재 분봉(df.iloc[-1] @ :02s) 제거 후 직전 완성봉 추출
        df_eval = self._get_completed_df(df, now_et)
        if df_eval.empty or len(df_eval) < 5:
            return None

        curr_bar = df_eval.iloc[-1]
        curr_price = float(curr_bar['close'])
        t_bar = int(curr_bar['_hm']) if '_hm' in curr_bar and int(curr_bar['_hm']) >= 0 else int(now_et.strftime("%H%M"))

        # 당일 08:30 이후 완성봉이 존재하는 실전/리플레이 데이터의 경우:
        # 백테스트(extract_alpha_candidates_for_day)와 동일하게 직전 1분 완성봉(prev_hm)만 1회 평가하며 830 <= t_bar < 920 강제
        has_today_session_bars = ('_date_num' in df_eval.columns and '_hm' in df_eval.columns and
                                  ((df_eval['_date_num'] == today_num) & (df_eval['_hm'] >= 830)).any())
        if has_today_session_bars or now_et.second > 0:
            prev_dt = now_et - datetime.timedelta(minutes=1)
            prev_hm = prev_dt.hour * 100 + prev_dt.minute
            if not (830 <= t_bar < 920):
                return None
            # 직전 분에 막 완성된 캔들만 평가 (과거 거래정지/공백 구간의 낡은 봉 재평가 방지)
            if has_today_session_bars and now_et.second > 0 and t_bar != prev_hm:
                return None
            # [실전 리스크 1] ET 09:15 ~ 09:30 진입 금지 (백테스트 main.py:383 패리티)
            if getattr(Config, 'USE_RISK_FILTER', True) and (915 <= t_bar <= 930):
                return None
            bar_eval_key = f"{d_str}_{t_bar}"
            if self.last_evaluated_bar.get(ticker) == bar_eval_key:
                return None
            self.last_evaluated_bar[ticker] = bar_eval_key

        # [필터 4] 유니버스 가격대 검사 ($1.00 ~ $5.00)
        min_p = getattr(Config, 'ALPHA_MIN_PRICE', self.universe_min_price)
        max_p = getattr(Config, 'ALPHA_MAX_PRICE', self.universe_max_price)
        if not (min_p <= curr_price <= max_p):
            return None

        # [필터 1] 실시간 당일 상승률 Top 3 대장주 필터 검증
        strict_alpha = getattr(Config, 'STRICT_EXTENDED_ALPHA_FILTER', True)
        if strict_alpha:
            if is_surge_top3 is not None:
                if not is_surge_top3:
                    return None
            elif getattr(self, '_surge_ranks_updated', False):
                if ticker not in getattr(self, 'current_top3_tickers', set()):
                    return None

        # [필터 2 & 3 보조 계산] 완성봉 시계열(df_eval) 기준 EMA 50 및 5봉 기울기 계산
        ema_50_val = None
        ema_50_slope = None
        if strict_alpha:
            if 'close' in df_eval.columns and len(df_eval) >= 20:
                ema_50_series = df_eval['close'].astype(float).ewm(span=50, adjust=False).mean()
                ema_50_val = float(ema_50_series.iloc[-1])
                if len(ema_50_series) >= 6:
                    ema_50_slope = float(ema_50_series.iloc[-1] - ema_50_series.iloc[-6])

        key_today = f"{d_str}_{ticker}"

        # -----------------------------------------------------------------
        # 1. Alpha 02 검사 (OR-10 압축 후 상방 돌파) [백테스트 main.py:387~421 패리티]
        # -----------------------------------------------------------------
        if getattr(Config, 'ENABLE_ALPHA02', True) and key_today not in self.triggered_today:
            or_cache = self.or10_cache.get(ticker)
            if (or_cache is None or or_cache.get('date') != d_str) and t_bar >= 840:
                if '_hm' in df_eval.columns and '_date_num' in df_eval.columns:
                    or_bars = df_eval[(df_eval['_date_num'] == today_num) & (df_eval['_hm'] >= 830) & (df_eval['_hm'] < 840)]
                elif 'time' in df_eval.columns:
                    time_col = df_eval['time'].astype(str).str.replace(':', '').str.zfill(6)
                    or_bars = df_eval[(time_col >= '083000') & (time_col < '084000')]
                else:
                    or_bars = pd.DataFrame()

                if len(or_bars) >= 5:
                    or_h = float(or_bars['high'].max())
                    or_l = float(or_bars['low'].min())
                    if or_l > 0:
                        rng_pct = ((or_h - or_l) / or_l) * 100.0
                        if not strict_alpha or (min_p <= or_h <= max_p):
                            self.or10_cache[ticker] = {
                                'or_high': or_h,
                                'or_low': or_l,
                                'range_pct': rng_pct,
                                'date': d_str
                            }

            or_info = self.or10_cache.get(ticker)
            if or_info and or_info.get('date') == d_str:
                buy_buf = float(getattr(Config, 'BUY_SLIPPAGE_BUFFER', 0.005))
                if or_info['range_pct'] < self.a02_max_range_pct and (840 <= t_bar < 900):
                    if or_info['or_high'] < curr_price <= or_info['or_high'] * (1.0 + buy_buf):
                        self.triggered_today.add(key_today)
                        return {
                            'type': 'BUY',
                            'strategy': 'ALPHA',
                            'strategy_name': 'ALPHA',
                            'alpha_id': 'Alpha 02',
                            'ticker': ticker,
                            'price': curr_price,
                            'tp_pct': self.tp_pct,
                            'sl_pct': self.sl_pct,
                            'max_hold_min': 35,
                            'bar_hm': t_bar,
                            'time': now_et
                        }

        # -----------------------------------------------------------------
        # 2. Alpha 01 검사 (Time x Path Regime + EMA 50 지지/기울기) [백테스트 main.py:424~488 패리티]
        # -----------------------------------------------------------------
        if key_today not in self.triggered_today:
            # 당일 08:30~09:19 완성봉 시퀀스 추출 (백테스트 bars 리스트와 100% 동일)
            if has_today_session_bars:
                session_bars_df = df_eval[(df_eval['_date_num'] == today_num) & (df_eval['_hm'] >= 830) & (df_eval['_hm'] < 920)]
            else:
                session_bars_df = df_eval

            if len(session_bars_df) < 5:
                return None

            # [필터 2 & 3] EMA 50 양(+)기울기 및 지지 터치 & 양봉 마감 필수 검증
            if strict_alpha:
                if ema_50_val is None or ema_50_slope is None or ema_50_slope <= 0:
                    return None
                bar_low = float(curr_bar['low'])
                bar_high = float(curr_bar['high'])
                bar_open = float(curr_bar['open'])
                bar_close = float(curr_bar['close'])
                # 지지 터치 (low <= ema_50 <= high) 및 양봉 마감 (close > open)
                if not (bar_low <= ema_50_val <= bar_high and bar_close > bar_open):
                    return None

            b5_df = session_bars_df.iloc[-5:].copy().reset_index(drop=True)
            if len(b5_df) >= 5:
                bar_rets, bar_u_wicks = [], []
                for i in range(5):
                    # 백테스트(main.py:440) 동일: i == 0일 때 b5[0]['open'] 기준
                    prev_c = float(b5_df.iloc[i - 1]['close']) if i > 0 else float(b5_df.iloc[0]['open'])
                    ret_val = ((float(b5_df.iloc[i]['close']) - prev_c) / prev_c) * 100.0 if prev_c > 0 else 0.0
                    bar_rets.append(ret_val)

                    o_val = float(b5_df.iloc[i]['open'])
                    c_val = float(b5_df.iloc[i]['close'])
                    h_val = float(b5_df.iloc[i]['high'])
                    u_wick = h_val - max(o_val, c_val)
                    bar_u_wicks.append((u_wick / o_val * 100.0) if o_val > 0 else 0.0)

                # 백테스트(main.py:445) 동일: c_start = float(b5[0]['open'])
                c_start = float(b5_df.iloc[0]['open'])
                cum_ret = ((curr_price - c_start) / c_start) * 100.0 if c_start > 0 else 0.0
                h5 = float(b5_df['high'].max())
                low_idx = int(b5_df['low'].astype(float).idxmin())
                sum_u = sum(bar_u_wicks)

                is_cont = bar_rets[2] > 0 and bar_rets[3] > 0 and bar_rets[4] > 0
                is_spk = bar_rets[4] >= 3.5

                if cum_ret > 2.0 and (is_spk or is_cont):
                    p_type = "B"
                elif sum_u >= 4.0 or (h5 > 0 and ((curr_price - h5) / h5 * 100.0 <= -2.5)):
                    p_type = "C"
                elif cum_ret <= 2.0 and low_idx in [2, 3, 4] and bar_rets[4] > 0:
                    p_type = "A"
                else:
                    p_type = "D"

                is_valid = False
                if has_today_session_bars:
                    if t_bar < 845 and p_type in self.a01_early_paths:
                        is_valid = True
                    elif t_bar >= 845 and p_type in self.a01_late_paths:
                        is_valid = True
                else:
                    if t_str < self.a01_cutoff_time and p_type in self.a01_early_paths:
                        is_valid = True
                    elif t_str >= self.a01_cutoff_time and p_type in self.a01_late_paths:
                        is_valid = True

                if is_valid:
                    # [백테스트 main.py:466~471 스파이크 가드 100% 동기화]
                    # 시그널 완성봉 내 과열 스파이크(진폭 > 3.5% 또는 윗꼬리 > 1.0%) 발생 시 진입 차단 및 당일 재진입 제외
                    op_val = float(curr_bar['open'])
                    hi_val = float(curr_bar['high'])
                    lo_val = float(curr_bar['low'])
                    if has_today_session_bars and op_val > 0 and ((hi_val - curr_price) / op_val > 0.010 or (hi_val - lo_val) / op_val > 0.035):
                        self.triggered_today.add(key_today)
                        self.logger.info(
                            f"🚫 [Alpha 01 Spike Guard] {ticker} ({t_bar}) 캔들 과열 스파이크 감지 "
                            f"(윗꼬리={(hi_val - curr_price)/op_val*100:.2f}%, 진폭={(hi_val - lo_val)/op_val*100:.2f}%) -> 진입 차단 및 당일 제외"
                        )
                        return None

                    self.triggered_today.add(key_today)
                    return {
                        'type': 'BUY',
                        'strategy': 'ALPHA',
                        'strategy_name': 'ALPHA',
                        'alpha_id': 'Alpha 01',
                        'ticker': ticker,
                        'price': curr_price,
                        'tp_pct': self.tp_pct,
                        'sl_pct': self.sl_pct,
                        'max_hold_min': 45,
                        'bar_hm': t_bar,
                        'time': now_et
                    }

        return None

    def check_exit(self, ticker: str, position: Dict[str, Any], current_price: float, now_time: datetime.datetime) -> Optional[Dict[str, Any]]:
        """Alpha 포지션 청산 조건 확인 (익절 ALPHA_TP_PCT, 손절 -10.0%, 타임컷)"""
        entry_price = position.get('entry_price', 0.0)
        if entry_price <= 0:
            return None

        pnl_pct = (current_price - entry_price) / entry_price
        tp_target = position.get('tp_pct', self.tp_pct)
        sl_target = position.get('sl_pct', self.sl_pct)

        if pnl_pct >= tp_target:
            return {'type': 'SELL', 'reason': 'TAKE_PROFIT', 'price': current_price}
        elif pnl_pct <= sl_target:
            return {'type': 'SELL', 'reason': 'STOP_LOSS', 'price': current_price}

        # 타임컷 검사
        entry_time = position.get('entry_time')
        if entry_time:
            if hasattr(now_time, 'tzinfo') and now_time.tzinfo is not None and hasattr(entry_time, 'tzinfo') and entry_time.tzinfo is None:
                entry_time = pytz.timezone('US/Eastern').localize(entry_time)
            elif hasattr(entry_time, 'tzinfo') and entry_time.tzinfo is not None and hasattr(now_time, 'tzinfo') and now_time.tzinfo is None:
                now_time = pytz.timezone('US/Eastern').localize(now_time)

            elapsed_minutes = (now_time - entry_time).total_seconds() / 60.0
            max_hold = position.get('max_hold_min', 45)
            if elapsed_minutes >= max_hold:
                return {'type': 'SELL', 'reason': 'TIME_CUT_EOS', 'price': current_price}

        return None


class S5MfiDivShadowTracker:
    """
    [S5 Shadow Tracker — TV31_5m_MFI_BullDiv]
    실전 S4(EMA/ALPHA) 및 기존 VirtualCombinedEngine(balance/positions/paper_trades_*.csv)에
    어떠한 간섭도 주지 않고 독립적으로 동작하는 그림자(관찰 전용) 추적기.

    목적 (2027-01-04 ~ Forward 검증):
    1) 완성 5분봉 MFI(14) 상승 다이버전스(left=3, right=1, MFI<40, 양봉 확정) 신호 포착
    2) 신호 시점 실측 KIS 1호가 Bid/Ask/Spread% 및 Spread 3.0% / Price Guard +1.0% 통과 여부 기록
    3) 엄격 지정가(low < signal_close, +0.2%) 및 시장가(실측 Ask 우선) 가상 청산을
       3개 청산 프로필(기준 5/10/60m + 비교 5/10/45m, 10/10/45m)로 병렬 기록
    """

    COMPARE_VARIANTS = (
        ("v5_10_45", 0.05, 0.10, 45),
        ("v10_10_45", 0.10, 0.10, 45),
    )

    def __init__(
        self,
        kis_api=None,
        log_dir: Optional[Path] = None,
        mfi_len: int = 14,
        pivot_left: int = 3,
        pivot_right: int = 1,
        osc_max: float = 40.0,
        tp_pct: float = 0.05,
        sl_pct: float = 0.10,
        max_hold_min: int = 60,
        min_dv_1m: float = 15000.0,
    ):
        self.kis = kis_api
        self.logger = get_logger("S5Shadow")
        self.mfi_len = int(mfi_len)
        self.pivot_left = int(pivot_left)
        self.pivot_right = int(pivot_right)
        self.osc_max = float(osc_max)
        self.tp_pct = float(tp_pct)
        self.sl_pct = float(sl_pct)
        self.max_hold_min = int(max_hold_min)
        self.min_dv_1m = float(min_dv_1m)

        self.log_dir = log_dir or (Path(__file__).resolve().parent.parent / "logs" / "paper")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.summary_csv = self.log_dir / "s5_mfi_div_shadow.csv"

        self.positions: Dict[str, Dict[str, Any]] = {}
        self.fired_today: set = set()
        self.seen_tickers_today: set = set()
        self.last_eval_bar: Dict[str, str] = {}

    def daily_reset(self):
        self.positions.clear()
        self.fired_today.clear()
        self.seen_tickers_today.clear()
        self.last_eval_bar.clear()

    def all_open_tickers(self) -> List[str]:
        return list(self.positions.keys())

    @staticmethod
    def _calc_mfi_np(hlc3: np.ndarray, vol: np.ndarray, length: int) -> np.ndarray:
        n = len(hlc3)
        raw = hlc3 * vol
        pos = np.zeros(n, dtype=np.float64)
        neg = np.zeros(n, dtype=np.float64)
        for idx in range(1, n):
            if hlc3[idx] > hlc3[idx - 1]:
                pos[idx] = raw[idx]
            elif hlc3[idx] < hlc3[idx - 1]:
                neg[idx] = raw[idx]
        sp = pd.Series(pos).rolling(length).sum().to_numpy(dtype=np.float64)
        sn = pd.Series(neg).rolling(length).sum().to_numpy(dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            out = np.where(sn == 0.0, np.where(sp == 0.0, 50.0, 100.0), 100.0 - 100.0 / (1.0 + sp / sn))
        return out

    @staticmethod
    def _to_et(now_time: datetime.datetime) -> datetime.datetime:
        et_tz = pytz.timezone("US/Eastern")
        if hasattr(now_time, "tzinfo") and now_time.tzinfo is not None:
            return now_time.astimezone(et_tz)
        return et_tz.localize(now_time)

    def _get_today_completed_1m(self, df: pd.DataFrame, now_et: datetime.datetime) -> pd.DataFrame:
        out = AlphaLiveAdapter()._get_completed_df(df, now_et=now_et)
        if out.empty:
            return out
        today_num = now_et.strftime("%Y%m%d")
        if "_date_num" in out.columns:
            out = out[out["_date_num"] == today_num].copy()
        if out.empty or not all(col in out.columns for col in ("open", "high", "low", "close", "volume")):
            return pd.DataFrame()
        out = out[out["_hm"] >= 0].sort_values("_hm").reset_index(drop=True)
        return out

    def _build_5m_bars(self, df1: pd.DataFrame) -> pd.DataFrame:
        b = df1.copy()
        b["_bucket"] = ((b["_hm"] // 100) * 60 + (b["_hm"] % 100)) // 5
        grp = b.groupby("_bucket", sort=True).agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            end_hm=("_hm", "last"),
            bar_count=("_hm", "count"),
        ).reset_index()
        return grp

    def _write_row(self, row: Dict[str, Any]):
        date_code = str(row.get("date", "")).replace("-", "")
        daily_csv = self.log_dir / f"s5_mfi_div_shadow_{date_code}.csv" if date_code else None
        fieldnames = [
            "date", "ticker", "signal_time_et", "signal_close", "dv_1m", "captures_so_far",
            "bid_price", "ask_price", "spread_pct", "ask_gap_pct",
            "would_pass_spread_3pct", "would_pass_price_guard_1pct",
            "mfi_prev", "mfi_curr", "piv_low_prev", "piv_low_curr",
            "lim_filled", "lim_entry_price", "lim_exit_time_et", "lim_exit_price", "lim_exit_reason", "lim_ret_net_pct",
            "mkt_entry_price", "mkt_exit_time_et", "mkt_exit_price", "mkt_exit_reason", "mkt_ret_net_pct",
            "hold_min",
        ]
        for tag, _, _, _ in self.COMPARE_VARIANTS:
            for side in ("lim", "mkt"):
                fieldnames.extend([
                    f"{side}_{tag}_exit_time_et",
                    f"{side}_{tag}_exit_price",
                    f"{side}_{tag}_exit_reason",
                    f"{side}_{tag}_ret_net_pct",
                ])
        targets = [self.summary_csv] + ([daily_csv] if daily_csv is not None else [])
        for tf in targets:
            exists = tf.exists()
            try:
                with open(tf, "a", newline="", encoding="utf-8") as fp:
                    writer = csv.DictWriter(fp, fieldnames=fieldnames)
                    if not exists:
                        writer.writeheader()
                    writer.writerow({k: row.get(k, "") for k in fieldnames})
            except Exception as err:
                self.logger.error(f"⚠️ [S5Shadow Log Error] {err}")

    @staticmethod
    def _eval_leg_exit(leg: Dict[str, Any], o: float, h: float, l: float, c: float, hm: int, now_et: datetime.datetime, tp_pct: float, sl_pct: float, max_hold_min: int):
        if leg["closed"]:
            return
        ep = float(leg["entry_price"])
        if ep <= 0:
            return
        sl_p = round_price(ep * (1.0 - sl_pct))
        tp_p = round_price(ep * (1.0 + tp_pct))
        # Pessimistic SL-first order
        if l <= sl_p:
            if o < sl_p:
                xp = round_price(min(o, c) * 0.97)
                rsn = "STOP_LOSS_GAP"
            elif c < sl_p:
                xp = round_price(c * 0.98)
                rsn = "STOP_LOSS_SLIP"
            else:
                xp = round_price(sl_p * 0.99)
                rsn = "STOP_LOSS"
        elif h >= tp_p:
            xp = tp_p
            rsn = "TAKE_PROFIT"
        elif max_hold_min > 0 and (now_et - leg["entry_et"]).total_seconds() / 60.0 >= max_hold_min:
            xp = round_price(c * 0.99)
            rsn = "TIME_CUT"
        elif hm >= 1550:
            xp = round_price(c * 0.99)
            rsn = "FORCE_EOD_EXIT"
        else:
            return
        leg["closed"] = True
        leg["exit_price"] = xp
        leg["exit_reason"] = rsn
        leg["exit_time_et"] = now_et.strftime("%H:%M:%S")
        leg["ret_net_pct"] = round((xp - ep) / ep * 100.0 - 0.20, 4)

    def _finalize_if_done(self, ticker: str):
        pos = self.positions.get(ticker)
        if not pos:
            return
        lim_done = (not pos["lim_filled"]) or pos["lim"]["closed"]
        mkt_done = pos["mkt"]["closed"]
        cmp_done = True
        for tag, _, _, _ in self.COMPARE_VARIANTS:
            cle = pos["compare"][tag]
            if pos["lim_filled"] and not cle["lim"]["closed"]:
                cmp_done = False
                break
            if not cle["mkt"]["closed"]:
                cmp_done = False
                break
        if not (pos["lim_checked"] and lim_done and mkt_done and cmp_done):
            return
        hold_min = 0.0
        if pos["mkt"].get("exit_time_et"):
            try:
                t_en = pos["mkt"]["entry_et"]
                t_ex = pos["last_et"]
                hold_min = round(max(0.0, (t_ex - t_en).total_seconds() / 60.0), 1)
            except Exception:
                hold_min = 0.0
        row = {
            "date": pos["date"],
            "ticker": ticker,
            "signal_time_et": pos["signal_time_et"],
            "signal_close": round(pos["signal_close"], 4),
            "dv_1m": round(pos["dv_1m"], 2),
            "captures_so_far": int(pos.get("captures_so_far", 0)),
            "bid_price": round(pos["bid_price"], 4) if pos["bid_price"] > 0 else "",
            "ask_price": round(pos["ask_price"], 4) if pos["ask_price"] > 0 else "",
            "spread_pct": round(pos["spread_pct"], 3) if pos["spread_pct"] >= 0 else "",
            "ask_gap_pct": round(pos["ask_gap_pct"], 3) if pos["ask_price"] > 0 else "",
            "would_pass_spread_3pct": pos["would_pass_spread_3pct"],
            "would_pass_price_guard_1pct": pos["would_pass_price_guard_1pct"],
            "mfi_prev": round(pos["mfi_prev"], 2),
            "mfi_curr": round(pos["mfi_curr"], 2),
            "piv_low_prev": round(pos["piv_low_prev"], 4),
            "piv_low_curr": round(pos["piv_low_curr"], 4),
            "lim_filled": pos["lim_filled"],
            "lim_entry_price": round(pos["lim"]["entry_price"], 4) if pos["lim_filled"] else "",
            "lim_exit_time_et": pos["lim"].get("exit_time_et", "") if pos["lim_filled"] else "",
            "lim_exit_price": round(pos["lim"]["exit_price"], 4) if (pos["lim_filled"] and pos["lim"].get("exit_price")) else "",
            "lim_exit_reason": pos["lim"].get("exit_reason", "MISSED_FILL") if pos["lim_filled"] else "MISSED_FILL",
            "lim_ret_net_pct": pos["lim"].get("ret_net_pct", "") if pos["lim_filled"] else "",
            "mkt_entry_price": round(pos["mkt"]["entry_price"], 4),
            "mkt_exit_time_et": pos["mkt"].get("exit_time_et", ""),
            "mkt_exit_price": round(pos["mkt"]["exit_price"], 4) if pos["mkt"].get("exit_price") else "",
            "mkt_exit_reason": pos["mkt"].get("exit_reason", ""),
            "mkt_ret_net_pct": pos["mkt"].get("ret_net_pct", ""),
            "hold_min": hold_min,
        }
        for tag, _, _, _ in self.COMPARE_VARIANTS:
            cle = pos["compare"][tag]
            if pos["lim_filled"]:
                row[f"lim_{tag}_exit_time_et"] = cle["lim"].get("exit_time_et", "")
                row[f"lim_{tag}_exit_price"] = round(cle["lim"]["exit_price"], 4) if cle["lim"].get("exit_price") else ""
                row[f"lim_{tag}_exit_reason"] = cle["lim"].get("exit_reason", "")
                row[f"lim_{tag}_ret_net_pct"] = cle["lim"].get("ret_net_pct", "")
            else:
                row[f"lim_{tag}_exit_time_et"] = ""
                row[f"lim_{tag}_exit_price"] = ""
                row[f"lim_{tag}_exit_reason"] = "MISSED_FILL"
                row[f"lim_{tag}_ret_net_pct"] = ""
            row[f"mkt_{tag}_exit_time_et"] = cle["mkt"].get("exit_time_et", "")
            row[f"mkt_{tag}_exit_price"] = round(cle["mkt"]["exit_price"], 4) if cle["mkt"].get("exit_price") else ""
            row[f"mkt_{tag}_exit_reason"] = cle["mkt"].get("exit_reason", "")
            row[f"mkt_{tag}_ret_net_pct"] = cle["mkt"].get("ret_net_pct", "")
        self._write_row(row)
        self.logger.info(
            f"👁️ [S5 SHADOW CLOSED] {ticker} | Spr={row['spread_pct']}% | "
            f"5/10/60 L={row['lim_ret_net_pct']}% M={row['mkt_ret_net_pct']}% | "
            f"5/10/45 L={row['lim_v5_10_45_ret_net_pct']}% M={row['mkt_v5_10_45_ret_net_pct']}% | "
            f"10/10/45 L={row['lim_v10_10_45_ret_net_pct']}% M={row['mkt_v10_10_45_ret_net_pct']}%"
        )
        del self.positions[ticker]

    def force_eod_exit(self, now_time: datetime.datetime):
        if not self.positions:
            return
        now_et = self._to_et(now_time)
        for ticker in list(self.positions.keys()):
            pos = self.positions[ticker]
            cp = float(pos.get("last_price", pos["signal_close"]))
            pos["last_et"] = now_et
            if not pos["lim_checked"]:
                pos["lim_checked"] = True
                pos["lim_filled"] = False
            legs_to_close = [("lim", pos["lim"]), ("mkt", pos["mkt"])]
            for tag, _, _, _ in self.COMPARE_VARIANTS:
                cle = pos["compare"][tag]
                legs_to_close.append(("lim", cle["lim"]))
                legs_to_close.append(("mkt", cle["mkt"]))
            for leg_name, leg in legs_to_close:
                if leg_name == "lim" and not pos["lim_filled"]:
                    continue
                if not leg["closed"] and leg["entry_price"] > 0:
                    xp = round_price(cp * 0.99)
                    leg["closed"] = True
                    leg["exit_price"] = xp
                    leg["exit_reason"] = "FORCE_EOD_EXIT"
                    leg["exit_time_et"] = now_et.strftime("%H:%M:%S")
                    leg["ret_net_pct"] = round((xp - leg["entry_price"]) / leg["entry_price"] * 100.0 - 0.20, 4)
            self._finalize_if_done(ticker)

    def _capture_live_spread(self, ticker: str, exchange: str, signal_close: float) -> Dict[str, Any]:
        bid = ask = 0.0
        spread_pct = -1.0
        ask_gap_pct = 0.0
        if self.kis is not None:
            try:
                sp = self.kis.get_market_spread(ticker, exchange=exchange)
                if sp and len(sp) >= 2:
                    ask = float(sp[0] or 0.0)
                    bid = float(sp[1] or 0.0)
                    if bid > 0 and ask >= bid:
                        spread_pct = (ask - bid) / bid * 100.0
                    if ask > 0 and signal_close > 0:
                        ask_gap_pct = (ask - signal_close) / signal_close * 100.0
            except Exception as err:
                self.logger.warning(f"⚠️ [S5Shadow Spread Error] {ticker}: {err}")
        pass_spr = (spread_pct >= 0 and spread_pct <= 3.0) if spread_pct >= 0 else ""
        pass_pg = (ask_gap_pct <= 1.0) if ask > 0 else ""
        return {
            "bid": bid, "ask": ask, "spread_pct": spread_pct, "ask_gap_pct": ask_gap_pct,
            "pass_spr": pass_spr, "pass_pg": pass_pg,
        }

    def on_candle(self, ticker: str, df: pd.DataFrame, now_time: datetime.datetime, exchange: str = "NAS"):
        now_et = self._to_et(now_time)
        self.seen_tickers_today.add(ticker)
        df1 = self._get_today_completed_1m(df, now_et)
        if df1.empty:
            return
        last_row = df1.iloc[-1]
        last_hm = int(last_row["_hm"])
        date_str = now_et.strftime("%Y-%m-%d")
        bar_key = f"{date_str}_{last_hm:04d}"
        if self.last_eval_bar.get(ticker) == bar_key:
            return
        self.last_eval_bar[ticker] = bar_key

        lo1, hi1, op1, cl1 = float(last_row["low"]), float(last_row["high"]), float(last_row["open"]), float(last_row["close"])
        vol1 = float(last_row["volume"])
        dv_1m = ((hi1 + lo1 + cl1) / 3.0) * vol1

        # 1) Update open shadow position (check strict limit fill on first bar after signal, then exits)
        if ticker in self.positions:
            pos = self.positions[ticker]
            pos["last_price"] = cl1
            pos["last_et"] = now_et
            if not pos["lim_checked"]:
                pos["lim_checked"] = True
                if lo1 < pos["signal_close"]:
                    lim_ep = round_price(min(op1, pos["signal_close"]) * 1.002)
                    pos["lim_filled"] = True
                    pos["lim"]["entry_price"] = lim_ep
                    pos["lim"]["entry_et"] = now_et
                    for tag, _, _, _ in self.COMPARE_VARIANTS:
                        pos["compare"][tag]["lim"]["entry_price"] = lim_ep
                        pos["compare"][tag]["lim"]["entry_et"] = now_et
            else:
                if pos["lim_filled"]:
                    self._eval_leg_exit(pos["lim"], op1, hi1, lo1, cl1, last_hm, now_et, self.tp_pct, self.sl_pct, self.max_hold_min)
                    for tag, v_tp, v_sl, v_mh in self.COMPARE_VARIANTS:
                        self._eval_leg_exit(pos["compare"][tag]["lim"], op1, hi1, lo1, cl1, last_hm, now_et, v_tp, v_sl, v_mh)
            self._eval_leg_exit(pos["mkt"], op1, hi1, lo1, cl1, last_hm, now_et, self.tp_pct, self.sl_pct, self.max_hold_min)
            for tag, v_tp, v_sl, v_mh in self.COMPARE_VARIANTS:
                self._eval_leg_exit(pos["compare"][tag]["mkt"], op1, hi1, lo1, cl1, last_hm, now_et, v_tp, v_sl, v_mh)
            self._finalize_if_done(ticker)
            return

        # 2) Entry check (only once per ticker per day, strictly at 5m bar completion: minute % 5 == 4)
        if ticker in self.fired_today:
            return
        if (last_hm % 100) % 5 != 4:
            return
        # Next entry minute window check (ET 08:00 ~ 15:15, excluding 09:15 ~ 09:30)
        next_min_total = (last_hm // 100) * 60 + (last_hm % 100) + 1
        nhm = (next_min_total // 60) * 100 + (next_min_total % 60)
        if nhm < 800 or (915 <= nhm <= 930) or nhm >= 1515:
            return
        # Universe, price band ($5-$10 blocked), liquidity floor, F1 5m crash filter
        if not (1.0 <= cl1 <= 20.0) or (5.0 <= cl1 < 10.0):
            return
        if dv_1m < self.min_dv_1m:
            return
        if len(df1) >= 6:
            c_prev5 = float(df1.iloc[-6]["close"])
            if c_prev5 > 0 and (cl1 - c_prev5) / c_prev5 <= -0.04:
                return

        b5 = self._build_5m_bars(df1)
        if len(b5) < self.mfi_len + self.pivot_left + 3:
            return
        o5 = b5["open"].to_numpy(dtype=np.float64)
        h5 = b5["high"].to_numpy(dtype=np.float64)
        l5 = b5["low"].to_numpy(dtype=np.float64)
        c5 = b5["close"].to_numpy(dtype=np.float64)
        v5 = b5["volume"].to_numpy(dtype=np.float64)
        mfi5 = self._calc_mfi_np((h5 + l5 + c5) / 3.0, v5, self.mfi_len)

        k = len(c5) - 1
        # Must be green confirming 5m bar
        if c5[k] <= o5[k]:
            return
        # Causal scan of confirmed pivot lows strictly up to k (p <= k - right)
        p_check = k - self.pivot_right
        if p_check < self.pivot_left + 2 or np.isnan(mfi5[p_check]):
            return
        win_cur = l5[p_check - self.pivot_left : p_check + self.pivot_right + 1]
        if l5[p_check] > float(np.min(win_cur)):
            return
        # Find most recent prior confirmed pivot low
        prev_piv = None
        for p in range(p_check - 1, self.pivot_left + 1, -1):
            if np.isnan(mfi5[p]):
                continue
            win_p = l5[p - self.pivot_left : p + self.pivot_right + 1]
            if l5[p] <= float(np.min(win_p)):
                prev_piv = (p, float(l5[p]), float(mfi5[p]))
                break
        if prev_piv is None:
            return
        pp, pl, po = prev_piv
        gap_bars = p_check - pp
        if not (self.pivot_left + 1 <= gap_bars <= 35):
            return
        if not (l5[p_check] < pl and mfi5[p_check] > po and mfi5[p_check] < self.osc_max):
            return

        # Triggered! Capture live Bid/Ask/Spread snapshot immediately (shadow only, no real order)
        sp_info = self._capture_live_spread(ticker, exchange, cl1)
        mkt_ep = round_price(sp_info["ask"] * 1.001) if sp_info["ask"] > 0 else round_price(cl1 * 1.005)
        captures_so_far = len(self.seen_tickers_today)
        self.fired_today.add(ticker)
        self.positions[ticker] = {
            "date": date_str,
            "exchange": exchange,
            "signal_time_et": f"{last_hm // 100:02d}:{last_hm % 100:02d}:00",
            "signal_close": cl1,
            "last_price": cl1,
            "last_et": now_et,
            "dv_1m": dv_1m,
            "captures_so_far": captures_so_far,
            "bid_price": sp_info["bid"],
            "ask_price": sp_info["ask"],
            "spread_pct": sp_info["spread_pct"],
            "ask_gap_pct": sp_info["ask_gap_pct"],
            "would_pass_spread_3pct": sp_info["pass_spr"],
            "would_pass_price_guard_1pct": sp_info["pass_pg"],
            "mfi_prev": po,
            "mfi_curr": float(mfi5[p_check]),
            "piv_low_prev": pl,
            "piv_low_curr": float(l5[p_check]),
            "lim_checked": False,
            "lim_filled": False,
            "lim": {"entry_price": 0.0, "entry_et": now_et, "closed": False},
            "mkt": {"entry_price": mkt_ep, "entry_et": now_et, "closed": False},
            "compare": {
                tag: {
                    "lim": {"entry_price": 0.0, "entry_et": now_et, "closed": False},
                    "mkt": {"entry_price": mkt_ep, "entry_et": now_et, "closed": False},
                }
                for tag, _, _, _ in self.COMPARE_VARIANTS
            },
        }
        self.logger.info(
            f"👁️ [S5 SHADOW SIGNAL] {ticker} | close=${cl1:.4f} dv=${dv_1m:,.0f} capCnt={captures_so_far} | "
            f"MFI {po:.1f}->{mfi5[p_check]:.1f} | Bid=${sp_info['bid']:.4f} Ask=${sp_info['ask']:.4f} "
            f"Spr={sp_info['spread_pct']:.2f}% (Pass3%={sp_info['pass_spr']}, PG1%={sp_info['pass_pg']})"
        )


class VirtualCombinedEngine:
    """
    [Virtual Combined Paper Engine]
    전략1(EMA)과 전략2(Alpha)를 FIFO 공유 자본 풀(seed=1.0)로 결합하여
    실전봇 1분봉 루프 후단에서 실시간 가상 매매를 집행하고 기록하는 엔진.
    """
    def __init__(self, kis_api=None, initial_capital: float = 2000.0):
        self.kis = kis_api
        self.logger = get_logger("VirtualCombined")
        self.initial_capital = float(initial_capital)
        self.balance = float(initial_capital)
        self.total_equity = float(initial_capital)
        self.daily_realized_pnl = 0.0
        
        # 포지션 관리: {ticker: {...}}
        self.positions: Dict[str, Dict[str, Any]] = {}
        
        # 1. 공유 자본 관리자 (seed=1.0)
        self.capital_manager = SharedCapitalManager(seed=1.0)
        
        # 2. 가상 체결 엔진 (Paper Execution Engine)
        self.execution_engine = VirtualExecutionEngine(kis_api)
        
        # 3. 전략 서브모듈
        self.strategy_ema = EmaStrategy()
        self.strategy_alpha = AlphaLiveAdapter()
        
        # 4. 저장소 경로
        self.log_dir = Path(__file__).resolve().parent.parent / "logs" / "paper"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.skipped_signals_file = self.log_dir / "skipped_signals.csv"

        # 5. S5(TV31_5m_MFI_BullDiv) 그림자 관찰 추적기 (완전 격리: balance/positions/paper_trades 무간섭)
        self.s5_tracker = S5MfiDivShadowTracker(kis_api=kis_api, log_dir=self.log_dir)

        self.logger.info(
            f"🧪 [VirtualCombinedEngine] 가상 결합 엔진 초기화 완료 | "
            f"초기 시드: ${self.initial_capital:,.2f} | 공유자본풀: 1.0 (EMA: 0.5슬롯, Alpha: 전량스윕) | S5 Shadow ON"
        )

    def daily_reset(self):
        """[Daily Reset] 날짜 변경 시 가상 상태 초기화"""
        self.capital_manager.reset()
        self.positions.clear()
        self.daily_realized_pnl = 0.0
        self.strategy_ema.daily_reset()
        self.strategy_alpha.daily_reset()
        if hasattr(self, "s5_tracker") and self.s5_tracker is not None:
            try:
                self.s5_tracker.daily_reset()
            except Exception as s5_err:
                self.logger.warning(f"⚠️ [S5Shadow Reset Error] {s5_err}")
        self.total_equity = self.balance
        self.logger.info("🔄 [VirtualCombinedEngine] 일일 자본 및 세션 상태 초기화 완료")

    def force_eod_exit(self, now_time: datetime.datetime):
        """[EOD Cutoff] 장 마감 강제 가상 청산"""
        if hasattr(self, "s5_tracker") and self.s5_tracker is not None:
            try:
                self.s5_tracker.force_eod_exit(now_time)
            except Exception as s5_err:
                self.logger.warning(f"⚠️ [S5Shadow EOD Error] {s5_err}")
        if not self.positions:
            return
        self.logger.warning(f"⏰ [VirtualTrack EOD] 가상 포지션 {len(self.positions)}개 일괄 청산 실행")
        for ticker in list(self.positions.keys()):
            pos = self.positions[ticker]
            cur_price = pos.get('current_price', pos.get('entry_price', 0.0))
            self._execute_paper_sell(ticker, reason="FORCE_EOD_EXIT", signal_price=cur_price, now_time=now_time)

    def _log_skipped_signal(self, date_str: str, strategy: str, ticker: str, entry_time_str: str, reason: str, available_cap: float):
        """스킵 신호 로깅 (결합 벤치마크 규격 100% 호환)"""
        today_code = date_str.replace("-", "")
        daily_csv = self.log_dir / f"skipped_signals_{today_code}.csv"
        
        fieldnames = ["date", "strategy", "ticker", "entry_time", "reason", "available_capital_at_skip"]
        row = {
            "date": date_str,
            "strategy": strategy,
            "ticker": ticker,
            "entry_time": entry_time_str,
            "reason": reason,
            "available_capital_at_skip": round(available_cap, 4)
        }

        for target_file in [self.skipped_signals_file, daily_csv]:
            file_exists = target_file.exists()
            try:
                with open(target_file, "a", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames)
                    if not file_exists:
                        writer.writeheader()
                    writer.writerow(row)
            except Exception as e:
                self.logger.error(f"⚠️ [Skip Log Error] 스킵 로그 기록 실패: {e}")

        self.logger.info(
            f"🚫 [VIRTUAL SKIP] [{strategy}] {ticker} | 사유: {reason} | 잔여가용자본: {available_cap*100:.1f}%"
        )

    def _execute_paper_buy(self, ticker: str, strategy: str, qty: int, signal_price: float, capital_frac: float, now_time: datetime.datetime, extra_info: Optional[Dict] = None) -> bool:
        """가상 매수 집행 및 포트폴리오/자본풀 반영"""
        res = self.execution_engine.execute_paper_buy(
            ticker=ticker,
            qty=qty,
            signal_price=signal_price,
            exchange="NAS"
        )

        if not res or res.get('rt_cd') != '0':
            self.logger.error(f"❌ [Virtual Buy Fail] {ticker} 가상 체결 실패")
            return False

        output = res.get('output', {})
        fill_price = float(output.get('fill_price', signal_price))
        cost = fill_price * qty * 1.001  # 수수료 0.1% 반영

        self.balance -= cost
        pos_record = {
            'ticker': ticker,
            'strategy': strategy,
            'qty': qty,
            'entry_price': fill_price,
            'current_price': fill_price,
            'highest_price': fill_price,
            'entry_time': now_time,
            'capital_frac': capital_frac,
            'tp_pct': (extra_info.get('tp_pct', 0.07) if extra_info else 0.07),
            'sl_pct': (extra_info.get('sl_pct', -0.10) if extra_info else -0.10),
            'max_hold_min': (extra_info.get('max_hold_min', 0) if extra_info else 0)
        }
        self.positions[ticker] = pos_record

        # 자본 사용량 갱신
        self.capital_manager.used += capital_frac
        
        # 총자산 재계산
        curr_stock_val = sum(p['qty'] * p['current_price'] for p in self.positions.values())
        self.total_equity = self.balance + curr_stock_val

        self.logger.info(
            f"⚡ [VIRTUAL BUY FILLED] {ticker} ({strategy}) | {qty}주 @ ${fill_price:.4f} | "
            f"슬롯: {capital_frac*100:.1f}% | 자본사용률: {self.capital_manager.used*100:.1f}% | 잔고: ${self.balance:,.2f}"
        )
        return True

    def _execute_paper_sell(self, ticker: str, reason: str, signal_price: float, now_time: datetime.datetime):
        """가상 매도 집행 및 포트폴리오/자본풀 반환"""
        if ticker not in self.positions:
            return

        pos = self.positions[ticker]
        qty = pos['qty']
        entry_price = pos['entry_price']
        capital_frac = pos.get('capital_frac', 0.5)
        strat = pos.get('strategy', 'EMA')

        res = self.execution_engine.execute_paper_sell(
            ticker=ticker,
            qty=qty,
            entry_price=entry_price,
            signal_price=signal_price,
            reason=reason,
            exchange="NAS"
        )

        fill_price = signal_price
        if res and res.get('rt_cd') == '0':
            output = res.get('output', {})
            fill_price = float(output.get('fill_price', signal_price))

        revenue = fill_price * qty * 0.999  # 수수료 0.1% 반영
        pnl = revenue - (entry_price * qty)
        self.daily_realized_pnl += pnl
        self.balance += revenue

        # 자본풀 반환 (FIFO Release)
        self.capital_manager.used = max(0.0, self.capital_manager.used - capital_frac)
        del self.positions[ticker]

        # 총자산 재계산
        curr_stock_val = sum(p['qty'] * p['current_price'] for p in self.positions.values())
        self.total_equity = self.balance + curr_stock_val

        self.logger.info(
            f"🔴 [VIRTUAL SELL FILLED] {ticker} ({strat}) | {qty}주 @ ${fill_price:.4f} | "
            f"사유: {reason} | PnL: ${pnl:+,.2f} | 잔여 자본사용률: {self.capital_manager.used*100:.1f}% | 잔고: ${self.balance:,.2f}"
        )

    def on_candle(self, ticker: str, df: pd.DataFrame, now_time: datetime.datetime):
        """
        [1분봉 확정 이벤트 훅]
        실전 매수/매도 검사 및 주문 전송이 완전히 완료된 직후 호출됩니다.
        (실전 계좌 주문 지연 0ms 보장)
        """
        if df is None or df.empty or len(df) < 5:
            return

        # 0. S5(TV31) 그림자 추적 (완전 독립, 실전/기존 VirtualTrack 상태 무간섭)
        if hasattr(self, "s5_tracker") and self.s5_tracker is not None:
            try:
                self.s5_tracker.on_candle(ticker, df, now_time=now_time)
            except Exception as s5_err:
                self.logger.warning(f"⚠️ [S5Shadow Hook Error] {ticker}: {s5_err}")

        curr_bar = df.iloc[-1]
        curr_price = float(curr_bar['close'])
        date_str = now_time.strftime("%Y-%m-%d")
        time_str = now_time.strftime("%Y-%m-%d %H:%M:%S")

        # =================================================================
        # 1. 기존 가상 포지션 청산 조건 검사 (Exit Check)
        # =================================================================
        if ticker in self.positions:
            pos = self.positions[ticker]
            pos['current_price'] = curr_price
            if curr_price > pos.get('highest_price', 0):
                pos['highest_price'] = curr_price

            strat = pos.get('strategy', 'EMA')
            exit_signal = None

            if strat == 'EMA':
                exit_signal = self.strategy_ema.check_exit(
                    ticker=ticker,
                    position=pos,
                    current_price=curr_price,
                    now_time=now_time
                )
            else:  # ALPHA
                exit_signal = self.strategy_alpha.check_exit(
                    ticker=ticker,
                    position=pos,
                    current_price=curr_price,
                    now_time=now_time
                )

            if exit_signal and exit_signal.get('type') == 'SELL':
                reason = exit_signal.get('reason', 'UNKNOWN_EXIT')
                self._execute_paper_sell(ticker, reason, curr_price, now_time)
                return

        # =================================================================
        # 2. 신규 가상 진입 신호 평가 (Entry Check)
        # =================================================================
        if ticker in self.positions:
            return  # 이미 보유 중이면 추가 진입 안 함

        # 후보 신호 수집 (동일 분 충돌 시 전략1 EMA 우선 순회 원칙)
        candidates = []

        # 2.1 전략1 (EMA) 신호 확인
        ema_sig = self.strategy_ema.check_entry(ticker, df, now_time=now_time)
        if ema_sig and isinstance(ema_sig, dict) and ema_sig.get('type') == 'BUY':
            candidates.append({
                'strategy': 'EMA',
                'ticker': ticker,
                'price': float(ema_sig.get('price', curr_price)),
                'extra': ema_sig
            })

        # 2.2 전략2 (Alpha) 신호 확인
        alpha_sig = self.strategy_alpha.check_entry(ticker, df, now_time=now_time)
        if alpha_sig and isinstance(alpha_sig, dict) and alpha_sig.get('type') == 'BUY':
            candidates.append({
                'strategy': 'ALPHA',
                'ticker': ticker,
                'price': float(alpha_sig.get('price', curr_price)),
                'extra': alpha_sig
            })

        if not candidates:
            return

        # =================================================================
        # 3. FIFO 공유 자본 풀 배분 및 스킵 판정 (SharedCapitalManager)
        # =================================================================
        for cand in candidates:
            strat = cand['strategy']
            p_entry = cand['price']
            extra = cand.get('extra', {})
            available = self.capital_manager.get_available_capital()

            if strat == 'EMA':
                if getattr(Config, 'USE_RISK_FILTER', True):
                    min_band = float(getattr(Config, 'RISK_PRICE_BAND_MIN', 5.0))
                    max_band = float(getattr(Config, 'RISK_PRICE_BAND_MAX', 10.0))
                    if min_band <= p_entry < max_band:
                        continue
                # 전략1: 슬롯 0.5 고정 요구 (가용자본 >= 0.5)
                if available < 0.5 - self.capital_manager.epsilon:
                    self._log_skipped_signal(
                        date_str=date_str,
                        strategy=strat,
                        ticker=ticker,
                        entry_time_str=time_str,
                        reason="INSUFFICIENT_CAPITAL",
                        available_cap=available
                    )
                    continue

                size = 0.5
                alloc_dollar = self.total_equity * size
                qty = int(alloc_dollar // p_entry) if p_entry > 0 else 0

                if qty <= 0:
                    self._log_skipped_signal(
                        date_str=date_str,
                        strategy=strat,
                        ticker=ticker,
                        entry_time_str=time_str,
                        reason="ZERO_QTY_ROUNDING",
                        available_cap=available
                    )
                    continue

                # 체결 집행
                self._execute_paper_buy(
                    ticker=ticker,
                    strategy=strat,
                    qty=qty,
                    signal_price=p_entry,
                    capital_frac=size,
                    now_time=now_time,
                    extra_info=extra
                )
                break  # 한 종목에 대해 진입 성공 시 종료

            elif strat == 'ALPHA':
                # 전략2: 잔여 가용자본 전부 스윕 (available > 0)
                if available <= 0.0001:
                    self._log_skipped_signal(
                        date_str=date_str,
                        strategy=strat,
                        ticker=ticker,
                        entry_time_str=time_str,
                        reason="INSUFFICIENT_CAPITAL",
                        available_cap=available
                    )
                    continue

                alpha_max_frac = float(getattr(Config, 'ALPHA_MAX_CAPITAL_FRAC', 0.5))
                size = min(available, alpha_max_frac)
                alloc_dollar = self.total_equity * size
                qty = int(alloc_dollar // p_entry) if p_entry > 0 else 0

                if qty <= 0:
                    self._log_skipped_signal(
                        date_str=date_str,
                        strategy=strat,
                        ticker=ticker,
                        entry_time_str=time_str,
                        reason="ZERO_QTY_ROUNDING",
                        available_cap=available
                    )
                    continue

                # 체결 집행
                self._execute_paper_buy(
                    ticker=ticker,
                    strategy=strat,
                    qty=qty,
                    signal_price=p_entry,
                    capital_frac=size,
                    now_time=now_time,
                    extra_info=extra
                )
                break
