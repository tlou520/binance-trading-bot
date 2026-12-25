"""Motor de producción cross-sectional sincronizado (1m -> 1h -> 1D) para 2d+3e+11b (Sugerencias 2, 4 y 5).

Responsabilidades en vivo:
1. `MinuteBarAggregator`: recibe velas cerradas de 1 minuto de Binance (o precarga REST), agrega
   velas horarias UTC exactas con `rv1h` (volatilidad realizada intra-hora de 1m) y `c44` (cierre
   del minuto 44 -> `r15m` idéntico a `estrategias.py`), más velas diarias UTC cerradas.
2. `CrossSectionalPortfolioEngine`: aplica una barrera de sincronización horaria sobre las 6 monedas
   (`BTC, ETH, BNB, XRP, SOL, DOGE`) para calcular `rank7d`, `disp7` (`11b`), régimen de BTC (`3e`,
   salida de protección `7e`), tope de 3 en régimen débil ordenado por exceso, freno mensual
   Mark-to-Market `-3 %`, dimensionamiento continuo por ATR/convicción y **`ROLLOVER` sin comisión**
   a las 72 h.
3. Monitoreo **Champion / Shadow Challenger + CUSUM**: registra en `orders/multitf_shadow.csv` las
   decisiones del campeón junto a los retadores (`7e_base`, `2d3e11b_legacy`) y emite alerta si la
   deriva acumulada CUSUM supera el umbral configurado.
"""
import csv
import datetime as dt
import json
import os
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

import estrategias as E
from macro_calendar import is_news_blocked, load_macro_events
from prod_model import COINS_MAIN, load_monthly_bundle, predict_from_bundle
from prod_portfolio import (
    OpenPosition,
    StrategyConfig,
    classify_btc_regime,
    compute_slot_notional,
    evaluate_coin_signal,
    legacy_7e_config,
    legacy_2d3e11b_config,
)

MS_1M = 60_000
MS_1H = 3_600_000


