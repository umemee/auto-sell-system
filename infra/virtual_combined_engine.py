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

        self.logger.info(
            f"🧪 [VirtualCombinedEngine] 가상 결합 엔진 초기화 완료 | "
            f"초기 시드: ${self.initial_capital:,.2f} | 공유자본풀: 1.0 (EMA: 0.5슬롯, Alpha: 전량스윕)"
        )

    def daily_reset(self):
        """[Daily Reset] 날짜 변경 시 가상 상태 초기화"""
        self.capital_manager.reset()
        self.positions.clear()
        self.daily_realized_pnl = 0.0
        self.strategy_ema.daily_reset()
        self.strategy_alpha.daily_reset()
        self.total_equity = self.balance
        self.logger.info("🔄 [VirtualCombinedEngine] 일일 자본 및 세션 상태 초기화 완료")

    def force_eod_exit(self, now_time: datetime.datetime):
        """[EOD Cutoff] 장 마감 강제 가상 청산"""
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
