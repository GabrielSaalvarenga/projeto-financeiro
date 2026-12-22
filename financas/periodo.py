"""Quanto cada investimento rendeu num período escolhido (1, 3 ou 6 meses, 1 ano, no ano, desde o início ou datas suas).

Os mesmos períodos (`PRESETS` e `preset_range`) valem também em Gastos, Entradas e na Visão geral.

Regra única para todos: resultado = valor no fim − valor no começo − o que entrou + o que saiu no período.
- "Começo" é o fim do dia anterior à data inicial; o fim é o fim do dia final (hoje: o valor de agora).
- Título com taxa: o caminho entre a aplicação e o valor de hoje segue o índice dele (CDI, IPCA ou prefixado),
  ajustado para bater nas duas pontas (aplicado na compra, valor da corretora hoje). Tesouro, a preço de
  mercado, segue a mesma curva: entre a compra e hoje é estimado.
- Fundo: cada aplicação e resgate rendendo a taxa média do próprio fundo (a mesma que dá o valor de hoje).
- Cripto: posição do histórico de operações no dia × fechamento daquele dia, em real e em dólar
  (resultado = variação do valor + o que foi realizado em vendas, sem contar o dinheiro que entrou).
Funções puras. Nada aqui é recomendação.
"""
from __future__ import annotations

import calendar
import math
from dataclasses import dataclass
from datetime import date, timedelta

from financas import rendafixa as rf

PRESETS = ["1m", "3m", "6m", "1 ano", "YTD", "Desde o início", "Personalizado"]
MONTHS_BACK = {"1m": 1, "3m": 3, "6m": 6, "1 ano": 12}
SINCE_START = "Desde o início"


