# -*- coding: utf-8 -*-
import os, time, hmac, hashlib, logging, requests
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
from dotenv import load_dotenv

load_dotenv()

def _ms() -> int: return int(time.time()*1000)

class MexcClient:
    BASE = "https://api.mexc.com"
    V2   = "https://api.mexc.com"

    def __init__(self, logger: Optional[logging.Logger] = None):
        self.log = logger or logging.getLogger("mexc")
        self.session = requests.Session()
        self.api_key = os.getenv("MEXC_API_KEY", "") or os.getenv("MEXC_KEY", "")
        self.api_secret = os.getenv("MEXC_SECRET", "") or os.getenv("MEXC_API_SECRET", "")
        self.has_private = bool(self.api_key and self.api_secret)
        self._markets_loaded = False
        self._map: Dict[str, Dict[str, Any]] = {}

    # HTTP
    def _sign(self, p: Dict[str,Any]) -> str:
        return hmac.new(self.api_secret.encode(), urlencode(p, doseq=True).encode(), hashlib.sha256).hexdigest()

    def _req(self, method: str, path: str, params: Optional[Dict[str,Any]]=None, *, signed=False, v2=False):
        params = dict(params or {})
        base = self.V2 if v2 else self.BASE
        url = f"{base}{path}"
        headers: Dict[str,str] = {}
        if signed:
            if not self.has_private: raise RuntimeError("MEXC: API keys missing")
            params["timestamp"]=_ms(); params["recvWindow"]=15000; params["signature"]=self._sign(params)
            headers["X-MEXC-APIKEY"]=self.api_key
        r = self.session.get(url, params=params, headers=headers, timeout=12) if method=="GET" else \
            self.session.post(url, data=params, headers={**headers,"Content-Type":"application/x-www-form-urlencoded"}, timeout=12)
        if r.status_code>=400: raise requests.HTTPError(f"{r.status_code} {r.text}")
        data=r.json()
        if isinstance(data,dict) and "code" in data and str(data["code"]) not in ("0","200"): raise RuntimeError(str(data))
        return data

    def _get(self, *a, **k): return self._req("GET", *a, **k)
    def _post(self, *a, **k): return self._req("POST", *a, **k)

    # Symbols utils
    @staticmethod
    def _sym_v3(s: str) -> str: return s.replace("/","")
    @staticmethod
    def _sym_v2(s: str) -> str: return s.replace("/","_")

    def _fill_from_exchangeInfo(self) -> int:
        ex = self._get("/api/v3/exchangeInfo")
        c=0
        for s in ex.get("symbols", []):
            if s.get("status")!="TRADING": continue
            base,quote=s.get("baseAsset"),s.get("quoteAsset")
            if not base or not quote: continue
            human=f"{base}/{quote}"
            info={"minQty":None,"stepSize":None,"minNotional":None}
            for f in s.get("filters", []):
                t=f.get("filterType")
                if t=="LOT_SIZE":
                    info["minQty"]=float(f.get("minQty","0") or 0)
                    info["stepSize"]=float(f.get("stepSize","0") or 0)
                elif t=="MIN_NOTIONAL":
                    info["minNotional"]=float(f.get("minNotional","0") or 0)
            self._map[human]=info; c+=1
        return c

    def _fill_from_v2_symbols(self) -> int:
        d = self._get("/open/api/v2/market/symbols", v2=True)  # может 404
        c=0
        for s in d.get("data", []):
            if str(s.get("state","")).upper() not in ("ENABLED","TRADING"): continue
            raw=s.get("symbol","")
            if "_" not in raw: continue
            base,quote=raw.split("_",1)
            human=f"{base}/{quote}"
            qty_scale=int(s.get("quantity_scale",0)); step=10**(-qty_scale) if qty_scale>0 else 0.0
            min_qty=float(s.get("min_qty") or 0.0)
            min_notional=float(s.get("min_amount") or 0.0)
            self._map[human]={"minQty":min_qty,"stepSize":step,"minNotional":min_notional}; c+=1
        return c

    def _fill_from_ticker_price(self) -> int:
        # Фоллбэк №3: список всех символов из тикеров.
        data = self._get("/api/v3/ticker/price")
        c=0
        for row in data:
            raw=row.get("symbol","")
            if not raw: continue
            # преобразуем ABCUSDT -> ABC/USDT
            if raw.endswith("USDT"):
                human=f"{raw[:-4]}/USDT"
            elif raw.endswith("BTC"):
                human=f"{raw[:-3]}/BTC"
            elif raw.endswith("ETH"):
                human=f"{raw[:-3]}/ETH"
            else:
                continue
            # разумные дефолты: позволят торговать, биржа отклонит при реальном несоответствии
            if human not in self._map:
                self._map[human]={"minQty":0.0,"stepSize":0.0,"minNotional":5.0}
                c+=1
        return c

    def load_markets(self) -> int:
        self._map.clear()
        loaded=0
        try: loaded=self._fill_from_exchangeInfo()
        except Exception as e: self.log.warning("exchangeInfo failed: %s", e)
        if loaded==0:
            try: loaded=self._fill_from_v2_symbols()
            except Exception as e: self.log.error("v2 symbols failed: %s", e)
        if loaded==0:
            try: loaded=self._fill_from_ticker_price()
            except Exception as e: self.log.error("ticker/price scan failed: %s", e)
        self._markets_loaded=True
        return loaded

    def has_symbol(self, symbol: str) -> bool:
        if not self._markets_loaded: self.load_markets()
        return symbol in self._map

    def filters(self, symbol: str) -> Dict[str, Any]:
        if not self._markets_loaded: self.load_markets()
        return self._map.get(symbol, {"minQty":0.0,"stepSize":0.0,"minNotional":5.0})

    # Market data
    def fetch_ohlcv(self, symbol: str, timeframe: str="1m", limit: int=300) -> List[List[float]]:
        lim=min(int(limit),200)
        try:
            d=self._get("/api/v3/klines", {"symbol": self._sym_v3(symbol), "interval": timeframe, "limit": lim})
            return [[int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])] for k in d]
        except Exception:
            d2=self._get("/open/api/v2/market/kline", {"symbol": self._sym_v2(symbol), "interval": timeframe, "limit": lim}, v2=True)
            out=[]
            for t,o,h,l,c,v in d2.get("data", []): out.append([int(t),float(o),float(h),float(l),float(c),float(v)])
            return out

    def ticker_price(self, symbol: str) -> Optional[float]:
        try:
            d=self._get("/api/v3/ticker/price", {"symbol": self._sym_v3(symbol)})
            return float(d.get("price"))
        except Exception:
            return None

    # Orders
    def market_buy_quote(self, symbol: str, quote_usd: float) -> Dict[str, Any]:
        p={"symbol":self._sym_v3(symbol),"side":"BUY","type":"MARKET","quoteOrderQty":f"{float(quote_usd):.8f}"}
        return self._post("/api/v3/order", p, signed=True)

    def market_sell_amount(self, symbol: str, amount: float) -> Dict[str, Any]:
        p={"symbol":self._sym_v3(symbol),"side":"SELL","type":"MARKET","quantity":f"{float(amount):.8f}"}
        return self._post("/api/v3/order", p, signed=True)

    # Balances
    @property
    def can_trade(self) -> bool: return self.has_private

    def free_usdt(self) -> float:
        if not self.has_private: return 0.0
        acc=self._get("/api/v3/account", signed=True)
        for b in acc.get("balances", []):
            if b.get("asset")=="USDT": return float(b.get("free","0"))
        return 0.0