class MinuteBarAggregator:
    """Agrega velas cerradas de 1 min a barras horarias UTC exactas (paridad con `estrategias.load`)."""

    def __init__(self, symbol: str, max_hours: int = 5400):
        self.symbol = symbol
        self.max_hours = max_hours
        self.cur_hour_ms: Optional[int] = None
        self.cur_mins: List[Tuple[int, float, float, float, float, float, float]] = []
        self.hours: deque = deque(maxlen=max_hours)

    def push_1m(
        self,
        open_time_ms: int,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float,
        tb: float,
    ) -> Optional[dict]:
        """Ingesta una vela cerrada de 1 min. Devuelve la barra de 1 h cerrada cuando termina el bloque."""
        hour_ms = (int(open_time_ms) // MS_1H) * MS_1H
        closed_bar = None
        if self.cur_hour_ms is not None and hour_ms > self.cur_hour_ms:
            closed_bar = self._flush_current()
        elif self.cur_hour_ms is not None and hour_ms < self.cur_hour_ms:
            return None  # fuera de orden / duplicado antiguo

        self.cur_hour_ms = hour_ms
        # Deduplicar por minuto exacto
        if self.cur_mins and self.cur_mins[-1][0] == int(open_time_ms):
            self.cur_mins[-1] = (int(open_time_ms), float(o), float(h), float(l), float(c), float(v), float(tb))
        else:
            self.cur_mins.append((int(open_time_ms), float(o), float(h), float(l), float(c), float(v), float(tb)))

        # Si ya llegó el minuto :59 cerrado, cerrar inmediatamente la hora sin esperar al minuto :00 siguiente
        minute_in_hour = (int(open_time_ms) - hour_ms) // MS_1M
        if minute_in_hour == 59:
            closed_bar = self._flush_current()
            self.cur_hour_ms = None
        return closed_bar

    def _flush_current(self) -> Optional[dict]:
        if not self.cur_mins:
            return None
        mins = sorted(self.cur_mins, key=lambda x: x[0])
        hour_ms = self.cur_hour_ms
        closes = np.array([m[4] for m in mins], dtype=np.float64)
        rv1h = float(pd.Series(np.log(closes)).diff().std()) if len(closes) >= 3 else 0.0
        if not np.isfinite(rv1h):
            rv1h = 0.0
        c44 = float(mins[0][1])
        for m in mins:
            if ((m[0] - hour_ms) // MS_1M) == 44:
                c44 = float(m[4])
                break
        bar = {
            "open_time": int(hour_ms),
            "o": float(mins[0][1]),
            "h": float(max(m[2] for m in mins)),
            "l": float(min(m[3] for m in mins)),
            "c": float(mins[-1][4]),
            "v": float(sum(m[5] for m in mins)),
            "tb": float(sum(m[6] for m in mins)),
            "n": len(mins),
            "rv1h": rv1h,
            "c44": c44,
        }
        self.hours.append(bar)
        self.cur_mins = []
        return bar

    def push_hour(self, bar: dict) -> None:
        """Inserta una barra horaria ya agregada (útil para precarga o pruebas de paridad)."""
        if self.hours and self.hours[-1]["open_time"] == int(bar["open_time"]):
            self.hours[-1] = dict(bar)
        else:
            self.hours.append(dict(bar))

    def to_dataframe(self) -> pd.DataFrame:
        if not self.hours:
            return pd.DataFrame()
        df = pd.DataFrame(list(self.hours))
        df.index = pd.to_datetime(df["open_time"].astype(np.int64), unit="ms")
        return df[["o", "h", "l", "c", "v", "tb", "n", "rv1h", "c44"]]


class CusumDriftMonitor:
    """Monitor secuencial CUSUM sobre retornos realizados frente a la media esperada del backtest."""

    def __init__(self, expected_mean: float = 0.015, slack: float = 0.01, threshold: float = 0.12):
        self.expected_mean = expected_mean
        self.slack = slack
        self.threshold = threshold
        self.neg_cusum = 0.0
        self.n_trades = 0

    def update(self, realized_net_return: float) -> Tuple[bool, float]:
        """Actualiza CUSUM bajista. Devuelve `(alert_triggered, current_cusum)`."""
        self.n_trades += 1
        shortfall = (self.expected_mean - float(realized_net_return)) - self.slack
        self.neg_cusum = max(0.0, self.neg_cusum + shortfall)
        return self.neg_cusum >= self.threshold, round(self.neg_cusum, 4)


SHADOW_COLUMNS = [
    "decision_utc",
    "symbol",
    "regime",
    "p72",
    "p24",
    "q90",
    "q95",
    "q98",
    "disp7",
    "btc_reg",
    "champion_signal",
    "challenger_7e_signal",
    "challenger_legacy_signal",
    "action_emitted",
]


class CrossSectionalPortfolioEngine:
    """Motor atómico de cartera para producción (`2d+3e+11b`), con paridad 1:1 con `prod_portfolio.py`."""

    def __init__(
        self,
        coins: Sequence[str] = COINS_MAIN,
        champion_cfg: Optional[StrategyConfig] = None,
        predictor: Optional[Callable[[Dict[str, pd.DataFrame], pd.Timestamp], Tuple[Dict[str, float], Dict[str, float], Dict[float, float]]]] = None,
        shadow_csv_path: Optional[str] = None,
        events: Optional[pd.DatetimeIndex] = None,
        initial_equity: float = 1000.0,
        state_path: Optional[str] = None,
        capital_cap_usdt: float = 0.0,
        rest_url: str = "https://api.binance.com",
        gap_fetcher: Optional[Callable[[str, int, int], List[Tuple[int, float, float, float, float, float, float]]]] = None,
    ):
        self.coins = list(coins)
        self.cfg = champion_cfg or StrategyConfig()
        self.cfg_7e = legacy_7e_config()
        self.cfg_legacy = legacy_2d3e11b_config()
        self.predictor = predictor
        self.shadow_csv_path = shadow_csv_path
        self.events = load_macro_events() if events is None else events
        self.aggregators: Dict[str, MinuteBarAggregator] = {s: MinuteBarAggregator(s) for s in self.coins}
        self.state_path = state_path
        self.capital_cap_usdt = max(0.0, float(capital_cap_usdt))
        self.rest_url = rest_url.rstrip("/")
        self.gap_fetcher = gap_fetcher

        # Estado en vivo sincronizado
        self.cash: float = float(self.capital_cap_usdt if self.capital_cap_usdt > 0 else initial_equity)
        self.positions: Dict[str, OpenPosition] = {}
        self.cur_month: Optional[Tuple[int, int]] = None
        self.month_start_eq: float = float(self.cash)
        self.month_realized_slot_ret: float = 0.0
        self.last_evaluated_hour_ms: Optional[int] = None
        self.pending_actions: List[dict] = []
        self.cusum = CusumDriftMonitor()
        self.bundle: Optional[dict] = None
        self.bundle_month: Optional[str] = None
        # Resumen de la última hora evaluada (solo lo lee el heartbeat; no influye en las decisiones)
        self.last_decision: Optional[dict] = None
        # Seguimiento de huecos 1m para recuperacion automatica tras reconexiones WS
        self._last_1m_ms: Dict[str, int] = {}
        self.gaps_recovered_1m: int = 0
        if self.state_path:
            self.load_state()

    def save_state(self) -> None:
        """Persiste el estado operativo del motor de forma atomica para sobrevivir reinicios."""
        if not self.state_path:
            return
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            payload = {
                "version": 1,
                "saved_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "cash": float(self.cash),
                "cur_month": list(self.cur_month) if self.cur_month else None,
                "month_start_eq": float(self.month_start_eq),
                "month_realized_slot_ret": float(self.month_realized_slot_ret),
                "last_evaluated_hour_ms": self.last_evaluated_hour_ms,
                "cusum": {
                    "neg_cusum": float(self.cusum.neg_cusum),
                    "n_trades": int(self.cusum.n_trades),
                },
                "positions": {
                    s: {
                        "coin": p.coin,
                        "entry_time": p.entry_time.isoformat(),
                        "original_entry_time": (p.original_entry_time or p.entry_time).isoformat(),
                        "entry_price": float(p.entry_price),
                        "qty": float(p.qty),
                        "entry_notional": float(p.entry_notional),
                        "tp_price": float(p.tp_price),
                        "regime_kind": int(p.regime_kind),
                        "atr_at_entry": float(p.atr_at_entry),
                        "age_hours": int(p.age_hours),
                        "rollovers": int(p.rollovers),
                    }
                    for s, p in self.positions.items()
                },
            }
            tmp_path = f"{self.state_path}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp_path, self.state_path)
        except Exception as e:
            print(f"[MULTITF] Aviso guardando estado {self.state_path}: {e}", flush=True)

    def load_state(self) -> bool:
        """Carga el estado persistido si existe. Devuelve True si se cargo correctamente."""
        if not self.state_path or not os.path.exists(self.state_path):
            return False
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.cash = float(data.get("cash", self.cash))
            cm = data.get("cur_month")
            self.cur_month = (int(cm[0]), int(cm[1])) if isinstance(cm, list) and len(cm) == 2 else None
            self.month_start_eq = float(data.get("month_start_eq", self.cash))
            self.month_realized_slot_ret = float(data.get("month_realized_slot_ret", 0.0))
            if data.get("last_evaluated_hour_ms") is not None:
                self.last_evaluated_hour_ms = int(data["last_evaluated_hour_ms"])
            c_info = data.get("cusum") or {}
            self.cusum.neg_cusum = float(c_info.get("neg_cusum", 0.0))
            self.cusum.n_trades = int(c_info.get("n_trades", 0))
            self.positions = {}
            for s, p in (data.get("positions") or {}).items():
                self.positions[str(s)] = OpenPosition(
                    coin=str(p["coin"]),
                    entry_time=pd.Timestamp(p["entry_time"]),
                    original_entry_time=pd.Timestamp(p.get("original_entry_time", p["entry_time"])),
                    entry_price=float(p["entry_price"]),
                    qty=float(p["qty"]),
                    entry_notional=float(p["entry_notional"]),
                    tp_price=float(p["tp_price"]),
                    regime_kind=int(p.get("regime_kind", 0)),
                    atr_at_entry=float(p.get("atr_at_entry", 0.02)),
                    age_hours=int(p.get("age_hours", 0)),
                    rollovers=int(p.get("rollovers", 0)),
                )
            print(
                f"[MULTITF] Estado restaurado desde {self.state_path}: cash={self.cash:.2f} USDT, "
                f"posiciones={len(self.positions)}",
                flush=True,
            )
            return True
        except Exception as e:
            print(f"[MULTITF] Aviso cargando estado {self.state_path}: {e}", flush=True)
            return False

    def sync_account_equity(self, free_usdt: float, open_symbols: Sequence[str] = ()) -> dict:
        """Sincroniza el capital libre y posiciones con el estado real verificado por Node en Binance."""
        open_coins = {str(s).upper().replace("USDT", "") for s in open_symbols if s}
        removed = []
        for s in list(self.positions.keys()):
            if s not in open_coins:
                self.positions.pop(s, None)
                removed.append(s)

        free_val = max(0.0, float(free_usdt))
        invested = sum(float(p.entry_notional) for p in self.positions.values())
        if self.capital_cap_usdt > 0:
            allowed_cash = max(0.0, self.capital_cap_usdt - invested)
            self.cash = min(free_val, allowed_cash)
        else:
            self.cash = free_val

        total_eq = self.cash + invested
        if not self.positions and total_eq > 0 and (self.cur_month is None or self.month_realized_slot_ret == 0.0):
            self.month_start_eq = total_eq

        self.save_state()
        return {
            "cash": round(float(self.cash), 2),
            "equity_est": round(float(total_eq), 2),
            "capital_cap_usdt": round(float(self.capital_cap_usdt), 2),
            "positions": sorted(self.positions.keys()),
            "removed_stale": removed,
        }

    def reconcile_buy_result(
        self,
        coin: str,
        filled: bool,
        fill_price: float = 0.0,
        qty: float = 0.0,
        quote_usdt: float = 0.0,
    ) -> dict:
        """Ajusta la posicion optimista del motor al fill real de Binance (o la revierte si la orden fallo)."""
        sym = coin.upper().replace("USDT", "")
        pos = self.positions.get(sym)
        if pos is None:
            return {"status": "missing"}
        if not filled or qty <= 0 or fill_price <= 0:
            self.positions.pop(sym, None)
            self.cash += float(pos.entry_notional)
            self.save_state()
            return {"status": "reverted", "cash": round(float(self.cash), 2)}

        real_quote = float(quote_usdt) if quote_usdt > 0 else float(fill_price) * float(qty)
        # Reconciliar diferencia entre nocional estimado y gastado realmente
        self.cash = max(0.0, self.cash + (float(pos.entry_notional) - real_quote))
        pos.entry_price = float(fill_price)
        pos.qty = float(qty)
        pos.entry_notional = real_quote
        if pos.atr_at_entry > 0:
            pos.tp_price = float(fill_price * (1.0 + self.cfg.tp_atr_mult * pos.atr_at_entry))
        self.save_state()
        return {"status": "synced", "cash": round(float(self.cash), 2), "entry_price": pos.entry_price}

    def reconcile_exit_result(self, coin: str, proceeds_usdt: float, est_ref_price: float = 0.0) -> dict:
        """Ajusta el efectivo del motor con el ingreso neto real reportado por Binance tras una venta."""
        if proceeds_usdt > 0 and est_ref_price > 0:
            # Solo persistimos si se envio informacion; la contabilidad principal ya acredito al emitir la salida
            pass
        self.save_state()
        return {"status": "ok", "cash": round(float(self.cash), 2)}

    def status(self) -> dict:
        """Estado del motor para el heartbeat horario de Node (solo lectura, sin efectos sobre la cartera)."""
        last_hours = {}
        for s in self.coins:
            hrs = self.aggregators[s].hours
            last_hours[s] = int(hrs[-1]["open_time"]) if hrs else None
        invested = sum(float(p.entry_notional) for p in self.positions.values())
        return {
            "bundle_month": self.bundle_month,
            "last_evaluated_hour_ms": self.last_evaluated_hour_ms,
            "last_hour_by_coin_ms": last_hours,
            "minutes_in_current_hour": {s: len(self.aggregators[s].cur_mins) for s in self.coins},
            "positions": {
                s: {"age_hours": int(p.age_hours), "entry_price": float(p.entry_price),
                    "tp_price": float(p.tp_price), "rollovers": int(p.rollovers)}
                for s, p in self.positions.items()
            },
            "cash": round(float(self.cash), 2),
            "equity_est": round(float(self.cash + invested), 2),
            "capital_cap_usdt": round(float(self.capital_cap_usdt), 2),
            "gaps_recovered_1m": int(self.gaps_recovered_1m),
            "cusum": round(float(self.cusum.neg_cusum), 6),
            "last_decision": self.last_decision,
        }

    def load_bundle_for_month(self, bundle_dir: str) -> None:
        self.bundle = load_monthly_bundle(bundle_dir)
        self.bundle_month = str(self.bundle["meta"]["month"])

    def _fetch_1m_range(self, pair: str, start_ms: int, end_ms: int) -> List[Tuple[int, float, float, float, float, float, float]]:
        """Descarga velas cerradas de 1m en [start_ms, end_ms] desde REST para rellenar huecos WS o hora en curso."""
        if self.gap_fetcher is not None:
            return list(self.gap_fetcher(pair, int(start_ms), int(end_ms)))
        import urllib.request as _urlreq

        out: List[Tuple[int, float, float, float, float, float, float]] = []
        cur = int(start_ms)
        end_i = int(end_ms)
        while cur <= end_i:
            url = f"{self.rest_url}/api/v3/klines?symbol={pair}&interval=1m&startTime={cur}&endTime={end_i}&limit=1000"
            with _urlreq.urlopen(url, timeout=15) as r:
                rows = json.loads(r.read().decode())
            if not rows:
                break
            for k in rows:
                ot = int(k[0])
                if ot > end_i:
                    break
                out.append((ot, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]), float(k[9])))
            nxt = int(rows[-1][0]) + MS_1M
            if nxt <= cur:
                break
            cur = nxt
        return out

    def preseed_history(
        self,
        data_dir: Optional[str] = None,
        rest_url: Optional[str] = None,
        lookback_days: int = 220,
    ) -> int:
        """Precarga ~220 días de velas horarias cerradas para que SMA200, EMA50 y r30d estén listos desde la hora 1.

        Usa primero los `.npy` locales de `1m` (si existen) y completa cualquier hueco hasta la última hora cerrada
        mediante el endpoint público `/api/v3/klines` (1h), además de los minutos cerrados de la hora en curso para
        que la primera barra horaria tenga las 60 velas completas. Marca `last_evaluated_hour_ms` en la última hora
        precargada para no disparar señales históricas al arrancar.
        """
        import urllib.request as _urlreq
        from mejoras import DATA20

        eff_rest = (rest_url or self.rest_url).rstrip("/")
        self.rest_url = eff_rest
        if "testnet" in eff_rest:
            print(
                "[MULTITF] AVISO TESTNET: Binance Testnet tiene liquidez sintetica con saltos irreales de precio; "
                "sirve para validar ejecucion/reconexiones, no rentabilidad de mercado.",
                flush=True,
            )

        d1m = data_dir or DATA20
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_ms = int(now_utc.timestamp() * 1000)
        now_hour_ms = (now_ms // MS_1H) * MS_1H
        last_closed_hour_ms = now_hour_ms - MS_1H
        last_closed_1m_ms = (now_ms // MS_1M) * MS_1M - MS_1M
        start_ts = pd.Timestamp(now_utc.replace(tzinfo=None)) - pd.Timedelta(days=lookback_days)
        start_ms = (int(start_ts.value // 10**6) // MS_1H) * MS_1H

        def _fetch_1h(pair: str, since_ms: int, until_ms: int) -> List[dict]:
            out: List[dict] = []
            cur = since_ms
            while cur <= until_ms:
                url = f"{eff_rest}/api/v3/klines?symbol={pair}&interval=1h&startTime={cur}&limit=1000"
                with _urlreq.urlopen(url, timeout=20) as r:
                    rows = json.loads(r.read().decode())
                if not rows:
                    break
                for k in rows:
                    ot = int(k[0])
                    if ot > until_ms:
                        break
                    o_, h_, l_, c_, v_, tb_ = map(float, (k[1], k[2], k[3], k[4], k[5], k[9]))
                    out.append({
                        "open_time": ot, "o": o_, "h": h_, "l": l_, "c": c_,
                        "v": v_, "tb": tb_, "n": 60, "rv1h": 0.0, "c44": o_,
                    })
                nxt = int(rows[-1][0]) + MS_1H
                if nxt <= cur:
                    break
                cur = nxt
            return out

        min_last_ms = None
        for s in self.coins:
            pair = f"{s}USDT"
            npy_path = os.path.join(d1m, f"{pair}_1m.npy")
            last_loaded_ms = start_ms - MS_1H
            if os.path.exists(npy_path):
                h_df = E.load(s, start=start_ts, data=d1m)
                for ts_idx, row in h_df.iterrows():
                    ot = int(ts_idx.value // 10**6)
                    if ot > last_closed_hour_ms:
                        continue
                    self.aggregators[s].push_hour({
                        "open_time": ot,
                        "o": float(row["o"]), "h": float(row["h"]), "l": float(row["l"]), "c": float(row["c"]),
                        "v": float(row["v"]), "tb": float(row["tb"]), "n": int(row["n"]),
                        "rv1h": float(row["rv1h"]) if np.isfinite(row["rv1h"]) else 0.0,
                        "c44": float(row["c44"]) if np.isfinite(row["c44"]) else float(row["o"]),
                    })
                    last_loaded_ms = ot

            if last_loaded_ms < last_closed_hour_ms:
                try:
                    gap_bars = _fetch_1h(pair, last_loaded_ms + MS_1H, last_closed_hour_ms)
                    for bar in gap_bars:
                        self.aggregators[s].push_hour(bar)
                        last_loaded_ms = bar["open_time"]
                except Exception as e:
                    print(f"[MULTITF] Aviso completando hueco REST de {pair}: {e}", flush=True)

            # Completar tambien los minutos cerrados de la hora en curso para no abrir la primera hora incompleta
            if last_closed_1m_ms >= now_hour_ms:
                try:
                    cur_mins = self._fetch_1m_range(pair, now_hour_ms, last_closed_1m_ms)
                    for ot, o_, h_, l_, c_, v_, tb_ in cur_mins:
                        self.aggregators[s].push_1m(ot, o_, h_, l_, c_, v_, tb_)
                        self._last_1m_ms[s] = max(self._last_1m_ms.get(s, -1), ot)
                except Exception as e:
                    print(f"[MULTITF] Aviso precargando minutos en curso de {pair}: {e}", flush=True)

            if self.aggregators[s].hours:
                s_last = int(self.aggregators[s].hours[-1]["open_time"])
                min_last_ms = s_last if min_last_ms is None else min(min_last_ms, s_last)

        if min_last_ms is not None:
            self.last_evaluated_hour_ms = min_last_ms
            ts_str = dt.datetime.fromtimestamp(min_last_ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            counts = min(len(self.aggregators[s].hours) for s in self.coins)
            print(f"[MULTITF] Precarga lista: {len(self.coins)} monedas x {counts} velas 1h (hasta {ts_str})", flush=True)
            return counts
        return 0

    def _predict_latest(
        self, P: Dict[str, pd.DataFrame], ts: pd.Timestamp
    ) -> Tuple[Dict[str, float], Dict[str, float], Dict[float, float]]:
        if self.predictor is not None:
            return self.predictor(P, ts)
        if self.bundle is None:
            raise RuntimeError("No hay paquete mensual cargado ni predictor inyectado en CrossSectionalPortfolioEngine")
        p72_map, p24_map = {}, {}
        for s in self.coins:
            row = P[s].loc[[ts]]
            if row[E.FEATS].isna().any().any():
                p72_map[s], p24_map[s] = np.nan, np.nan
            else:
                p72_map[s] = float(predict_from_bundle(self.bundle, "h72", row)[0])
                p24_map[s] = float(predict_from_bundle(self.bundle, "h24", row)[0])
        return p72_map, p24_map, self.bundle["h72"]["quantiles"]

    def ingest_1m(
        self,
        coin: str,
        open_time_ms: int,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float,
        tb: float,
    ) -> List[dict]:
        """Ingesta una vela cerrada de 1 min; recupera huecos REST tras reconexiones WS y evalua la barrera."""
        sym = coin.upper().replace("USDT", "")
        if sym not in self.aggregators:
            return []
        ot_ms = int(open_time_ms)
        actions: List[dict] = []

        # Si hubo reconexion WS y faltan velas 1m (hasta 48 h), rellenarlas via REST antes de esta vela
        last_seen = self._last_1m_ms.get(sym)
        if last_seen is not None and ot_ms > last_seen + MS_1M:
            gap_start = last_seen + MS_1M
            gap_end = ot_ms - MS_1M
            missing_mins = (gap_end - gap_start) // MS_1M + 1
            if 1 <= missing_mins <= 48 * 60:
                try:
                    recovered = self._fetch_1m_range(f"{sym}USDT", gap_start, gap_end)
                    for g_ot, g_o, g_h, g_l, g_c, g_v, g_tb in recovered:
                        if g_ot >= ot_ms or g_ot <= last_seen:
                            continue
                        g_closed = self.aggregators[sym].push_1m(g_ot, g_o, g_h, g_l, g_c, g_v, g_tb)
                        self.gaps_recovered_1m += 1
                        if g_closed is not None:
                            actions.extend(self._try_evaluate_barrier(int(g_closed["open_time"])))
                    if recovered:
                        print(f"[MULTITF] Recuperadas {len(recovered)} velas 1m faltantes para {sym}USDT tras reconexion.", flush=True)
                except Exception as e:
                    print(f"[MULTITF] Aviso recuperando hueco 1m de {sym}USDT ({missing_mins} min): {e}", flush=True)

        self._last_1m_ms[sym] = max(last_seen or -1, ot_ms)
        closed = self.aggregators[sym].push_1m(ot_ms, o, h, l, c, v, tb)
        if closed is not None:
            actions.extend(self._try_evaluate_barrier(int(closed["open_time"])))
        return actions

    def _try_evaluate_barrier(self, hour_ms: int) -> List[dict]:
        """Barrera de sincronización: dispara solo cuando TODAS las monedas tienen cerrada `hour_ms`."""
        if self.last_evaluated_hour_ms is not None and hour_ms <= self.last_evaluated_hour_ms:
            return []
        for s in self.coins:
            hrs = self.aggregators[s].hours
            if not hrs or int(hrs[-1]["open_time"]) < hour_ms:
                return []
        self.last_evaluated_hour_ms = hour_ms
        raw = {s: self.aggregators[s].to_dataframe() for s in self.coins}
        orig_coins, orig_slots = list(E.COINS), E.SLOTS
        try:
            E.COINS, E.SLOTS = list(self.coins), len(self.coins)
            P = E.prepare(raw)
        finally:
            E.COINS, E.SLOTS = orig_coins, orig_slots
        ts = pd.Timestamp(hour_ms, unit="ms")
        if ts not in P["BTC"].index:
            return []
        return self.on_hour_closed(P, ts)

    def notify_tp_filled(self, coin: str, fill_price: float, exit_time: pd.Timestamp) -> Tuple[bool, float]:
        """Notifica que la orden TP LIMIT en el libro de Binance se ejecutó."""
        sym = coin.upper().replace("USDT", "")
        pos = self.positions.pop(sym, None)
        if pos is None:
            return False, self.cusum.neg_cusum
        proceeds = pos.qty * float(fill_price) * (1.0 - self.cfg.tp_exit_cost)
        net_ret = proceeds / pos.entry_notional - 1.0
        self.cash += proceeds
        self.month_realized_slot_ret += net_ret / float(len(self.coins))
        res = self.cusum.update(net_ret)
        self.save_state()
        return res

    def on_hour_closed(
        self,
        P: Dict[str, pd.DataFrame],
        ts: pd.Timestamp,
        next_open_prices: Optional[Dict[str, float]] = None,
    ) -> List[dict]:
        """Evalúa una hora cerrada (idéntica a `simulate_hourly_portfolio`) y devuelve las acciones de cartera.

        `next_open_prices` solo se usa en modo replay/paridad; en vivo se toma `close` como referencia
        para el cálculo de nocional/TP (y Node aplica el fill real de la apertura siguiente).
        """
        m_key = (ts.year, ts.month)
        if self.cur_month is None:
            self.cur_month = m_key
            self.month_start_eq = self.cash + sum(pos.qty * float(P[s].loc[ts, "o"]) for s, pos in self.positions.items())
            self.month_realized_slot_ret = 0.0
        elif m_key != self.cur_month:
            self.cur_month = m_key
            self.month_start_eq = self.cash + sum(pos.qty * float(P[s].loc[ts, "o"]) for s, pos in self.positions.items())
            self.month_realized_slot_ret = 0.0

        actions: List[dict] = []

        # 1) Avanzar edad y revisar TP intra-hora (en replay/paridad; en vivo Node llama a notify_tp_filled)
        for s in list(self.positions.keys()):
            pos = self.positions[s]
            pos.age_hours += 1
            bar_h = float(P[s].loc[ts, "h"])
            bar_o = float(P[s].loc[ts, "o"])
            if next_open_prices is not None and bar_h >= pos.tp_price:
                fill_px = max(pos.tp_price, bar_o)
                alert, cval = self.notify_tp_filled(s, fill_px, ts + pd.Timedelta(hours=1))
                actions.append(
                    {
                        "action": "TP_FILLED",
                        "symbol": f"{s}USDT",
                        "coin": s,
                        "price": fill_px,
                        "open_time": int(ts.value // 10**6),
                        "cusum_alert": alert,
                        "cusum": cval,
                    }
                )

        eq_close = self.cash + sum(pos.qty * float(P[s].loc[ts, "c"]) for s, pos in self.positions.items())

        # 2) Variables del corte horario sincronizado
        b = P["BTC"].loc[ts]
        btc_reg = float(b["btc_reg"])
        btc_dc = float(b["dc"])
        btc_dema50 = float(b["dema50"])
        btc_dema50_5 = float(b["dema50_5"])
        btc_r24h = float(b["r24h"])
        strong, weak = classify_btc_regime(btc_reg, btc_dc, btc_dema50, btc_dema50_5)

        r7_vals = np.array([float(P[s].loc[ts, "r7d"]) for s in self.coins], dtype=np.float64)
        disp7 = float(np.nanstd(r7_vals, ddof=1)) if np.isfinite(r7_vals).sum() >= 2 else np.nan
        entry_ts = ts + pd.Timedelta(hours=1)
        news_ok = not is_news_blocked(entry_ts, events=self.events)

        p72_map, p24_map, qmap = self._predict_latest(P, ts)
        q90, q95, q98 = float(qmap[0.9]), float(qmap[0.95]), float(qmap[0.98])

        next_m_key = (entry_ts.year, entry_ts.month)
        if next_m_key != self.cur_month:
            eff_month_ret = 0.0
            eff_legacy_ret = 0.0
        else:
            eff_month_ret = (eq_close / self.month_start_eq - 1.0) if self.month_start_eq > 0 else 0.0
            eff_legacy_ret = self.month_realized_slot_ret

        monthly_blocked = (
            eff_month_ret <= -self.cfg.monthly_stop_loss
            if self.cfg.use_mtm_monthly_brake
            else eff_legacy_ret <= -self.cfg.monthly_stop_loss
        )

        # Evaluar Champion + Shadow Challengers (Sugerencia 5)
        champ_sigs = {}
        shadow_rows = []
        for s in self.coins:
            c_act, c_kind, c_exc = evaluate_coin_signal(
                p72_map[s], p24_map[s], q90, q95, q98, strong, weak, btc_reg, btc_r24h, disp7, news_ok, self.cfg
            )
            e7_act, _, _ = evaluate_coin_signal(
                p72_map[s], p24_map[s], q90, q95, q98, strong, weak, btc_reg, btc_r24h, disp7, news_ok, self.cfg_7e
            )
            lg_act, _, _ = evaluate_coin_signal(
                p72_map[s], p24_map[s], q90, q95, q98, strong, weak, btc_reg, btc_r24h, disp7, news_ok, self.cfg_legacy
            )
            champ_sigs[s] = (c_act, c_kind, c_exc)
            shadow_rows.append(
                {
                    "decision_utc": ts.isoformat(),
                    "symbol": f"{s}USDT",
                    "regime": "strong" if strong else ("weak" if weak else "off"),
                    "p72": round(p72_map[s], 6) if np.isfinite(p72_map[s]) else None,
                    "p24": round(p24_map[s], 6) if np.isfinite(p24_map[s]) else None,
                    "q90": round(q90, 6) if np.isfinite(q90) else None,
                    "q95": round(q95, 6) if np.isfinite(q95) else None,
                    "q98": round(q98, 6) if np.isfinite(q98) else None,
                    "disp7": round(disp7, 6) if np.isfinite(disp7) else None,
                    "btc_reg": round(btc_reg, 6) if np.isfinite(btc_reg) else None,
                    "champion_signal": int(c_act),
                    "challenger_7e_signal": int(e7_act),
                    "challenger_legacy_signal": int(lg_act),
                    "action_emitted": "HOLD",
                }
            )

        action_by_coin: Dict[str, str] = {}

        def _ref_exec_px(sym: str) -> float:
            if next_open_prices is not None and sym in next_open_prices:
                return float(next_open_prices[sym])
            return float(P[sym].loc[ts, "c"])

        # 3) Salidas de protección (7e) y vencimientos 72 h / Zero-Fee Rollover
        for s in list(self.positions.keys()):
            pos = self.positions[s]
            atr_now = float(P[s].loc[ts, "atr"])
            if pos.age_hours >= self.cfg.hold_hours:
                sig_act, sig_kind, _ = champ_sigs[s]
                can_roll = (
                    self.cfg.use_zero_fee_rollover
                    and sig_act
                    and not monthly_blocked
                    and (sig_kind != 1 or len(self.positions) <= self.cfg.weak_max_positions)
                    and np.isfinite(atr_now)
                )
                if can_roll:
                    roll_px = _ref_exec_px(s)
                    pos.age_hours = 0
                    pos.rollovers += 1
                    pos.regime_kind = sig_kind
                    pos.atr_at_entry = atr_now
                    pos.tp_price = float(roll_px * (1.0 + self.cfg.tp_atr_mult * atr_now))
                    action_by_coin[s] = "ROLLOVER"
                    actions.append(
                        {
                            "action": "ROLLOVER",
                            "symbol": f"{s}USDT",
                            "coin": s,
                            "new_tp_price": pos.tp_price,
                            "tp_pct": float(self.cfg.tp_atr_mult * atr_now),
                            "extend_hours": self.cfg.hold_hours,
                            "rollovers": pos.rollovers,
                            "open_time": int(ts.value // 10**6),
                        }
                    )
                    continue

                exit_px = _ref_exec_px(s)
                proceeds = pos.qty * exit_px * (1.0 - self.cfg.market_exit_cost)
                net_ret = proceeds / pos.entry_notional - 1.0
                self.cash += proceeds
                if next_m_key == self.cur_month:
                    self.month_realized_slot_ret += net_ret / float(len(self.coins))
                alert, cval = self.cusum.update(net_ret)
                del self.positions[s]
                action_by_coin[s] = "TIME_EXIT"
                actions.append(
                    {
                        "action": "TIME_EXIT",
                        "symbol": f"{s}USDT",
                        "coin": s,
                        "ref_price": exit_px,
                        "reason": "BARRERA DE TIEMPO 72H",
                        "open_time": int(ts.value // 10**6),
                        "cusum_alert": alert,
                        "cusum": cval,
                    }
                )
                continue

            c_now = float(P[s].loc[ts, "c"])
            if self.cfg.use_protective_exit and pos.regime_kind == 0 and (not strong) and (c_now < pos.entry_price):
                exit_px = _ref_exec_px(s)
                proceeds = pos.qty * exit_px * (1.0 - self.cfg.market_exit_cost)
                net_ret = proceeds / pos.entry_notional - 1.0
                self.cash += proceeds
                if next_m_key == self.cur_month:
                    self.month_realized_slot_ret += net_ret / float(len(self.coins))
                alert, cval = self.cusum.update(net_ret)
                del self.positions[s]
                action_by_coin[s] = "PROTECTIVE_EXIT"
                actions.append(
                    {
                        "action": "PROTECTIVE_EXIT",
                        "symbol": f"{s}USDT",
                        "coin": s,
                        "ref_price": exit_px,
                        "reason": "SALIDA DE PROTECCIÓN (BTC < SMA200)",
                        "open_time": int(ts.value // 10**6),
                        "cusum_alert": alert,
                        "cusum": cval,
                    }
                )

        # Recalcular patrimonio y freno mensual tras salidas
        eq_post_exit = self.cash + sum(pos.qty * _ref_exec_px(s) for s, pos in self.positions.items())
        if next_m_key == self.cur_month:
            eff_month_ret = (eq_post_exit / self.month_start_eq - 1.0) if self.month_start_eq > 0 else 0.0
            monthly_blocked = (
                eff_month_ret <= -self.cfg.monthly_stop_loss
                if self.cfg.use_mtm_monthly_brake
                else self.month_realized_slot_ret <= -self.cfg.monthly_stop_loss
            )

        # 4) Entradas nuevas ordenadas por exceso descendente
        if not monthly_blocked:
            cands = []
            for s in self.coins:
                if s in self.positions:
                    continue
                c_act, c_kind, c_exc = champ_sigs[s]
                atr_s = float(P[s].loc[ts, "atr"])
                if c_act and np.isfinite(atr_s) and atr_s > 0:
                    cands.append((c_exc, s, c_kind, atr_s))
            cands.sort(key=lambda x: -x[0])

            all_atrs = [float(P[s].loc[ts, "atr"]) for s in self.coins]
            valid_atrs = [a for a in all_atrs if np.isfinite(a) and a > 0]
            med_atr = float(np.median(valid_atrs)) if valid_atrs else np.nan

            for exc, s, rkind, atr_s in cands:
                if rkind == 1 and len(self.positions) >= self.cfg.weak_max_positions:
                    continue
                thr = (
                    q90 * (self.cfg.strong_margin if self.cfg.use_2d_strong_margin else 1.0)
                    if rkind == 0
                    else (q95 if rkind == 1 else q98)
                )
                notional = compute_slot_notional(
                    equity=eq_post_exit,
                    free_cash=self.cash,
                    n_slots=len(self.coins),
                    coin_atr=atr_s,
                    median_atr=med_atr,
                    pred72=float(p72_map[s]),
                    threshold=float(thr),
                    cfg=self.cfg,
                )
                if notional < 10.0:
                    continue
                ent_px = _ref_exec_px(s)
                qty = (notional * (1.0 - self.cfg.entry_cost)) / ent_px
                tp_pct = float(self.cfg.tp_atr_mult * atr_s)
                tp_px = float(ent_px * (1.0 + tp_pct))
                self.cash -= notional
                self.positions[s] = OpenPosition(
                    coin=s,
                    entry_time=entry_ts,
                    original_entry_time=entry_ts,
                    entry_price=ent_px,
                    qty=qty,
                    entry_notional=notional,
                    tp_price=tp_px,
                    regime_kind=rkind,
                    atr_at_entry=atr_s,
                    age_hours=0,
                    rollovers=0,
                )
                action_by_coin[s] = "BUY"
                actions.append(
                    {
                        "action": "BUY",
                        "symbol": f"{s}USDT",
                        "coin": s,
                        "quote_usdt": round(notional, 2),
                        "entry_price": ent_px,
                        "tp_price": tp_px,
                        "tp_pct": tp_pct,
                        "regime_kind": rkind,
                        "hold_hours": self.cfg.hold_hours,
                        "maker_first": True,
                        "tp_limit_native": True,
                        "open_time": int(ts.value // 10**6),
                    }
                )

        # Resumen para el heartbeat: moneda más cercana a su umbral y motivo concreto si no hubo compra
        try:
            regime = "strong" if strong else ("weak" if weak else "off")
            thr_now = (q90 * (self.cfg.strong_margin if self.cfg.use_2d_strong_margin else 1.0) if strong
                       else (q95 if weak else q98))
            eff_thr = max(float(thr_now), float(self.cfg.cost_floor)) if np.isfinite(thr_now) else float("nan")
            finite = [(float(p72_map[s]), s) for s in self.coins if np.isfinite(p72_map[s])]
            best_p72, best_coin = max(finite) if finite else (float("nan"), None)
            best_p24 = float(p24_map[best_coin]) if best_coin is not None and np.isfinite(p24_map.get(best_coin, np.nan)) else float("nan")

            no_trade_reason = None
            if not actions and best_coin is not None:
                if monthly_blocked:
                    no_trade_reason = "freno mensual -3%"
                elif not news_ok:
                    no_trade_reason = "ventana macro FOMC/NFP"
                elif regime == "off" and not (np.isfinite(btc_r24h) and btc_r24h > 0.0):
                    no_trade_reason = "BTC 24h <= 0 en regimen off"
                elif strong and self.cfg.use_3e_btc_brake and np.isfinite(btc_reg) and np.isfinite(btc_r24h) and btc_reg < self.cfg.brake_near_sma200 and btc_r24h < -self.cfg.brake_btc_drop24:
                    no_trade_reason = "filtro 3e (BTC cayendo cerca SMA200)"
                elif strong and self.cfg.use_11b_disp_filter and np.isfinite(disp7) and np.isfinite(btc_reg) and disp7 < self.cfg.disp7_min and btc_reg > self.cfg.disp_btc_ext:
                    no_trade_reason = "filtro 11b (baja dispersion)"
                elif np.isfinite(eff_thr) and best_p72 <= eff_thr:
                    no_trade_reason = "p72 bajo umbral"
                elif not (np.isfinite(best_p24) and best_p24 > 0.0):
                    no_trade_reason = f"{best_coin} p24 <= 0"
                elif weak and len(self.positions) >= self.cfg.weak_max_positions:
                    no_trade_reason = f"cupo debil lleno ({len(self.positions)}/{self.cfg.weak_max_positions})"
                elif best_coin in self.positions:
                    no_trade_reason = f"{best_coin} ya en cartera"

            self.last_decision = {
                "hour_utc": ts.isoformat(),
                "regime": regime,
                "btc_reg": round(btc_reg, 6) if np.isfinite(btc_reg) else None,
                "btc_r24h": round(btc_r24h, 6) if np.isfinite(btc_r24h) else None,
                "threshold": round(float(eff_thr), 6) if np.isfinite(eff_thr) else None,
                "best_coin": best_coin,
                "best_p72": round(best_p72, 6) if np.isfinite(best_p72) else None,
                "best_p24": round(best_p24, 6) if np.isfinite(best_p24) else None,
                "news_blocked": not news_ok,
                "monthly_blocked": bool(monthly_blocked),
                "no_trade_reason": no_trade_reason,
                "actions": [f"{a['action']} {a['coin']}" for a in actions],
            }
        except Exception:
            self.last_decision = {"hour_utc": ts.isoformat(), "actions": [f"{a['action']} {a['coin']}" for a in actions]}

        # Registrar fila de shadow/challenger
        if self.shadow_csv_path:
            for row in shadow_rows:
                sym = row["symbol"].replace("USDT", "")
                if sym in action_by_coin:
                    row["action_emitted"] = action_by_coin[sym]
            self._append_shadow_rows(shadow_rows)

        if actions or self.positions:
            self.save_state()

        self.pending_actions.extend(actions)
        return actions

    def pop_actions(self) -> List[dict]:
        out = list(self.pending_actions)
        self.pending_actions.clear()
        return out

    def _append_shadow_rows(self, rows: List[dict]) -> None:
        os.makedirs(os.path.dirname(self.shadow_csv_path), exist_ok=True)
        exists = os.path.exists(self.shadow_csv_path)
        with open(self.shadow_csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=SHADOW_COLUMNS)
            if not exists:
                w.writeheader()
            w.writerows(rows)