def months_back(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 - n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def preset_range(name: str, today: date, first: date, custom: tuple | None = None) -> tuple[date, date]:
    """Datas (início, fim), as duas incluídas."""
    if name in MONTHS_BACK:
        a = months_back(today, MONTHS_BACK[name])
    elif name == "YTD":
        a = date(today.year, 1, 1)
    elif name == "Personalizado" and custom:
        a, b = sorted(custom)
        return max(a, first), min(b, today)
    else:
        a = first
    return max(a, first), today


# ------------------------------------------------------------------ meses de calendário (Gastos, Entradas)
CUR_MONTH, LAST_MONTH = "Mês atual", "Mês passado"
CAL_PRESETS = [CUR_MONTH, LAST_MONTH, "3m", "6m", "1 ano", "YTD", SINCE_START, "Personalizado"]


def month_end(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def calendar_range(name: str, today: date, first: date, custom: tuple | None = None) -> tuple[date, date]:
    """Datas (início, fim) em meses de calendário: Mês atual = o mês atual (dia 1 até hoje), 3m = o mês atual e os
    2 anteriores inteiros, 6m e 1 ano do mesmo jeito; "Mês passado" = o mês anterior inteiro (dia 1 ao último)."""
    if name == CUR_MONTH:
        name = "1m"
    if name in MONTHS_BACK:
        a = months_back(today.replace(day=1), MONTHS_BACK[name] - 1)
        return max(a, first), today
    if name == LAST_MONTH:
        a = months_back(today.replace(day=1), 1)
        return max(a, first), month_end(a)
    return preset_range(name, today, first, custom)


def previous_blocks(lo: date, hi: date, n_months: int, k: int) -> tuple[date, date]:
    """O mesmo recorte `k` blocos de `n_months` meses antes. Se o recorte para no meio do mês (hoje), o anterior
    para no mesmo dia; se vai até o fim do mês, o anterior também."""
    a = months_back(lo, n_months * k)
    b = month_end(months_back(hi, n_months * k)) if hi == month_end(hi) else months_back(hi, n_months * k)
    return a, b


@dataclass
class Result:
    gain: float                 # R$ no período
    base: float                 # valor no começo + o que entrou (para o %)
    start_value: float
    end_value: float
    inflow: float = 0.0
    outflow: float = 0.0
    estimated: bool = False     # o valor do começo (ou do fim) saiu de uma estimativa
    gain_usd: float | None = None
    base_usd: float | None = None

    @property
    def pct(self) -> float | None:
        return 100 * self.gain / self.base if self.base > 0.01 else None

    @property
    def pct_usd(self) -> float | None:
        return 100 * self.gain_usd / self.base_usd if self.gain_usd is not None and self.base_usd else None


# ------------------------------------------------------------------ títulos
def title_value(t: rf.Title, idx: rf.Indices, d: date) -> float | None:
    """Valor bruto do título no fim do dia `d` (antes da compra: 0)."""
    if not t.start or not t.applied:
        return None
    if d < t.start:
        return 0.0
    if d >= t.ref:
        return t.gross_now
    total = t.gross_now / t.applied
    frac = None
    if t.index and (not rf.needs_market(t) or idx.ok):
        g_d, g_r = rf.growth(t, idx, t.start, d), rf.growth(t, idx, t.start, t.ref)
        if g_r > 1 + 1e-9 and g_d > 0:
            frac = math.log(g_d) / math.log(g_r)
    if frac is None:  # sem índice: reta nos dias úteis
        n = rf.bdays(t.start, t.ref)
        frac = rf.bdays(t.start, d) / n if n else 1.0
    return t.applied * total ** min(max(frac, 0.0), 1.0)


def title_period(t: rf.Title, idx: rf.Indices, a: date, b: date) -> Result | None:
    if not t.start or not t.applied or t.start > b:
        return None
    s = a - timedelta(days=1)
    v0, v1 = title_value(t, idx, s), title_value(t, idx, b)
    if v0 is None or v1 is None:
        return None
    inflow = t.applied if a <= t.start <= b else 0.0
    est = (t.start < s < t.ref) or (t.start < b < t.ref)
    return Result(v1 - v0 - inflow, v0 + inflow, v0, v1, inflow, 0.0, est)


# ------------------------------------------------------------------ fundos
def fund_value(flows, gross_now: float, ref: date, d: date, rate_pct: float | None) -> float:
    """Valor do fundo no fim do dia `d`: cada aplicação/resgate até ali rendendo a taxa média do fundo."""
    if d >= ref:
        return gross_now
    r = (rate_pct or 0.0) / 100
    v = sum(f.amount * (1 + r) ** (rf.bdays(f.when, d) / 252) for f in flows if f.when <= d)
    return max(v, 0.0)


def fund_period(flows, gross_now: float, ref: date, rate_pct: float | None, a: date, b: date) -> Result | None:
    flows = [f for f in flows if f.when <= ref]
    if not flows or flows[0].when > b:
        return None
    s = a - timedelta(days=1)
    v0, v1 = fund_value(flows, gross_now, ref, s, rate_pct), fund_value(flows, gross_now, ref, b, rate_pct)
    inside = [f for f in flows if a <= f.when <= b]
    inflow = sum(f.amount for f in inside if f.amount > 0)
    outflow = -sum(f.amount for f in inside if f.amount < 0)
    est = (flows[0].when < s < ref) or (b < ref)
    return Result(v1 - v0 - inflow + outflow, v0 + inflow, v0, v1, inflow, outflow, est)


# ------------------------------------------------------------------ cripto
def price_on(closes: dict, symbol: str, day: date, tolerance: int = 4) -> float | None:
    """Fechamento do par no dia (ou no último dia antes, até `tolerance` dias); None se não houver."""
    for k in range(tolerance + 1):
        v = closes.get((symbol, (day - timedelta(days=k)).isoformat()))
        if v:
            return v
    return None


def coin_state(mark: dict, asset: str, closes: dict, day: date) -> dict | None:
    """Valor e resultado acumulado de uma moeda no fim de `day` (pelo histórico de operações)."""
    q, cb, cu, rb, ru, bb, bu, ub, uu = mark.get(asset, (0.0,) * 9)
    rb, ru = rb - ub, ru - uu  # venda da parte sem compra registrada: não tinha valor no histórico, fica fora
    if q <= 1e-12:
        px_usd, fx = 0.0, 0.0
    else:
        px_usd = 1.0 if asset in ("USDT", "USDC", "FDUSD", "BUSD") else price_on(closes, f"{asset}USDT", day)
        fx = price_on(closes, "USDTBRL", day)
        if not px_usd or not fx:
            return None
    v_usd = q * px_usd
    return {"value_brl": v_usd * fx, "value_usd": v_usd, "pnl_brl": v_usd * fx - cb + rb, "pnl_usd": v_usd - cu + ru,
            "cost_brl": cb, "cost_usd": cu, "bought_brl": bb, "bought_usd": bu}


def coin_period(coin: dict, marks: dict, closes: dict, a: date, b: date, today: date) -> Result | None:
    """Resultado de uma moeda no período, em real e em dólar. Hoje usa o valor e o resultado do cartão."""
    asset = coin["asset"]
    s = a - timedelta(days=1)
    st0 = coin_state(marks.get(s.isoformat(), {}), asset, closes, s)
    if b >= today:
        st1 = {"value_brl": coin["value_brl"], "value_usd": coin.get("value_usd") or 0.0,
               "pnl_brl": (coin.get("gain_brl") or 0.0) + coin.get("realized_brl", 0.0) - coin.get("uncovered_brl", 0.0),
               "pnl_usd": (coin.get("gain_usd") or 0.0) + coin.get("realized_usd", 0.0) - coin.get("uncovered_usd", 0.0),
               "cost_brl": coin.get("cost_brl") or 0.0, "cost_usd": coin.get("cost_usd") or 0.0}
        bb, bu = (marks.get(today.isoformat(), {}).get(asset) or (0.0,) * 9)[5:7]
        st1.update(bought_brl=bb, bought_usd=bu)
    else:
        st1 = coin_state(marks.get(b.isoformat(), {}), asset, closes, b)
    if st0 is None or st1 is None:
        return None
    if st1["value_brl"] < 0.01 and st0["value_brl"] < 0.01 and abs(st1["pnl_brl"] - st0["pnl_brl"]) < 0.01:
        return None  # não tinha a moeda no período
    # "aplicado no período": o dinheiro novo que ficou na moeda (comprar e vender no período não conta duas vezes);
    # o % é sobre tudo o que foi comprado no período, para quem comprou mais e vendeu no prejuízo não passar de -100%
    in_brl = max(st1["cost_brl"] - st0["cost_brl"], 0.0)
    buy_brl = max(st1["bought_brl"] - st0["bought_brl"], in_brl)
    buy_usd = max(st1["bought_usd"] - st0["bought_usd"], st1["cost_usd"] - st0["cost_usd"], 0.0)
    return Result(st1["pnl_brl"] - st0["pnl_brl"], st0["value_brl"] + buy_brl, st0["value_brl"], st1["value_brl"],
                  in_brl, 0.0, False, st1["pnl_usd"] - st0["pnl_usd"], st0["value_usd"] + buy_usd)


# ------------------------------------------------------------------ calendário
def add_event(events: dict, day: date, kind: str, label: str) -> None:
    """kind: 'buy' ou 'sell'. events: {data: {'buy': [...], 'sell': [...]}}."""
    events.setdefault(day, {"buy": [], "sell": []})[kind].append(label)


def crypto_events(events: dict, trades: list[dict], fmt_usd) -> None:
    """Compras (verde) e vendas (vermelho) da Binance, somadas por moeda no dia. Trocar cripto por cripto é
    compra de uma e venda da outra. Entrada e saída de cripto (transferência) não contam."""
    agg: dict[tuple, float] = {}
    stables = {"USDT", "USDC", "FDUSD", "BUSD"}
    for t in trades:
        q = t["quote"]
        if q in ("DEPOSIT", "WITHDRAW"):
            continue
        day = date.fromisoformat(str(t["time"])[:10])
        usd = float(t["quote_qty"]) if q in stables else None
        if t["is_buyer"]:
            k = (day, "buy", t["base"])
            agg[k] = agg.get(k, 0.0) + (usd or 0.0)
            if q not in stables and q != "BRL":
                agg.setdefault((day, "sell", q), 0.0)
        else:
            k = (day, "sell", t["base"])
            agg[k] = agg.get(k, 0.0) + (usd or 0.0)
            if q not in stables and q != "BRL":
                agg.setdefault((day, "buy", q), 0.0)
    for (day, kind, asset), usd in sorted(agg.items()):
        verb = "Compra" if kind == "buy" else "Venda"
        add_event(events, day, kind, f"{verb} de {asset}" + (f" ({fmt_usd(usd)})" if usd else ""))
