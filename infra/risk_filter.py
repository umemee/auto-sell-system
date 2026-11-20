# infra/risk_filter.py
import datetime
import pytz
import json
import os
from typing import Dict, Optional, Set, Tuple
from pathlib import Path
from config import Config
from infra.utils import get_logger

PERSISTENT_LOSS_FILE = "loss_blacklist.json"

class TradeRiskFilter:
    """
    [TradeRiskFilter - 3중 매수 차단 필터 엔진 (60일 TTL 동기화)]
    1. 시간대 필터: ET 09:15 ~ 09:30
    2. 주가대 필터: $5.00 <= entry_price < $10.00
    3. 손절 종목 재진입 필터: EMA 손절 발생일 기준 TTL(기본 60일) 쿨다운 + JSON 파일 영구 동기화
    """

    def __init__(self, db_conn=None):
        self.logger = get_logger("RiskFilter")
        self.db_conn = db_conn
        self.loss_blacklist: Set[str] = set()
        self.loss_blacklist_dates: Dict[str, str] = {}
        
        # 설정값 로드
        self.enabled = getattr(Config, 'USE_RISK_FILTER', True)
        self.block_start_et = getattr(Config, 'RISK_TIME_BLOCK_START_ET', "09:15")
        self.block_end_et = getattr(Config, 'RISK_TIME_BLOCK_END_ET', "09:30")
        self.price_band_min = float(getattr(Config, 'RISK_PRICE_BAND_MIN', 5.0))
        self.price_band_max = float(getattr(Config, 'RISK_PRICE_BAND_MAX', 10.0))
        self.block_loss_tickers = getattr(Config, 'BLOCK_PREVIOUS_LOSS_TICKERS', True)
        self.loss_ttl_days = getattr(Config, 'LOSS_BLACKLIST_TTL_DAYS', 60)

        # 1. Config에 정의된 초기 목록 탑재 (기본 빈 리스트; 하위 호환용 유지)
        initial_tickers = getattr(Config, 'INITIAL_LOSS_TICKERS', [])
        self.loss_blacklist.update(initial_tickers)

        # 2. 로컬 영구 파일 및 DB 로드
        self._load_persistent_loss_tickers()

    @staticmethod
    def _parse_date(date_str: str) -> Optional[datetime.date]:
        try:
            return datetime.datetime.strptime(str(date_str).strip()[:10], "%Y-%m-%d").date()
        except Exception:
            return None

    def _prune_expired_losses(self, reference_date: Optional[datetime.date] = None) -> bool:
        """TTL 만료된 손절 종목을 메모리에서 정리하고 변경 여부를 반환"""
        if self.loss_ttl_days is None or self.loss_ttl_days <= 0:
            return False

        if reference_date is None:
            reference_date = datetime.datetime.now(pytz.timezone('US/Eastern')).date()

        expired = []
        for tkr, d_str in list(self.loss_blacklist_dates.items()):
            loss_dt = self._parse_date(d_str)
            if loss_dt is None or (reference_date - loss_dt).days > self.loss_ttl_days:
                expired.append(tkr)

        for tkr in expired:
            self.loss_blacklist_dates.pop(tkr, None)
            self.loss_blacklist.discard(tkr)

        if expired:
            self.logger.info(f"🧹 [RiskFilter] {self.loss_ttl_days}일 TTL 만료 손절 종목 해제: {expired}")
            return True
        return False

    def _load_persistent_loss_tickers(self):
        """파일 및 DB에서 손절 목록 복원 ({ticker: 'YYYY-MM-DD'} 딕셔너리 기반 TTL 지원)"""
        modified = False
        if os.path.exists(PERSISTENT_LOSS_FILE):
            try:
                with open(PERSISTENT_LOSS_FILE, "r", encoding="utf-8") as f:
                    saved_data = json.load(f)
                if isinstance(saved_data, dict):
                    for tkr, d_str in saved_data.items():
                        if self._parse_date(d_str) is not None:
                            self.loss_blacklist_dates[str(tkr)] = str(d_str)[:10]
                            self.loss_blacklist.add(str(tkr))
                    modified = self._prune_expired_losses()
                elif isinstance(saved_data, list):
                    # 날짜 없는 구버전(list) 영구 차단 포맷은 TTL 전환에 따라 일괄 만료 정리
                    self.logger.info(
                        f"🧹 [RiskFilter] 날짜 미기재 구버전 {PERSISTENT_LOSS_FILE} ({len(saved_data)}개) TTL 전환 정리"
                    )
                    modified = True
                self.logger.info(f"💾 [RiskFilter] 파일에서 손절 종목 {len(self.loss_blacklist)}개 복원 완료")
            except Exception as e:
                self.logger.error(f"⚠️ [RiskFilter] 손절 목록 파일 로드 실패: {e}")

        # DB 로드 (연결이 있을 경우)
        if self.db_conn:
            try:
                cursor = self.db_conn.cursor()
                cursor.execute("SELECT DISTINCT ticker FROM trade_logs WHERE pnl < 0")
                for row in cursor.fetchall():
                    self.loss_blacklist.add(row[0])
            except Exception as e:
                self.logger.error(f"⚠️ [RiskFilter] 손절 종목 DB 로드 실패: {e}")

        if modified:
            self._save_persistent_loss_tickers()

    def _save_persistent_loss_tickers(self):
        """손절 목록({ticker: 'YYYY-MM-DD'})을 파일에 즉시 영구 저장"""
        try:
            with open(PERSISTENT_LOSS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.loss_blacklist_dates, f, indent=4)
        except Exception as e:
            self.logger.error(f"⚠️ [RiskFilter] 손절 목록 파일 저장 실패: {e}")

    def register_trade_result(
        self, ticker: str, pnl: float, reason: str = "", event_time_et: Optional[datetime.datetime] = None
    ):
        """손절 발생 시 ET 거래일 기준 타임스탬프와 함께 메모리·영구 파일에 저장"""
        if pnl < 0 or reason in ["STOP_LOSS", "TIME_CUT_LOSS"]:
            tz_et = pytz.timezone('US/Eastern')
            if event_time_et is None:
                dt_et = datetime.datetime.now(tz_et)
            elif event_time_et.tzinfo is None:
                dt_et = tz_et.localize(event_time_et)
            else:
                dt_et = event_time_et.astimezone(tz_et)

            loss_date_str = dt_et.strftime("%Y-%m-%d")
            self.loss_blacklist.add(ticker)
            self.loss_blacklist_dates[ticker] = loss_date_str
            self._prune_expired_losses(reference_date=dt_et.date())
            self._save_persistent_loss_tickers()
            pnl_pct_val = pnl * 100.0 if abs(pnl) <= 1.0 else pnl
            self.logger.warning(
                f"🚫 [RiskFilter:Blacklist] 손절 발생 종목 {self.loss_ttl_days}일 차단 등록: {ticker} "
                f"(손절일: {loss_date_str}, PnL: {pnl_pct_val:.2f}%, 사유: {reason}) | 유효 차단 종목: {len(self.loss_blacklist)}개"
            )

    def is_order_blocked(
        self, ticker: str, price: float, current_time_et: Optional[datetime.datetime] = None,
        strategy: str = "EMA", signal_bar_hm: Optional[int] = None
    ) -> Tuple[bool, Optional[str]]:
        if not self.enabled:
            return False, None

        if current_time_et is None:
            tz_et = pytz.timezone('US/Eastern')
            current_time_et = datetime.datetime.now(tz_et)
        elif current_time_et.tzinfo is None:
            tz_et = pytz.timezone('US/Eastern')
            current_time_et = tz_et.localize(current_time_et)

        reasons = []
        strat_upper = (strategy or "EMA").upper()

        # 1. 시간대 필터 (ET 09:15 ~ 09:30 / KST 22:15~22:30 또는 표준시 23:15~23:30)
        # [2026-11-11 Case 2 동기화] Alpha 전략의 09:14 완성봉 신호가 마감 직후(09:15:00~09:15:29 ET) 주문될 때는 예외 허용
        # (EMA 전략 전체 및 Alpha 09:16 이후 진입은 여전히 엄격 차단)
        start_h, start_m = map(int, self.block_start_et.split(':'))
        end_h, end_m = map(int, self.block_end_et.split(':'))
        cur_min = current_time_et.hour * 60 + current_time_et.minute
        is_alpha_914_exception = (
            strat_upper == "ALPHA"
            and signal_bar_hm == 914
            and cur_min == (start_h * 60 + start_m)
            and current_time_et.second < 30
        )
        if (start_h * 60 + start_m) <= cur_min <= (end_h * 60 + end_m) and not is_alpha_914_exception:
            tz_kst = pytz.timezone('Asia/Seoul')
            cur_kst = current_time_et.astimezone(tz_kst)
            reasons.append(f"TIME_WINDOW (ET {self.block_start_et}~{self.block_end_et} / KST {cur_kst.strftime('%H:%M')})")

        # 2. 주가대 필터 ($5.00 <= price < $10.00)
        if self.price_band_min <= price < self.price_band_max:
            reasons.append(f"PRICE_BAND (${self.price_band_min:.2f}-${self.price_band_max:.2f}, current: ${price:.2f})")

        # 3. 과거 손절 종목 재진입 필터 (EMA 손절 후 TTL 만료 체크 포함)
        if self.block_loss_tickers and strat_upper != "ALPHA":
            if self._prune_expired_losses(reference_date=current_time_et.date()):
                self._save_persistent_loss_tickers()
            if ticker in self.loss_blacklist:
                reasons.append("PREVIOUS_LOSS_TICKER")

        if reasons:
            combined_reason = ", ".join(reasons)
            tz_kst = pytz.timezone('Asia/Seoul')
            now_kst = current_time_et.astimezone(tz_kst)
            self.logger.info(
                f"[{now_kst.strftime('%Y-%m-%d %H:%M:%S')}] [BLOCK] "
                f"Ticker: {ticker} | Price: ${price:.2f} | Reason: {combined_reason}"
            )
            return True, combined_reason

        return False, None

    def reset_daily(self):
        """일일 리셋: Config 기본 목록 유지하면서 TTL 기준 파일 동기화"""
        initial_tickers = getattr(Config, 'INITIAL_LOSS_TICKERS', [])
        self.loss_blacklist.clear()
        self.loss_blacklist_dates.clear()
        self.loss_blacklist.update(initial_tickers)
        self._load_persistent_loss_tickers()
        self.logger.info(f"✨ [RiskFilter] 일일 리셋 완료 (유지 중인 차단 종목: {len(self.loss_blacklist)}개)")