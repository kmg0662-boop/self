"""한국투자증권 Open API REST 클라이언트 (토큰, 일봉, 현재가, 잔고, 주문).

TR ID와 파라미터는 한국투자증권 공식 샘플(github.com/koreainvestment/open-trading-api) 기준이다.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pandas as pd
import requests

from .config import Settings
from .rate_limiter import RateLimiter

log = logging.getLogger("kisbot.kis")

RATE_LIMIT_CODE = "EGW00201"                 # 초당 거래건수 초과
TOKEN_ERROR_CODES = {"EGW00121", "EGW00123"}  # 유효하지 않은 / 만료된 토큰


class KisError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


@dataclass
class Holding:
    ticker: str
    name: str
    qty: int
    sellable: int
    avg_price: float
    price: float


@dataclass
class Balance:
    equity: float          # 총평가금액 (주식 평가 + 예수금)
    cash: float            # D+2 예수금 (매도 대금 반영)
    holdings: dict[str, Holding] = field(default_factory=dict)


class KisClient:
    def __init__(self, settings: Settings, limiter: RateLimiter | None = None, session=None, max_retries: int = 4):
        self.s = settings
        self.limiter = limiter or RateLimiter(settings.min_call_interval)
        self.session = session or requests.Session()
        self.max_retries = max_retries
        self._token: str | None = None
        self._token_expires = datetime.min
        self._token_lock = threading.Lock()
        self._token_path = settings.state_dir / f"token_{settings.env}.json"

    # ------------------------------------------------------------------ 인증
    def _get_token(self) -> str:
        """접근 토큰. 발급은 분당 1회로 제한되므로 파일에 저장해 재사용한다."""
        with self._token_lock:   # 여러 스레드가 동시에 발급을 시도하지 않게 한다
            return self._load_or_issue_token()

    def _load_or_issue_token(self) -> str:
        now = datetime.now()
        if self._token and now < self._token_expires:
            return self._token
        if self._token_path.exists():
            try:
                saved = json.loads(self._token_path.read_text())
                expires = datetime.fromisoformat(saved["expires"])
                if saved.get("app_key_tail") == self.s.app_key[-6:] and now < expires:
                    self._token, self._token_expires = saved["token"], expires
                    return self._token
            except (ValueError, KeyError):
                pass
        self.limiter.wait()
        resp = self.session.post(
            f"{self.s.rest_url}/oauth2/tokenP",
            headers={"content-type": "application/json; charset=utf-8"},
            data=json.dumps({"grant_type": "client_credentials", "appkey": self.s.app_key, "appsecret": self.s.app_secret}),
            timeout=10,
        )
        data = _json(resp)
        if resp.status_code != 200 or "access_token" not in data:
            raise KisError(data.get("error_code", f"HTTP{resp.status_code}"), data.get("error_description", "토큰 발급 실패"))
        self._token = data["access_token"]
        # 만료 10분 전에 미리 갱신한다
        self._token_expires = datetime.strptime(data["access_token_token_expired"], "%Y-%m-%d %H:%M:%S") - timedelta(minutes=10)
        self.s.state_dir.mkdir(parents=True, exist_ok=True)
        self._token_path.write_text(json.dumps(
            {"token": self._token, "expires": self._token_expires.isoformat(), "app_key_tail": self.s.app_key[-6:]}))
        os.chmod(self._token_path, 0o600)
        return self._token

    def _drop_token(self) -> None:
        self._token = None
        self._token_path.unlink(missing_ok=True)

    def approval_key(self) -> str:
        """웹소켓 접속키."""
        self.limiter.wait()
        resp = self.session.post(
            f"{self.s.rest_url}/oauth2/Approval",
            headers={"content-type": "application/json; charset=utf-8"},
            data=json.dumps({"grant_type": "client_credentials", "appkey": self.s.app_key, "secretkey": self.s.app_secret}),
            timeout=10,
        )
        data = _json(resp)
        if resp.status_code != 200 or "approval_key" not in data:
            raise KisError(f"HTTP{resp.status_code}", "웹소켓 접속키 발급 실패")
        return data["approval_key"]

    # ------------------------------------------------------------- 공통 호출
    def _call(self, method: str, path: str, tr_id: str, *, params=None, body=None, tr_cont: str = "",
              retry_network: bool = True):
        """(응답 본문 dict, 응답 헤더)를 돌려준다.

        retry_network=False (주문): 타임아웃이면 주문이 들어갔는지 알 수 없으므로 재시도하지 않는다.
        호출 한도 초과(EGW00201)는 서버가 처리 전에 거절한 것이라 주문이어도 재시도해도 안전하다.
        """
        if not self.s.is_paper and tr_id[0] == "V" or self.s.is_paper and tr_id[0] == "T":
            raise KisError("TR_ENV", f"TR ID {tr_id} 가 현재 환경({self.s.env})과 맞지 않습니다.")
        last_error: KisError | None = None
        for attempt in range(self.max_retries):
            headers = {
                "content-type": "application/json; charset=utf-8",
                "authorization": f"Bearer {self._get_token()}",
                "appkey": self.s.app_key,
                "appsecret": self.s.app_secret,
                "tr_id": tr_id,
                "custtype": "P",
                "tr_cont": tr_cont,
            }
            self.limiter.wait()
            try:
                resp = self.session.request(
                    method, self.s.rest_url + path, headers=headers, params=params,
                    data=json.dumps(body) if body is not None else None, timeout=10,
                )
            except requests.RequestException as exc:
                last_error = KisError("NETWORK", type(exc).__name__)
                if not retry_network:
                    raise last_error from exc
                time.sleep(0.5 * (attempt + 1))
                continue
            data = _json(resp)
            code = data.get("msg_cd", "")
            if code == RATE_LIMIT_CODE:
                last_error = KisError(code, "초당 호출 한도 초과")
                log.warning("호출 한도 초과 응답 -> %.1f초 대기 후 재시도", 0.5 * (attempt + 1))
                time.sleep(0.5 * (attempt + 1))
                continue
            if code in TOKEN_ERROR_CODES:
                last_error = KisError(code, "토큰 만료")
                self._drop_token()
                continue
            if resp.status_code != 200 or data.get("rt_cd") != "0":
                raise KisError(code or f"HTTP{resp.status_code}", data.get("msg1", "").strip() or "요청 실패")
            return data, resp.headers
        raise last_error or KisError("RETRY", "재시도 횟수 초과")

    # ----------------------------------------------------------------- 시세
    def daily_bars(self, ticker: str, lookback_days: int = 150) -> pd.DataFrame:
        """수정주가 일봉(최근 최대 100개), 날짜 오름차순. 장중에는 오늘 봉도 포함된다."""
        today = datetime.now()
        data, _ = self._call("GET", "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100", params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_DATE_1": (today - timedelta(days=lookback_days)).strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": today.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "0",
        })
        rows = [r for r in data.get("output2", []) if r.get("stck_bsop_date")]
        df = pd.DataFrame({
            "Open": [float(r["stck_oprc"]) for r in rows],
            "High": [float(r["stck_hgpr"]) for r in rows],
            "Low": [float(r["stck_lwpr"]) for r in rows],
            "Close": [float(r["stck_clpr"]) for r in rows],
        }, index=pd.to_datetime([r["stck_bsop_date"] for r in rows]))
        return df.sort_index()

    def price(self, ticker: str) -> dict:
        data, _ = self._call("GET", "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                             params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker})
        out = data["output"]
        return {"price": float(out["stck_prpr"]), "open": float(out["stck_oprc"])}

    # ----------------------------------------------------------------- 계좌
    def balance(self) -> Balance:
        tr_id = "VTTC8434R" if self.s.is_paper else "TTTC8434R"
        holdings: dict[str, Holding] = {}
        summary: dict = {}
        fk = nk = tr_cont = ""
        for _ in range(10):  # 보유 종목이 많으면 여러 페이지로 온다
            data, headers = self._call("GET", "/uapi/domestic-stock/v1/trading/inquire-balance", tr_id, tr_cont=tr_cont, params={
                "CANO": self.s.account_no, "ACNT_PRDT_CD": self.s.account_prod,
                "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02", "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
                "CTX_AREA_FK100": fk, "CTX_AREA_NK100": nk,
            })
            for r in data.get("output1", []):
                qty = int(float(r.get("hldg_qty") or 0))
                if qty > 0:
                    holdings[r["pdno"]] = Holding(
                        ticker=r["pdno"], name=r.get("prdt_name", ""), qty=qty,
                        sellable=int(float(r.get("ord_psbl_qty") or 0)),
                        avg_price=float(r.get("pchs_avg_pric") or 0), price=float(r.get("prpr") or 0),
                    )
            if data.get("output2"):
                summary = data["output2"][0]
            if headers.get("tr_cont") not in ("M", "F"):
                break
            fk, nk, tr_cont = data.get("ctx_area_fk100", ""), data.get("ctx_area_nk100", ""), "N"
        return Balance(
            equity=float(summary.get("tot_evlu_amt") or 0),
            cash=float(summary.get("prvs_rcdl_excc_amt") or summary.get("dnca_tot_amt") or 0),
            holdings=holdings,
        )

    def order_market(self, side: str, ticker: str, qty: int) -> str:
        """시장가 주문. 주문번호를 돌려준다. side: "buy" | "sell"."""
        if side not in ("buy", "sell") or qty <= 0:
            raise ValueError("side 는 buy/sell, qty 는 1 이상이어야 합니다.")
        tr_id = {"buy": "TTC0012U", "sell": "TTC0011U"}[side]
        tr_id = ("V" if self.s.is_paper else "T") + tr_id
        data, _ = self._call("POST", "/uapi/domestic-stock/v1/trading/order-cash", tr_id, retry_network=False, body={
            "CANO": self.s.account_no, "ACNT_PRDT_CD": self.s.account_prod,
            "PDNO": ticker, "ORD_DVSN": "01", "ORD_QTY": str(qty), "ORD_UNPR": "0",
            "EXCG_ID_DVSN_CD": "KRX", "SLL_TYPE": "01" if side == "sell" else "", "CNDT_PRIC": "",
        })
        return str(data.get("output", {}).get("ODNO", ""))


def _json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}
