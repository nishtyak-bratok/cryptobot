# -*- coding: utf-8 -*-
import os, time, json, yaml, csv, logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, date
from typing import Dict, Any, List

from mexc_client import MexcClient
from ema_atr import compute_indicators
from executor import size_from_quote

PNL_FILE = "state/pnl_day.json"
POS_FILE = "state/positions.json"

# ---------- utils ----------
def load_cfg(path="config.yml"):
    alt = os.path.join("config", "config.yml")
    p = path if os.path.exists(path) else alt
    if not os.path.exists(p): raise FileNotFoundError("config.yml not found")
    with open(p, "r", encoding="utf-8") as f: return yaml.safe_load(f)

def setup_logger(cfg):
    lvl = getattr(logging, cfg.get("logging", {}).get("level", "INFO").upper(), logging.INFO)
    log = logging.getLogger("bot"); log.setLevel(lvl)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    ch = logging.StreamHandler(); ch.setFormatter(fmt); log.addHandler(ch)
    lg = cfg.get("logging", {}); path = lg.get("file", "logs/bot.log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = RotatingFileHandler(path, maxBytes=lg.get("rotate_mb", 5)*1024*1024, backupCount=lg.get("backups", 3), encoding="utf-8")
    fh.setFormatter(fmt); log.addHandler(fh); return log

def ensure_state():
    os.makedirs("state", exist_ok=True)
    if not os.path.exists(PNL_FILE):
        with open(PNL_FILE, "w", encoding="utf-8") as f:
            json.dump({"day": date.today().isoformat(), "realized_pnl": 0.0, "trades_today": 0}, f)
    if not os.path.exists(POS_FILE):
        with open(POS_FILE, "w", encoding="utf-8") as f: json.dump({}, f)

def load_pnl():  with open(PNL_FILE, "r", encoding="utf-8") as f: return json.load(f)
def save_pnl(d): with open(PNL_FILE, "w", encoding="utf-8") as f: json.dump(d, f, ensure_ascii=False, indent=2)
def load_positions():  with open(POS_FILE, "r", encoding="utf-8") as f: return json.load(f)
def save_positions(p): with open(POS_FILE, "w", encoding="utf-8") as f: json.dump(p, f, ensure_ascii=False, indent=2)

def log_trade_csv(**rec):
    os.makedirs("logs", exist_ok=True); path = os.path.join("logs", "trades.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rec.keys()))
        if new: w.writeheader()
        w.writerow(rec)

# ---------- bot ----------
class Bot:
    def __init__(self, cfg, log):
        self.cfg=cfg; self.log=log
        self.tf=cfg.get("timeframe","1m"); self.tf_trend=cfg.get("timeframe_trend","5m")
        self.lb=int(cfg.get("lookback_candles",300)); self.lb_trend=int(cfg.get("lookback_trend",300))
        self.poll=int(cfg.get("poll_interval_sec",5))
        fees=cfg.get("fees",{}); self.taker=float(fees.get("taker_bps",20))/10000.0
        self.maker=float(fees.get("maker_bps",0))/10000.0; self.slip=float(fees.get("slippage_bps",5))/10000.0
        self.cost_bps=self.taker+self.maker+self.slip
        self.stg=cfg.get("strategy",{}); self.filters=cfg.get("filters",{})
        risk=cfg.get("risk",{}); self.risk_pct=float(risk.get("risk_per_trade_pct",0.02))
        self.min_quote=float(risk.get("min_quote_usd",10)); self.max_open=int(risk.get("max_open_positions",5))
        sess=cfg.get("session",{}); self.max_ph=int(sess.get("max_trades_per_hour",15))
        self.max_pd=int(sess.get("max_trades_per_day",60)); self.max_loss_day=float(sess.get("max_daily_loss_usd",10))
        trade=cfg.get("trading",{}); self.enabled=bool(trade.get("enabled",True)); self.dry_run=bool(trade.get("dry_run",False))
        misc=cfg.get("misc",{}); self.cooldown=int(misc.get("cooldown_bars",2)); self.backoff=float(misc.get("backoff_sec",10))
        self.syms=[s for s in cfg.get("symbols",[]) if s.endswith("/USDT")]
        self.mexc=MexcClient(logger=self.log)
        self.p_state=load_pnl(); self.pos:Dict[str,Dict[str,Any]]=load_positions()
        self.trades_hour=0; self.last_hour=datetime.now(timezone.utc).hour

    def reset_day_if_needed(self):
        today=date.today().isoformat()
        if self.p_state.get("day")!=today:
            self.p_state={"day":today,"realized_pnl":0.0,"trades_today":0}; save_pnl(self.p_state)

    def can_trade_now(self)->bool:
        self.reset_day_if_needed()
        if self.p_state["realized_pnl"]<=-abs(self.max_loss_day):
            self.log.warning("Daily loss cap hit (%.2f). Trading paused.", self.p_state["realized_pnl"]); return False
        if self.p_state["trades_today"]>=self.max_pd: self.log.warning("Daily trade limit reached."); return False
        if self.trades_hour>=self.max_ph: self.log.warning("Hourly trade limit reached."); return False
        return True

    def boot(self):
        n=self.mexc.load_markets()
        valid=[s for s in self.syms if self.mexc.has_symbol(s)]
        missing=sorted(set(self.syms)-set(valid)); self.syms=valid
        self.log.info("Markets loaded: %s | Using: %s", n, ", ".join(self.syms))
        if missing: self.log.warning("Unsupported symbols skipped: %s", ", ".join(missing))
        if not self.syms: self.log.error("No usable symbols.")
        if self.enabled and not self.mexc.can_trade:
            self.log.warning("No private API keys. Switching to dry_run."); self.dry_run=True

    @staticmethod
    def _closed(ohlcv: List[List[float]])->List[List[float]]:
        return ohlcv[:-1] if len(ohlcv)>1 else []

    def fetch_bars(self, sym:str, tf:str, lb:int)->List[List[float]]:
        for i in range(3):
            try:
                d=self.mexc.fetch_ohlcv(sym, tf, lb)
                if d: return d
            except Exception as e:
                self.log.warning("[%s] fetch_ohlcv %s failed (%d/3): %s", sym, tf, i+1, e); time.sleep(self.backoff)
        self.log.debug("[%s] fetch_ohlcv %s -> empty", sym, tf); return []

    def price(self, sym:str)->float:
        p=self.mexc.ticker_price(sym); return float(p) if p else 0.0

    # --- sizing ---
    def quote_size(self, sym:str, px:float)->float:
        free=self.mexc.free_usdt(); target=max(self.min_quote, free*self.risk_pct)
        net=target*(1-self.cost_bps); f=self.mexc.filters(sym)
        amt, ok = size_from_quote(net, px, f.get("stepSize") or 0.0, f.get("minQty") or 0.0, f.get("minNotional") or 0.0)
        q=float(amt*px) if ok else 0.0
        self.log.debug("[%s] sizing: free=%.2f target=%.2f net=%.2f -> quote=%.2f", sym, free, target, net, q)
        return q

    # --- orders ---
    def _buy(self, sym:str, quote:float)->float:
        if self.dry_run or not self.enabled:
            self.log.debug("[%s] DRY BUY %.2f", sym, quote); return quote/max(self.price(sym),1e-8)
        try:
            self.mexc.market_buy_quote(sym, quote); self.log.debug("[%s] BUY sent %.2f", sym, quote)
            return quote/max(self.price(sym),1e-8)
        except Exception as e:
            self.log.error("[%s] market BUY failed: %s", sym, e); return 0.0

    def _sell(self, sym:str, amount:float)->bool:
        if amount<=0: return False
        if self.dry_run or not self.enabled:
            self.log.debug("[%s] DRY SELL %.8f", sym, amount); return True
        try:
            self.mexc.market_sell_amount(sym, amount); self.log.debug("[%s] SELL sent %.8f", sym, amount); return True
        except Exception as e:
            self.log.error("[%s] market SELL failed: %s", sym, e); return False

    # --- logic ---
    def enter_long(self, sym:str, px:float, atr:float, ts:int):
        if len(self.pos)>=self.max_open: return
        quote=self.quote_size(sym, px)
        if quote<self.min_quote: return
        amt=self._buy(sym, quote)
        if amt<=0: return
        sl = px - float(self.stg.get("atr_mult_sl",2.0))*atr
        tp = px + float(self.stg.get("atr_mult_tp",3.0))*atr
        self.pos[sym]={"side":"long","entry":px,"amount":amt,"atr":atr,"sl":sl,"tp":tp,"ts":ts,"partial_done":False}
        save_positions(self.pos); self.trades_hour+=1; self.p_state["trades_today"]+=1; save_pnl(self.p_state)
        self.log.info("[%s] BUY ~%.2f USDT @ %.6f | SL=%.6f TP=%.6f", sym, quote, px, sl, tp)
        log_trade_csv(ts=ts, symbol=sym, side="BUY", qty=amt, price=px, notional=quote)

    def manage_long(self, sym:str, px:float):
        p=self.pos[sym]; atr=max(p.get("atr",0.0),1e-12)
        if (not p.get("partial_done",False)) and px-p["entry"]>=float(self.stg.get("partial_tp_atr",1.5))*atr:
            sell_amt=p["amount"]*0.5
            if self._sell(sym, sell_amt):
                p["amount"]-=sell_amt; p["partial_done"]=True; p["sl"]=max(p["sl"], p["entry"]+0.25*atr)
                realized=(px-p["entry"])*sell_amt*(1-self.cost_bps); self.p_state["realized_pnl"]+=realized; save_pnl(self.p_state)
                self.log.info("[%s] TP50 @ %.6f | realized=%.4f", sym, px, realized)
                log_trade_csv(ts=int(time.time()*1000), symbol=sym, side="TP50", qty=sell_amt, price=px, pnl=realized); save_positions(self.pos)
        if px<=p["sl"] or px>=p["tp"]:
            side="SL" if px<=p["sl"] else "TP"; sell_amt=p["amount"]
            if self._sell(sym, sell_amt):
                realized=(px-p["entry"])*sell_amt*(1-self.cost_bps); self.p_state["realized_pnl"]+=realized; save_pnl(self.p_state)
                self.log.info("[%s] %s @ %.6f | realized=%.4f", sym, side, px, realized)
                log_trade_csv(ts=int(time.time()*1000), symbol=sym, side=side, qty=sell_amt, price=px, pnl=realized)
                del self.pos[sym]; save_positions(self.pos); self.trades_hour+=1; self.p_state["trades_today"]+=1; save_pnl(self.p_state)
        elif px-p["entry"]>=1.0*atr:
            old=p["sl"]; p["sl"]=max(p["sl"], p["entry"])
            if p["sl"]!=old: self.log.debug("[%s] trail to BE: %.6f -> %.6f", sym, old, p["sl"]); save_positions(self.pos)

    def _trend_ok(self, ind5:Dict[str,float])->bool:
        if not self.filters.get("trend",{}).get("enabled",True): return True
        adx_min=float(self.stg.get("adx_min",20.0))
        ok = (ind5["trend_up"] is True) and (ind5["adx"]>=adx_min)
        self.log.debug("trend_ok=%s | trend_up=%s adx=%.2f>=%.2f", ok, ind5["trend_up"], ind5["adx"], adx_min)
        return ok

    def _entry_breakout_ok(self, ind1:Dict[str,float])->bool:
        # Пробой Donchian верхней границы на закрытом баре с ретестом (опционально)
        close = ind1["close"]
        up = ind1["donchian_up"]; up_prev = ind1["donchian_up_prev"]
        require_retest = bool(self.stg.get("require_retest", True))
        # breakout на закрытом баре: предыдущий close был <= up_prev, текущий close > up
        breakout = (close > up) and True  # предыдущий close уже учитывается в формуле up_prev/up
        if require_retest:
            # упрощённо проверяем: текущая свеча сходила до уровня предыдущей границы
            # для этого нужен low последней закрытой свечи; в compute_indicators его нет -> передадим отдельно
            return breakout and getattr(ind1, "_low_retest_ok", True)
        return breakout

    def loop(self):
        while True:
            try:
                nowh=datetime.now(timezone.utc).hour
                if nowh!=self.last_hour: self.trades_hour=0; self.last_hour=nowh
                if not self.syms: self.log.error("No symbols to trade. Stop."); time.sleep(self.poll); continue
                if not self.can_trade_now(): time.sleep(self.poll); continue

                for sym in self.syms:
                    # 5m тренд
                    t5=self.fetch_bars(sym, self.tf_trend, self.lb_trend)
                    if len(t5)<60: self.log.debug("[%s] skip: 5m bars < 60", sym); continue
                    closed5=t5[:-1]; ind5=compute_indicators(closed5, self.stg, self.filters)
                    self.log.debug("[%s] 5m trend_up=%s adx=%.2f", sym, ind5["trend_up"], ind5["adx"])
                    if not self._trend_ok(ind5):
                        self.log.debug("[%s] skip: trend filter", sym); continue

                    # 1m вход
                    t1=self.fetch_bars(sym, self.tf, self.lb)
                    if len(t1)<max(60, int(self.stg.get("donchian_period",20))+2): self.log.debug("[%s] skip: 1m bars too few", sym); continue
                    closed1=t1[:-1]; ind1=compute_indicators(closed1, self.stg, self.filters)

                    # проставим флаг ретеста на основании low последней закрытой свечи
                    last_low = closed1[-1][3]
                    ind1.__dict__ = {}  # создаём динамический контейнер
                    setattr(ind1, "_low_retest_ok", (last_low <= ind1["donchian_up_prev"]) if isinstance(ind1, dict) else True)

                    self.log.debug("[%s] 1m close=%.6f donch_up=%.6f up_prev=%.6f", sym, ind1["close"], ind1["donchian_up"], ind1["donchian_up_prev"])

                    if sym in self.pos:
                        self.manage_long(sym, ind1["close"])
                        continue

                    if self._entry_breakout_ok(ind1):
                        ts_last=int(closed1[-1][0])
                        self.enter_long(sym, ind1["close"], ind1["atr"], ts_last)
                    else:
                        self.log.debug("[%s] no signal", sym)

                time.sleep(self.poll)
            except Exception as e:
                self.log.error("loop error: %s", e); time.sleep(self.backoff)

# ---------- main ----------
def main():
    ensure_state(); cfg=load_cfg(); log=setup_logger(cfg)
    bot=Bot(cfg, log); bot.boot(); bot.loop()

if __name__ == "__main__":
    main()
