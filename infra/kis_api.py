# infra/kis_api.py
import sys
import os
import requests
import json
import pandas as pd
import time
import datetime
import pytz
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# -----------------------------------------------------------
# [필수] 상위 폴더(config.py가 있는 곳)를 인식하도록 경로 강제 추가
# -----------------------------------------------------------
current_dir = os.path.dirname(os.path.abspath(__file__)) 
root_dir = os.path.dirname(current_dir)                  
sys.path.append(root_dir)                                

from config import Config
from infra.utils import get_logger, log_api_call, round_price

class KisApi:
    """
    [한국투자증권 API 래퍼 클래스 v5.3]
    - 핵심 변경사항: 'Smart Retry' 로직 도입
    - 역할: 시세 조회, 잔고 확인, 주문 전송 등 서버와의 모든 통신 담당
    - 안전장치: 네트워크 불안정(Timeout) 시 즉시 포기하지 않고 3회 재시도 수행
    """
    def __init__(self, token_manager):
        self.tm = token_manager
        self.base_url = Config().BASE_URL
        
        # 로거 설정
        self.logger = get_logger("KisApi")
        
        self.headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": "",
            "appkey": Config().APP_KEY,
            "appsecret": Config.APP_SECRET,
            "tr_id": "",
            "custtype": "P"
        }
        self._last_selected_cash = None
        self.last_buyable_cash_raw = {}
        self.last_spread_cache = {}
        self.last_sell_market_price = 0.0
        
        # [Smart Retry] 세션 설정 (HTTP 연결 풀링 및 재시도)
        # requests.get을 매번 새로 만드는 것보다 Session을 쓰면 훨씬 빠르고 안정적입니다.
        self.session = requests.Session()
        retries = Retry(
            total=3,                # 최대 3번 재시도
            backoff_factor=0.3,     # 0.3초, 0.6초, 1.2초... 간격으로 대기
            status_forcelist=[500, 502, 503, 504], # 서버 에러 시 재시도
            allowed_methods=["GET"] # GET 요청만 재시도 (주문(POST)은 중복 위험으로 제외)
        )
        self.session.mount('https://', HTTPAdapter(max_retries=retries))

    def _update_headers(self, tr_id):
        """API 호출 전 토큰과 TR_ID(거래코드)를 헤더에 갱신"""
        self.headers["authorization"] = f"Bearer {self.tm.get_token()}"
        self.headers["tr_id"] = tr_id
        
        # [모의투자 자동 변환 로직]
        if "vts" in self.base_url and tr_id.startswith("T"):
            self.headers["tr_id"] = "V" + tr_id[1:]

    def _safe_float(self, val):
        """문자열 숫자를 안전하게 float로 변환"""
        try:
            if not val: return 0.0
            return float(str(val).replace(",", ""))
        except Exception:
            return 0.0
            
    def _get_lookup_excd(self, exchange):
        """거래소 코드 변환 (NASD -> NAS, NYS -> NYS, AMS -> AMS)"""
        excd_map = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS", "NAS": "NAS", "NYS": "NYS", "AMS": "AMS"}
        if not exchange:
            return "NAS"
        norm = str(exchange).strip().upper()
        return excd_map.get(norm, norm)

    def _get_order_exch(self, exchange):
        """조회 거래소 코드를 주문 거래소 코드로 변환 (NAS->NASD, AMS->AMEX, NYS->NYSE)"""
        norm = str(exchange).strip().upper() if exchange else "NASD"
        order_exch_map = {"NAS": "NASD", "AMS": "AMEX", "AMEX": "AMEX", "NYS": "NYSE", "NASD": "NASD", "NYSE": "NYSE"}
        return order_exch_map.get(norm, norm if norm in ["NASD", "AMEX", "AMS", "NYSE"] else "NASD")

    # =================================================================
    # 🛠️ [핵심] 스마트 요청 처리기 (Smart Request Handler)
    # =================================================================
    def _fetch_with_retry(self, path, params, tr_id, method="GET", timeout=3):
        """
        [공통 함수] 모든 조회 요청은 이 함수를 거쳐갑니다.
        - 자동으로 헤더를 갱신하고
        - 타임아웃 발생 시 재시도하며
        - 에러를 우아하게(Graceful) 처리합니다.
        """
        self._update_headers(tr_id)
        url = f"{self.base_url}{path}"
        
        # [NEW] 로깅용 종목코드 자동 추출
        sym = params.get('SYMB') or params.get('ITEM_CD') or params.get('PDNO') or ""
        sym_log = f" [{sym}]" if sym else ""
        
        try:
            # Session을 사용하여 재시도 로직 적용
            if method == "GET":
                res = self.session.get(url, headers=self.headers, params=params, timeout=timeout)
            else:
                # POST는 재시도 로직을 함부로 쓰면 안 됨 (주문 중복 위험)
                res = requests.post(url, headers=self.headers, json=params, timeout=timeout)
            
            # 응답 코드가 200이 아니면 에러 발생
            res.raise_for_status()
            
            # JSON 파싱
            data = res.json()
            
            # KIS API 자체 에러 코드 확인 (rt_cd가 0이 아니면 실패)
            if data.get('rt_cd') != '0':
                # 단, 장 종료 등 흔한 메시지는 로그 레벨을 낮출 수 있음
                msg = data.get('msg1')
                self.logger.warning(f"⚠️ API 호출 실패{sym_log} [{tr_id}]: {msg}")
                return None
                
            return data
            
        except requests.exceptions.Timeout:
            self.logger.error(f"⏳ [Timeout] 요청 시간 초과{sym_log}: {tr_id}")
            return None
        except requests.exceptions.RequestException as e:
            self.logger.error(f"💥 [Network Error] 통신 실패{sym_log}: {e}")
            return None
        except json.JSONDecodeError:
            self.logger.error(f"📝 [JSON Error] 응답 데이터 파싱 실패{sym_log}")
            return None

    # =================================================================
    # 💰 [자산 관련] 예수금 및 잔고 조회
    # =================================================================

    @log_api_call("예수금 조회(주문가능)")
    def get_buyable_cash(self, symbol="AAPL"):
        """
        [공식 규격서: TTTS3007R 해외주식 매수가능금액조회]
        - 1순위: ovrs_ord_psbl_amt (해외주문가능금액 - MTS "외화" 기준 금액, 미결제 매도재사용금액 포함)
        - 2순위 Fallback: ord_psbl_frcr_amt (주문가능외화금액 - 순수 외화 결제 완료 금액)
        - 3순위 Fallback: frcr_ord_psbl_amt1 (외화주문가능금액1 - MTS "통합증거금" 기준 금액)
        """
        path = "/uapi/overseas-stock/v1/trading/inquire-psamount"
        params = {
            "CANO": Config.CANO,
            "ACNT_PRDT_CD": Config.ACNT_PRDT_CD,
            "OVRS_EXCG_CD": "NASD", 
            "OVRS_ORD_UNPR": "0",
            "ITEM_CD": symbol
        }
        
        # [Smart Retry] 적용
        data = self._fetch_with_retry(path, params, "TTTS3007R", timeout=3)
        
        if not data or not isinstance(data.get('output'), dict):
            self.logger.warning(f"⚠️ [예수금 조회] 응답 데이터 없음 또는 비정상 output: {data}")
            return 0.0

        output = data['output']
        candidate_fields = [
            ("ovrs_ord_psbl_amt", "해외주문가능금액(외화)"),
            ("ord_psbl_frcr_amt", "주문가능외화금액"),
            ("frcr_ord_psbl_amt1", "외화주문가능금액1(통합)"),
        ]

        # [C1] 원응답 후보 금액 필드 전체 추출 (매도재사용금액 sll_ruse_psbl_amt 포함)
        raw_amt_fields = {
            "ovrs_ord_psbl_amt": output.get("ovrs_ord_psbl_amt"),
            "ord_psbl_frcr_amt": output.get("ord_psbl_frcr_amt"),
            "sll_ruse_psbl_amt": output.get("sll_ruse_psbl_amt"),
            "frcr_ord_psbl_amt1": output.get("frcr_ord_psbl_amt1"),
        }
        self.last_buyable_cash_raw = raw_amt_fields
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for field_name, desc in candidate_fields:
            raw_val = output.get(field_name)
            val = self._safe_float(raw_val)
            if val > 0:
                self.logger.debug(
                    f"🔍 [get_buyable_cash DEBUG] 시각: {now_str} | API 원응답 금액 필드: {raw_amt_fields} | 파싱된 금액: ${val:,.2f}"
                )
                # [C1] 선택된 값이 직전 호출 값과 달라졌을 때만 INFO 기록 (동일 값이면 기록 생략)
                if not hasattr(self, '_last_selected_cash') or self._last_selected_cash != val:
                    self.logger.info(
                        f"💵 [예수금 조회 성공] {field_name}({desc}): ${val:,.2f} | "
                        f"원응답 후보 필드 전체: {raw_amt_fields}"
                    )
                    self._last_selected_cash = val
                return val

        # 모든 후보 필드가 0 이하 또는 결측인 경우
        self.logger.warning(
            f"⚠️ [예수금 조회] 가용 외화 필드가 모두 0 이하입니다. "
            f"(ord_psbl_frcr_amt={output.get('ord_psbl_frcr_amt')}, "
            f"ovrs_ord_psbl_amt={output.get('ovrs_ord_psbl_amt')}, "
            f"frcr_ord_psbl_amt1={output.get('frcr_ord_psbl_amt1')})"
        )
        return 0.0

    @log_api_call("잔고 조회")
    def get_balance(self):
        """
        [공식 규격서: TTTS3012R 해외주식 잔고]
        - output1: 보유 종목 리스트
          - ovrs_pdno: 해외상품번호 (symbol)
          - ovrs_cblc_qty: 해외잔고수량
          - ord_psbl_qty: 주문가능수량
          - pchs_avg_pric: 매입평균가격
          - evlu_pfls_rt: 평가손익율 (규격서 공식 필드명)
          - frcr_evlu_pfls_amt: 외화평가손익금액
          - now_pric2: 현재가격2
          - ovrs_excg_cd: 해외거래소코드
        """
        path = "/uapi/overseas-stock/v1/trading/inquire-balance"
        params = {
            "CANO": Config.CANO, 
            "ACNT_PRDT_CD": Config.ACNT_PRDT_CD, 
            "OVRS_EXCG_CD": "NASD", 
            "TR_CRCY_CD": "USD", 
            "CTX_AREA_FK200": "", 
            "CTX_AREA_NK200": ""
        }
        
        # [Smart Retry] 적용 (데이터가 크므로 timeout 10초)
        data = self._fetch_with_retry(path, params, "TTTS3012R", timeout=10)
        
        holdings = []
        if data:
            output1 = data.get('output1', [])
            if isinstance(output1, list):
                for item in output1:
                    qty = self._safe_float(item.get('ovrs_cblc_qty'))
                    if qty > 0:
                        avg_price = self._safe_float(item.get('pchs_avg_pric'))
                        # 공식 규격 필드명: evlu_pfls_rt, 하위 호환 Fallback: frcr_evlu_pfls_rt
                        pnl_pct_raw = item.get('evlu_pfls_rt')
                        if pnl_pct_raw is None or pnl_pct_raw == "":
                            pnl_pct_raw = item.get('frcr_evlu_pfls_rt')
                        pnl_pct = self._safe_float(pnl_pct_raw)

                        holdings.append({
                            "symbol": item.get('ovrs_pdno'),
                            "qty": qty,
                            "price": avg_price,
                            "pnl_pct": pnl_pct,
                            "ord_psbl_qty": self._safe_float(item.get('ord_psbl_qty')),
                            "now_pric2": self._safe_float(item.get('now_pric2')),
                            "evlu_pfls_amt": self._safe_float(item.get('frcr_evlu_pfls_amt')),
                            "exchange": item.get('ovrs_excg_cd', ''),
                            "name": item.get('ovrs_item_name', '')
                        })
        return holdings

    # =================================================================
    # 🔍 [시장 데이터] 랭킹 및 시세 조회
    # =================================================================

    @log_api_call("랭킹 조회(나스닥)")
    def get_ranking(self):
        """
        급등주 랭킹 조회 (등락률 상위) — 나스닥(NAS) 단일 조회
        """
        path = "/uapi/overseas-stock/v1/ranking/updown-rate"
        params = {
            "AUTH": "", "EXCD": "NAS", "GUBN": "1",
            "NDAY": "0", "VOL_RANG": "0", "KEYB": ""
        }
        data = self._fetch_with_retry(path, params, "HHDFS76290000", timeout=10)
        if data and data.get('output2'):
            results = data['output2']
            for item in results:
                item['_excd'] = "NAS"
            self.logger.info(f"[Ranking] 나스닥 등락률 랭킹 수신: {len(results)}개")
            return results

        self.logger.warning("⚠️ 나스닥 등락률 랭킹 실패 -> 거래량 순위로 우회 시도")
        return self._get_volume_ranking()

    def _get_volume_ranking(self):
        """[Fallback] 거래량 상위 종목 조회 (공식 규격서: HHDFS76310010 해외주식 거래량순위)"""
        path = "/uapi/overseas-stock/v1/ranking/trade-vol"
        params = {
            "AUTH": "",
            "EXCD": "NAS",
            "NDAY": "0",
            "PRC1": "",
            "PRC2": "",
            "VOL_RANG": "0",
            "KEYB": ""
        }
        data = self._fetch_with_retry(path, params, "HHDFS76310010", timeout=5)
        if data:
            results = data.get('output2') or data.get('output')
            if results and isinstance(results, list):
                for item in results:
                    item['_excd'] = "NAS"
                return results

        self.logger.error("❌ 랭킹 조회 최종 실패 (등락률 & 거래량 모두 응답 없음)")
        return []

    @log_api_call("현재가 상세 조회")
    def get_current_price(self, symbol, exchange="NAS"):
        """실시간 현재가 조회"""
        path = "/uapi/overseas-price/v1/quotations/price-detail"
        lookup_excd = self._get_lookup_excd(exchange) 
        params = {
            "AUTH": "", "EXCD": lookup_excd, "SYMB": symbol
        }
        
        data = self._fetch_with_retry(path, params, "HHDFS76200200", timeout=5)
        
        if data:
            return self._safe_float(data['output'].get('last', 0))
        return None

    def get_minute_candles(self, market, symbol, limit=800):
        """
        [수정 완료] 분봉 데이터 연속 조회 (Pagination)
        - 해결: KEYB를 '현지 시간'으로 설정하여 120개 제한 돌파
        - market 파라미터: "NAS"(나스닥), "AMS"(AMEX), "NYS"(NYSE), "NASD"(→NAS 자동변환)
        - AMS 종목(BATL 등) 분봉 조회 시 반드시 market="AMS" 로 호출할 것
        """
        path = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
        
        # 거래소 코드 변환
        lookup_excd = self._get_lookup_excd(market) if market else "NAS"
        
        all_data = []
        next_key = ""  # 초기값 공백
        
        # [Loop] 목표 개수를 채우거나 더 이상 데이터가 없을 때까지 반복
        while len(all_data) < limit:
            # 첫 요청은 NEXT="", 이후 요청부터는 NEXT="1"
            is_next = "1" if next_key else ""
            
            params = {
                "AUTH": "", 
                "EXCD": lookup_excd, 
                "SYMB": symbol,
                "NMIN": "1", 
                "PINC": "1", 
                "NEXT": is_next, 
                "NREC": "120", 
                "FILL": "",
                "KEYB": next_key  # 현지 시간 기준 키값
            }
            
            # API 호출
            data = self._fetch_with_retry(path, params, "HHDFS76950200", timeout=3)
            
            if not data or not data.get('output2'):
                break
            
            chunk = data['output2']
            if not chunk:
                break

            # -----------------------------------------------------------
            # 🛡️ 무한 루프 방지 (중복 데이터 체크)
            # -----------------------------------------------------------
            if all_data:
                # [기존 데이터 끝] vs [새 데이터 시작] 시간 비교
                last_saved_korea = all_data[-1]['kymd'] + all_data[-1]['khms']
                first_new_korea = chunk[0]['kymd'] + chunk[0]['khms']
                
                # 주의: 경계선 데이터는 시간이 같을 수 있음 (>= 가 아니라 > 로 비교해야 함)
                # 만약 새 데이터가 더 미래라면(=API가 첫 페이지를 다시 줌), 루프 종료
                if first_new_korea > last_saved_korea:
                    self.logger.warning(f"⚠️ [Pagination] 중복/미래 데이터 감지 ({symbol}) -> 수집 종료")
                    break
            # -----------------------------------------------------------
             
            all_data.extend(chunk)
            
            # 목표 개수 충족 시 조기 종료
            if len(all_data) >= limit:
                break
            
            # 데이터가 120개 미만이면 더 이상 과거 데이터가 없는 것
            if len(chunk) < 120:
                break
                
            # -----------------------------------------------------------
            # ✅ [핵심 수정] 다음 조회를 위한 KEYB는 '현지 시간'을 써야 함
            # -----------------------------------------------------------
            last_item = chunk[-1]
            if 'xymd' in last_item and 'xhms' in last_item:
                # 현지 일자 + 현지 시간 (이게 정답)
                next_key = last_item['xymd'] + last_item['xhms']
            else:
                # 비상시 한국 시간 (데이터 없을 경우 대비)
                next_key = last_item['kymd'] + last_item['khms']
            
            time.sleep(0.55) # [수정] 초당 2건 제한 준수 (API 부하 방지)
            
        # 데이터프레임 변환
        if not all_data:
            return pd.DataFrame()

        df = pd.DataFrame(all_data)
        
        # 컬럼명 통일
        df = df.rename(columns={
            'xymd': 'date', 'xhms': 'time',   # [FIX] KST(kymd/khms) → 현지 ET(xymd/xhms)
            'open': 'open', 'high': 'high', 'low': 'low', 
            'last': 'close', 'vols': 'volume', 'evol': 'volume'
        })
        
        # 숫자 형변환
        for col in ['open', 'high', 'low', 'close', 'volume']:
            if col in df.columns:
                df[col] = df[col].apply(self._safe_float)
        
        # 정렬: [과거 -> 최신] 순서로 변경
        df = df.iloc[::-1].reset_index(drop=True)
        
        # 요청한 limit만큼 자르기 (최신순 유지)
        if len(df) > limit:
            df = df.iloc[-limit:].reset_index(drop=True)
            
        return df

    # =================================================================
    # 🔫 [주문 관련] 매수/매도 실행 (수정됨)
    # =================================================================

    def buy_limit(self, symbol, price, qty, exchange="NASD"):
        """지정가 매수"""
        # "00"은 지정가(Limit) 코드입니다.
        return self.place_order_final(self._get_order_exch(exchange), symbol, "BUY", qty, price, ord_dvsn="00")

    def buy_market(self, symbol, current_price, qty, exchange="NASD"):
        """
        [신규] 시장가 매수 (사실상 시장가)
        - 급등주 00초 진입 시 주문 거부를 막기 위해 '현재가 + 2%' 지정가로 주문합니다.
        - 이는 가장 확실하게 즉시 체결시키는 방법입니다.
        """
        # 현재가보다 2% 비싸게 주문 -> 매도 호가 전량을 긁으며 즉시 체결됨
        agressive_price = current_price * 1.02 
        return self.place_order_final(self._get_order_exch(exchange), symbol, "BUY", qty, agressive_price, ord_dvsn="00")
        

    def _log_apbk0066_diagnostic(self, symbol, side, qty, final_price, ord_dvsn, try_exch, tr_id, body, data, t_req_start_kst, t_req_end_kst, req_duration_ms):
        """
        [APBK0066 정밀 진단 로그]
        해외주식 매수 주문 거절(거래정지종목) 시 원인 분석을 위한 최소 진단 정보 수집
        - API 키, 시크릿, 계좌번호 등 비밀값 철저 마스킹
        - 추가 API 호출 없이 기존 메모리 캐시 및 응답 정보만 활용
        """
        masked_body = dict(body)
        if "CANO" in masked_body and masked_body["CANO"]:
            masked_body["CANO"] = f"****{str(masked_body['CANO'])[-4:]}"
        if "ACNT_PRDT_CD" in masked_body and masked_body["ACNT_PRDT_CD"]:
            masked_body["ACNT_PRDT_CD"] = "**"

        spread_info = self.last_spread_cache.get(symbol)
        if spread_info:
            spread_desc = (
                f"기록시각(KST)={spread_info.get('timestamp_kst')}, "
                f"거래소={spread_info.get('exchange')}, "
                f"매도1호가=${spread_info.get('ask')} (잔량:{spread_info.get('ask_vol')}), "
                f"매수1호가=${spread_info.get('bid')} (잔량:{spread_info.get('bid_vol')})"
            )
        else:
            spread_desc = "주문 전 호가 캐시 데이터 없음 (get_market_spread 미호출 또는 수신 실패)"

        rt_cd = data.get('rt_cd', '')
        msg_cd = data.get('msg_cd', '')
        msg1 = data.get('msg1', '')

        diag_lines = [
            f"🚨 [APBK0066 거래정지 거절 진단]",
            f"  1. 주문 기본정보: 시각(KST)={t_req_end_kst} | 종목={symbol} | 거래소={try_exch} | 방향={side} | 구분={ord_dvsn} | 수량={qty}주 | 가격=${final_price}",
            f"  2. 전송 파라미터(마스킹): TR={tr_id} | Body={masked_body}",
            f"  3. KIS 응답 코드/메시지: rt_cd={rt_cd} | msg_cd={msg_cd} | msg1={msg1} | 원응답={data}",
            f"  4. 요청 소요시간: 시작={t_req_start_kst} | 종료={t_req_end_kst} | 소요={req_duration_ms}ms",
            f"  5. 주문 전 호가 스냅샷: {spread_desc}",
            f"  6. 거래정지 조회 API 현황: 프로젝트 내 CTPF1702R 거래정지 상세 조회 기능 미구현 (API 호출량 제한 준수로 추가 조회 미실시)",
            f"  7. 주문번호 및 미체결 상태: ODNO=None (원장 미등록) | 미체결/체결 확인=미실시 (주문 거부로 원장에 미접수됨)",
            f"  8. 진단 데이터 제한 및 미확인 사유: 증권사 응답 메시지만으로는 LULD 서킷브레이커, ECN 정지, 장외 일시중지, 브로커 내부 규제 여부 판별 불가 (KIS 응답 사유 상세 필드 부재)"
        ]
        self.logger.warning("\n".join(diag_lines))

    @log_api_call("주문 전송")
    def place_order_final(self, exchange, symbol, side, qty, price, ord_dvsn="00"):
        """
        [수정] ord_dvsn 파라미터 추가 (기본값 "00": 지정가)
        """
        # =========================================================================
        # 🚨 [CRITICAL FAIL-SAFE] 페이퍼 모드 시 브로커 실주문 API 직접 호출 전면 차단
        # =========================================================================
        if getattr(Config, 'IS_PAPER_TRADING', False):
            self.logger.critical("🚨 [FATAL ERROR] Real trading is strictly disabled! (IS_PAPER_TRADING=True) Attempted to call actual broker order API.")
            raise AssertionError("🚨 [FATAL ERROR] Real trading is strictly disabled! Attempted to call actual broker order API (place_order_final).")

        path = "/uapi/overseas-stock/v1/trading/order"
        is_buy = (side == "BUY")
        tr_id = "TTTT1002U" if is_buy else "TTTT1006U"

        # 가격 포맷팅
        try:
            f_price = float(price)
            # 0원이면 시장가(혹은 가격무관)로 간주
            final_price = f"{f_price:.4f}" if f_price < 1.0 else f"{f_price:.2f}"
            if f_price == 0: final_price = "0"
        except:
            final_price = "0"

        all_exchs = ["NASD", "AMEX", "AMS", "NYSE"]
        primary_exch = exchange if exchange in all_exchs else self._get_order_exch(exchange)
        exchange_candidates = [primary_exch] + [e for e in all_exchs if e != primary_exch]
        
        last_error_msg = ""

        for try_exch in exchange_candidates:
            self._update_headers(tr_id)
            body = {
                "CANO": Config.CANO, 
                "ACNT_PRDT_CD": Config.ACNT_PRDT_CD,
                "OVRS_EXCG_CD": try_exch, 
                "PDNO": symbol, 
                "ORD_QTY": str(int(qty)),  
                "OVRS_ORD_UNPR": final_price, 
                "ORD_SVR_DVSN_CD": "0", 
                "ORD_DVSN": ord_dvsn 
            }
            
            # 최초 1회 + 재시도 최대 2회 = 총 최대 3회 시도
            max_attempts = 3
            attempt = 0
            
            while attempt < max_attempts:
                attempt += 1
                masked_body = dict(body)
                if "CANO" in masked_body and masked_body["CANO"]:
                    masked_body["CANO"] = f"****{str(masked_body['CANO'])[-4:]}"
                if "ACNT_PRDT_CD" in masked_body and masked_body["ACNT_PRDT_CD"]:
                    masked_body["ACNT_PRDT_CD"] = "**"
                self.logger.info(
                    f"📤 [KIS 주문 요청 전송] TR={tr_id} | 거래소={try_exch} | 종목={symbol} | "
                    f"구분={side} | 수량={qty}주 | 가격=${final_price} | dvsn={ord_dvsn} | Body={masked_body}"
                )
                
                try:
                    t_req_start = time.time()
                    t_req_start_kst = datetime.datetime.now(pytz.timezone("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    res = requests.post(f"{self.base_url}{path}", headers=self.headers, json=body, timeout=10)
                    t_req_end = time.time()
                    t_req_end_kst = datetime.datetime.now(pytz.timezone("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    req_duration_ms = round((t_req_end - t_req_start) * 1000, 2)
                    data = res.json()
                    
                    if data.get('rt_cd') == '0':
                        output_data = data.get('output', {}) if isinstance(data.get('output'), dict) else {}
                        odno = output_data.get('ODNO')
                        if odno:
                            self.last_order_exchange = try_exch
                            self.last_error_msg = ""
                            self.logger.info(f"✅ [KIS 주문 성공] ({try_exch}) [{side}] {symbol} {qty}주 #{odno} | 원응답: {data}")
                            return odno
                        else:
                            self.logger.warning(f"⚠️ [KIS 주문 응답 비정상] ({try_exch}): rt_cd는 0이나 ODNO 누락 | 원응답: {data}")
                            last_error_msg = "주문 성공 응답이나 ODNO 누락"
                            return None
                    
                    msg = data.get('msg1', '')
                    code = data.get('msg_cd', '')
                    last_error_msg = f"{msg} ({code})"
                    
                    # 🚨 [안전 가드 1] EGW00201(초당 거래건수 초과): 동일 거래소에서만 점진적 재시도
                    if code == 'EGW00201':
                        if attempt < max_attempts:
                            wait_sec = 0.5 if attempt == 1 else 1.0
                            self.logger.warning(
                                f"⏳ [초당 거래건수 초과] ({try_exch}): {wait_sec}초 대기 후 동일 거래소 재시도 ({attempt}/{max_attempts-1})..."
                            )
                            time.sleep(wait_sec)
                            self._update_headers(tr_id)
                            continue
                        else:
                            self.logger.error(
                                f"❌ [초당 거래건수 초과 소진] ({try_exch}): 총 {max_attempts}회 시도 실패 -> 주문 중단 (타 거래소 전이 금지)"
                            )
                            self.last_error_msg = last_error_msg
                            return None
                    
                    # 🚨 [안전 가드 2] 종목 부재 에러(APBK0656, APBN0746)일 때만 거래소 후보 순회 허용
                    if code in ['APBK0656', 'APBN0746']:
                        self.logger.warning(
                            f"⚠️ [KIS 주문 거부 - 종목 부재] ({try_exch}): {msg} (Code: {code}) | 원응답: {data} -> 다음 거래소 후보 시도"
                        )
                        break
                    
                    # 🚨 [안전 가드 3] 그 외 비즈니스 거부(예수금 부족, 호가 이탈 등): 타 거래소 시도 무의미 -> 즉시 종료
                    if code == 'APBK0066':
                        self._log_apbk0066_diagnostic(
                            symbol=symbol, side=side, qty=qty, final_price=final_price,
                            ord_dvsn=ord_dvsn, try_exch=try_exch, tr_id=tr_id, body=body,
                            data=data, t_req_start_kst=t_req_start_kst, t_req_end_kst=t_req_end_kst,
                            req_duration_ms=req_duration_ms
                        )
                    self.logger.warning(
                        f"⚠️ [KIS 주문 거부] ({try_exch}): {msg} (Code: {code}) | 원응답: {data} -> 즉시 종료"
                    )
                    self.last_error_msg = last_error_msg
                    return None
                    
                except requests.exceptions.Timeout as te:
                    self.logger.error(
                        f"🚨 [KIS 주문 타임아웃] ({try_exch}): 증권사 응답 지연으로 접수 여부 불확실. 중복 주문 방지를 위해 즉시 전송 중단. HTS/원장 상태 확인 필요: {te}"
                    )
                    self.last_error_msg = f"주문 타임아웃 (접수 여부 불확실, HTS/원장 확인 필요): {te}"
                    return None
                    
                except requests.exceptions.ConnectionError as ce:
                    self.logger.error(
                        f"🚨 [KIS 주문 연결 실패] ({try_exch}): 네트워크 연결 에러. 중복 주문 방지를 위해 타 거래소 전이 중단. HTS/원장 상태 확인 필요: {ce}"
                    )
                    self.last_error_msg = f"주문 연결 실패 (접수 여부 불확실): {ce}"
                    return None
                    
                except Exception as e:
                    self.logger.error(
                        f"🚨 [KIS 주문 통신 예외] ({try_exch}): {e}. 중복 주문 방지를 위해 타 거래소 전이 중단. HTS/원장 상태 확인 필요."
                    )
                    self.last_error_msg = f"주문 통신 에러: {e}"
                    return None
            
            time.sleep(0.2)

        self.last_error_msg = last_error_msg
        self.logger.error(f"❌ [KIS 최종 주문 실패] ({symbol}): {last_error_msg}")
        return None

    def sell_market(self, symbol, qty, price_hint=None, exchange="NAS"):
        """시장가(현재가 -3% 지정가) 매도
        - exchange: "NAS"(기본값), "AMS"(AMEX), "NYS"(NYSE)
        """
        # [수정] exchange 파라미터를 받아 AMS/NYS 종목도 현재가 조회 가능하게 수정
        current_price = self.get_current_price(symbol, exchange=exchange)
        
        final_price = 0.0
        if current_price and current_price > 0:
            final_price = round_price(current_price * 0.97)
        elif price_hint and price_hint > 0:
            self.logger.warning(f"⚠️ 시세 조회 실패 -> 장부가(${price_hint}) 기준 -3% 주문")
            final_price = round_price(price_hint * 0.97)
        else:
            self.logger.error(f"🚨 [매도 불가] 가격 정보 없음")
            self.last_sell_market_price = 0.0
            return None

        self.last_sell_market_price = final_price
        # [수정] exchange에 맞는 거래소 코드로 주문 전송
        return self.place_order_final(self._get_order_exch(exchange), symbol, "SELL", qty, final_price)

    def send_order(self, ticker, side, qty, price=None, order_type="MARKET", exchange="NAS"):
        """[호환성 래퍼] RealOrderManager용
        - exchange: "NAS"(기본값), "AMS"(AMEX), "NYS"(NYSE)
        """
        self.logger.info(
            f"🚀 [send_order 호출] 종목={ticker}, side={side}, 수량={qty}, 가격={price}, "
            f"order_type={order_type}, 전달된 거래소={exchange}"
        )
        odno = None
        sent_price = float(price) if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0 else 0.0
        if side == "SELL":
            if order_type == "MARKET" or not price or price <= 0:
                self.last_sell_market_price = 0.0
                odno = self.sell_market(ticker, qty, exchange=exchange)
                if getattr(self, 'last_sell_market_price', 0.0) > 0:
                    sent_price = float(self.last_sell_market_price)
            else:
                odno = self.place_order_final(self._get_order_exch(exchange), ticker, "SELL", qty, price, ord_dvsn="00")
        
        elif side == "BUY":
            # [수정] 매수 시 MARKET 옵션 처리 추가
            if order_type == "MARKET" and price:
                 odno = self.buy_market(ticker, price, qty, exchange=exchange)
            else:
                 odno = self.buy_limit(ticker, price, qty, exchange=exchange)

        success_exch = getattr(self, 'last_order_exchange', self._get_order_exch(exchange))
        if odno:
            output_payload = {'ODNO': odno, 'exchange': success_exch}
            if sent_price > 0:
                output_payload['order_price'] = sent_price
            return {'rt_cd': '0', 'msg1': '주문 전송 성공', 'output': output_payload}
        else:
            err_detail = getattr(self, 'last_error_msg', '거부됨')
            return {'rt_cd': '1', 'msg1': f'주문 전송 실패 ({err_detail})'}

    def get_order_execution(self, symbol, odno=None, side=None, trade_date_et=None):
        """
        [공식 규격서: TTTS3035R 해외주식 주문체결내역]
        특정 종목/주문번호의 실제 체결 단가(ft_ccld_unpr3) 및 체결 수량 조회.
        - 체결 내역이 아직 없거나 조회 실패 시 None 반환
        """
        path = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
        if not trade_date_et:
            trade_date_et = datetime.datetime.now(pytz.timezone('America/New_York')).strftime("%Y%m%d")

        is_vts = "vts" in str(getattr(self, 'base_url', '')).lower()
        side_code = "01" if side == "SELL" else ("02" if side == "BUY" else "00")

        params = {
            "CANO": Config.CANO,
            "ACNT_PRDT_CD": Config.ACNT_PRDT_CD,
            "PDNO": "" if is_vts else symbol,
            "ORD_STRT_DT": trade_date_et,
            "ORD_END_DT": trade_date_et,
            "SLL_BUY_DVSN": "00" if is_vts else side_code,
            "CCLD_NCCS_DVSN": "00" if is_vts else "01",
            "OVRS_EXCG_CD": "" if is_vts else "%",
            "SORT_SQN": "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": ""
        }

        data = self._fetch_with_retry(path, params, "TTTS3035R", timeout=5)
        if not data:
            return None

        rows = data.get('output')
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list) or not rows:
            return None

        target_odno = str(odno).strip().lstrip('0') if odno else None
        matched_rows = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            item_sym = str(item.get('pdno', '')).strip()
            if symbol and item_sym and item_sym != symbol:
                continue
            if side_code != "00":
                item_side = str(item.get('sll_buy_dvsn_cd', '')).strip()
                if item_side and item_side != side_code:
                    continue
            ccld_qty = self._safe_float(item.get('ft_ccld_qty'))
            ccld_price = self._safe_float(item.get('ft_ccld_unpr3'))
            if ccld_qty <= 0 or ccld_price <= 0:
                continue
            item_odno = str(item.get('odno', '')).strip()
            if target_odno and item_odno.lstrip('0') != target_odno:
                continue
            matched_rows.append(item)

        if not matched_rows:
            return None

        if target_odno:
            total_qty = sum(self._safe_float(r.get('ft_ccld_qty')) for r in matched_rows)
            total_amt = sum(self._safe_float(r.get('ft_ccld_qty')) * self._safe_float(r.get('ft_ccld_unpr3')) for r in matched_rows)
            avg_price = (total_amt / total_qty) if total_qty > 0 else self._safe_float(matched_rows[0].get('ft_ccld_unpr3'))
            return {
                'odno': str(matched_rows[0].get('odno', '')),
                'fill_price': float(avg_price),
                'fill_qty': int(total_qty),
                'fill_amt': float(total_amt),
                'order_time': str(matched_rows[0].get('ord_tmd', ''))
            }

        matched_rows.sort(
            key=lambda r: (str(r.get('ord_dt', '')), str(r.get('ord_tmd', '')), str(r.get('odno', ''))),
            reverse=True
        )
        latest = matched_rows[0]
        qty_val = self._safe_float(latest.get('ft_ccld_qty'))
        price_val = self._safe_float(latest.get('ft_ccld_unpr3'))
        amt_val = self._safe_float(latest.get('ft_ccld_amt3')) or (qty_val * price_val)
        return {
            'odno': str(latest.get('odno', '')),
            'fill_price': float(price_val),
            'fill_qty': int(qty_val),
            'fill_amt': float(amt_val),
            'order_time': str(latest.get('ord_tmd', ''))
        }
        
        # -------------------------------------------------------------
    # [신규 추가] 데이터 정합성 및 유동성 검증 (공식 문서 기반)
    # -------------------------------------------------------------

    def get_daily_liquidity_status(self, symbol, exchange="NAS"):
        """
        [Ghost Stock Check]
        문서: [해외주식] 기본시세.xlsx - 해외주식 기간별시세
        TR_ID: HHDFS76240000
        - exchange: "NAS"(기본값), "AMS"(AMEX), "NYS"(NYSE)
        """
        path = "/uapi/overseas-price/v1/quotations/dailyprice"
        lookup_excd = self._get_lookup_excd(exchange)  # [수정] 동적 처리
        params = {
            "AUTH": "", 
            "EXCD": lookup_excd,  # [수정] 하드코딩 "NAS" → 동적 처리
            "SYMB": symbol,
            "GUBN": "0",  # 0: 일봉
            "BYMD": "",   # 공백 시 최근일 기준
            "MODP": "0"   # 0: 수정주가 미적용
        }
        
        # 일봉 데이터 조회
        data = self._fetch_with_retry(path, params, "HHDFS76240000", timeout=3)
        
        if data and data.get('output2'):
            # output2 리스트: [0]=오늘(장중), [1]=어제, [2]=그제 ...
            daily_data = data['output2']
            
            # 최소한 데이터가 2일치 이상은 있어야 '어제' 데이터를 확인 가능
            if len(daily_data) < 2:
                return None 
            
            # 어제 데이터 추출
            yesterday = daily_data[1]
            return {
                'date': yesterday['xymd'], # 문서상 날짜 필드명: xymd
                'close': self._safe_float(yesterday['clos']),
                'volume': self._safe_float(yesterday['tvol'])
            }
        return None

    def get_market_spread(self, symbol, exchange="NAS"):
        """
        [Spread Check] 현재 매수/매도 호가 및 '잔량' 조회 (공식 문서 규격: HHDFS76200100 해외주식 현재가 호가)
        - output2: 1~10호가 데이터 (pbid1, pask1, vbid1, vask1 등)
        - exchange: "NAS"(기본값), "AMS"(AMEX), "NYS"(NYSE)
        """
        path = "/uapi/overseas-price/v1/quotations/inquire-asking-price"
        lookup_excd = self._get_lookup_excd(exchange)
        params = {
            "AUTH": "", 
            "EXCD": lookup_excd,
            "SYMB": symbol
        }
        
        data = self._fetch_with_retry(path, params, "HHDFS76200100", timeout=3)
        
        if data:
            # 규격서상 1~10호가 데이터는 output2에 위치함
            output2 = data.get('output2')
            hoga_data = {}
            if isinstance(output2, dict):
                hoga_data = output2
            elif isinstance(output2, list) and len(output2) > 0:
                hoga_data = output2[0] if isinstance(output2[0], dict) else {}
            elif isinstance(data.get('output1'), dict):
                hoga_data = data.get('output1')

            # pask1: 매도1호가, pbid1: 매수1호가, vask1: 매도1잔량, vbid1: 매수1잔량
            ask = self._safe_float(hoga_data.get('pask1')) 
            bid = self._safe_float(hoga_data.get('pbid1')) 
            ask_vol = self._safe_float(hoga_data.get('vask1'))
            bid_vol = self._safe_float(hoga_data.get('vbid1'))
            
            now_kst = datetime.datetime.now(pytz.timezone("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            self.last_spread_cache[symbol] = {
                "timestamp_kst": now_kst,
                "exchange": exchange,
                "ask": ask,
                "bid": bid,
                "ask_vol": ask_vol,
                "bid_vol": bid_vol
            }

            if ask <= 0 and bid <= 0:
                self.logger.debug(f"⚠️ [{symbol}] 호가 데이터 0 수신 (정규장 외 시간 또는 유동성 부재)")

            return ask, bid, ask_vol, bid_vol
            
        return 0.0, 0.0, 0.0, 0.0

    def get_pending_orders(self, symbol=None, side="SELL"):
        """
        [공식 규격서: TTTS3018R 해외주식 미체결내역]
        - sll_buy_dvsn_cd: "01" (매도), "02" (매수)
        - sll_buy_dvsn_cd_name: "매도", "매수"
        - side: "SELL"(기본값), "BUY", None(전체)
        """
        path = "/uapi/overseas-stock/v1/trading/inquire-nccs"
        pending_map = {}

        for exchange in ["NASD", "NYSE", "AMS"]:
            params = {
                "CANO": Config.CANO,
                "ACNT_PRDT_CD": Config.ACNT_PRDT_CD,
                "OVRS_EXCG_CD": exchange,
                "SORT_SQN": "DS", # 내림차순(DS)
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": ""
            }

            # 미체결 내역 조회
            data = self._fetch_with_retry(path, params, "TTTS3018R", timeout=3)
            if not data or not data.get('output'):
                continue

            for item in data['output']:
                item_sym = item.get('pdno')

                try:
                    pending_qty = int(item.get('nccs_qty', 0))
                except (TypeError, ValueError):
                    pending_qty = 0

                if pending_qty <= 0:
                    continue

                # 매도/매수 구분 필터링 (코드 '01'/'02' 및 한글명 병행 검증)
                is_sell = (item.get('sll_buy_dvsn_cd') == '01' or item.get('sll_buy_dvsn_cd_name') == '매도')
                is_buy = (item.get('sll_buy_dvsn_cd') == '02' or item.get('sll_buy_dvsn_cd_name') == '매수')

                if side == "SELL" and not is_sell:
                    continue
                elif side == "BUY" and not is_buy:
                    continue

                if symbol and symbol != item_sym:
                    continue

                odno = item.get('odno')
                if not odno:
                    continue

                order_price = self._safe_float(item.get('ft_ord_unpr3'))

                pending_map[odno] = {
                    "odno": odno,
                    "symbol": item_sym,
                    "qty": pending_qty,
                    "price": order_price,
                    "ovrs_excg_cd": item.get('ovrs_excg_cd') or exchange
                }

        return list(pending_map.values())
    
    def get_recent_candles(self, ticker, limit=800, exchange="NAS"):
        """
        [해외주식 분봉 조회] - 공식 문서 기반 수정 (TR_ID: HHDFS76950200)
        문서 출처: [해외주식] 기본시세.xlsx - 해외주식분봉조회.csv
        - exchange: "NAS"(나스닥, 기본값), "AMS"(AMEX), "NYS"(NYSE)
        - AMS 종목(BATL 등) 조회 시 exchange="AMS" 로 호출할 것
        """
        # URL 및 TR_ID 설정 (실전 투자 기준)
        path = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
        tr_id = "HHDFS76950200" 

        # [요청 헤더 준비]
        headers = self._get_header(tr_id)

        # [요청 파라미터 준비]
        lookup_excd = self._get_lookup_excd(exchange)
        params = {
            "AUTH": "",
            "EXCD": lookup_excd,   # [수정] 하드코딩 "NAS" → 동적 처리
            "SYMB": ticker,
            "NMIN": "1",        # 1분봉
            "PINC": "1",        # 전일 포함 ("1" 필수)
            "NEXT": "",         # 처음 조회 시 공백
            "NREC": str(limit), # 최대 120
            "FILL": "",
            "KEYB": ""
        }

        # API 호출
        try:
            res = requests.get(
                url=f"{self.base_url}{path}",
                headers=headers,
                params=params,
                timeout=10
            )
            
            if res.status_code != 200:
                self.logger.error(f"분봉 조회 실패({ticker}): {res.text}")
                return pd.DataFrame()

            data = res.json()
            
            # 응답 코드가 성공이 아니면 빈 DF 반환
            if data['rt_cd'] != '0': 
                return pd.DataFrame()

            if 'output2' in data:
                # [공식 문서 필드명 매핑]
                # tymd: 현지영업일자, xhms: 현지기준시간
                # open: 시가, high: 고가, low: 저가, last: 종가, evol: 체결량
                df = pd.DataFrame(data['output2'])
                
                # 필요한 컬럼만 추출 및 이름 변경
                # API 필드명 -> 내부 사용 변수명
                df = df[['tymd', 'xhms', 'open', 'high', 'low', 'last', 'evol']]
                df.columns = ['date', 'time', 'open', 'high', 'low', 'close', 'volume']
                
                # 데이터 타입 변환 (문자열 -> 숫자)
                cols = ['open', 'high', 'low', 'close', 'volume']
                df[cols] = df[cols].apply(pd.to_numeric)
                
                # 날짜와 시간을 합쳐서 datetime 객체 생성 (정렬을 위해)
                # 예: date='20240222', time='160000' -> '2024-02-22 16:00:00'
                df['datetime'] = pd.to_datetime(df['date'] + df['time'], format='%Y%m%d%H%M%S')
                
                # 시간 역순(최신이 0번)으로 들어오므로, 과거->현재 순으로 정렬
                df = df.sort_values('datetime').reset_index(drop=True)
                
                return df
                
            return pd.DataFrame()
            
        except Exception as e:
            self.logger.error(f"get_recent_candles 예외 발생: {e}")
            return pd.DataFrame()
        
    def _get_header(self, tr_id=None):
        """API 요청용 헤더 생성 헬퍼 (수정 완료)"""
        if tr_id is None:
            raise ValueError("API 요청 시 tr_id는 필수입니다.")
            
        # [수정 포인트]
        # 1. self.token_manager -> self.tm (변수명 일치)
        # 2. get_access_token() -> get_token() (메서드명 일치)
        # 3. self.tm.APP_KEY -> Config.APP_KEY (Config 객체 직접 참조로 안전성 확보)
        
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self.tm.get_token()}",
            "appkey": Config.APP_KEY,
            "appsecret": Config.APP_SECRET,
            "tr_id": tr_id
        }
    
    def cancel_order(self, ticker, order_id, qty=0, exchange="NASD"):
        """
        [공식 규격서: TTTT1004U 해외주식 정정취소주문]
        - 취소 주문: RVSE_CNCL_DVSN_CD="02", OVRS_ORD_UNPR="0"
        - ORD_QTY: "0" 또는 취소 수량
        """
        # =========================================================================
        # 🚨 [CRITICAL FAIL-SAFE] 페이퍼 모드 시 브로커 실주문 취소 API 직접 호출 차단
        # =========================================================================
        if getattr(Config, 'IS_PAPER_TRADING', False):
            self.logger.critical("🚨 [FATAL ERROR] Real trading is strictly disabled! (IS_PAPER_TRADING=True) Attempted to call actual broker order API.")
            raise AssertionError("🚨 [FATAL ERROR] Real trading is strictly disabled! (IS_PAPER_TRADING=True) Attempted to call actual broker order API (cancel_order).")

        path = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
        tr_id = "TTTT1004U" 

        primary_exch = self._get_order_exch(exchange)
        candidate_exchs = [primary_exch] + [e for e in ["NASD", "AMEX", "NYSE"] if e != primary_exch]

        last_res = None
        for try_exch in candidate_exchs:
            self._update_headers(tr_id)
            params = {
                "CANO": Config.CANO,
                "ACNT_PRDT_CD": Config.ACNT_PRDT_CD,
                "OVRS_EXCG_CD": try_exch,
                "PDNO": ticker,
                "ORGN_ODNO": order_id, 
                "RVSE_CNCL_DVSN_CD": "02", 
                "ORD_QTY": str(qty) if qty > 0 else "0", 
                "OVRS_ORD_UNPR": "0",
                "ORD_SVR_DVSN_CD": "0"
            }

            try:
                res = requests.post(
                    url=f"{self.base_url}{path}",
                    headers=self.headers,
                    data=json.dumps(params),
                    timeout=5
                )
                data = res.json()
                last_res = data
                if data.get('rt_cd') == '0':
                    self.logger.info(f"✅ 주문 취소 성공 ({try_exch}) [{ticker}] 원주문#{order_id}")
                    return data
                
                msg = data.get('msg1')
                code = data.get('msg_cd')
                self.logger.warning(f"⚠️ 주문 취소 실패 ({try_exch}) [{ticker}] 원주문#{order_id}: {msg} ({code})")
                if code != 'APBK0656':
                    # 종목코드 불일치 외의 에러는 다른 거래소 시도 없이 종료
                    return data
                self.logger.info(f"🔄 [{ticker}] APBK0656 감지 -> 다음 거래소 코드로 취소 재시도")
            except Exception as e:
                self.logger.error(f"❌ 주문 취소 통신 실패 ({try_exch}) [{ticker}] 원주문#{order_id}: {e}")
                return None

        return last_res
