"""Renda fixa título a título: quanto rendeu, quanto sai se resgatar hoje e quanto sai numa data (estimativa).

Funções puras sobre o registro que a corretora manda pela Pluggy (`holdings.raw`) e sobre os índices do
Banco Central (financas/mercado.py). Regras usadas:
- rendimento composto por dias úteis/252, com os feriados nacionais (confere centavo a centavo com a XP);
- IR regressivo sobre o ganho (22,5% até 180 dias, 20% até 360, 17,5% até 720, 15% depois), isento em
  LCI/LCA/CRI/CRA; IOF regressivo nos primeiros 29 dias;
- valores de HOJE vêm da corretora (bruto, impostos e líquido); a conta própria só entra para o futuro;
- CDI futuro: CDI de hoje caminhando até a Selic prevista no Focus (fim de cada ano) menos 0,10;
  IPCA futuro: mediana anual do Focus. Projeção é estimativa: o índice real vai ser outro.
Nada aqui é recomendação: são as contas do próprio título.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

import numpy as np

IR_TABLE = ((180, 22.5), (360, 20.0), (720, 17.5))
IOF_TABLE = (96, 93, 90, 86, 83, 80, 76, 73, 70, 66, 63, 60, 56, 53, 50, 46, 43, 40, 36, 33, 30, 26, 23, 20, 16,
             13, 10, 6, 3)
EXEMPT = {"LCI", "LCA", "CRI", "CRA", "LCD", "LIG"}
CDI_BELOW_SELIC = 0.10  # o CDI costuma ficar 0,10 ponto abaixo da Selic


# ------------------------------------------------------------------ calendário
def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    lw = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * lw) // 451
    return date(y, (h + lw - 7 * m + 114) // 31, (h + lw - 7 * m + 114) % 31 + 1)


@lru_cache(maxsize=None)
def _holidays() -> np.ndarray:
    out = []
    for y in range(2000, 2101):
        e = _easter(y)
        out += [date(y, 1, 1), date(y, 4, 21), date(y, 5, 1), date(y, 9, 7), date(y, 10, 12), date(y, 11, 2),
                date(y, 11, 15), date(y, 12, 25), e - timedelta(48), e - timedelta(47), e - timedelta(2),
                e + timedelta(60)]
        if y >= 2024:
            out.append(date(y, 11, 20))  # Consciência Negra, feriado nacional desde 2024
    return np.array(sorted(out), dtype="datetime64[D]")


def bdays(a: date, b: date) -> int:
    """Dias úteis em [a, b)."""
    return int(np.busday_count(a, b, holidays=_holidays())) if b > a else 0


def bday_list(a: date, b: date) -> list[date]:
    if b <= a:
        return []
    days = np.arange(np.datetime64(a), np.datetime64(b), dtype="datetime64[D]")
    return [d.astype(date) for d in days[np.is_busday(days, holidays=_holidays())]]


# ------------------------------------------------------------------ impostos
def ir_rate(days: int) -> float:
    for limit, rate in IR_TABLE:
        if days <= limit:
            return rate
    return 15.0


def iof_rate(days: int) -> float:
    return IOF_TABLE[max(days, 1) - 1] if days < 30 else 0.0


def taxes(applied: float, gross: float, start: date, when: date, exempt: bool) -> tuple[float, float]:
    """(IOF, IR) sobre o ganho de um resgate em `when`."""
    gain = max(0.0, gross - applied)
    n = (when - start).days
    iof = gain * iof_rate(n) / 100
    ir = 0.0 if exempt else (gain - iof) * ir_rate(n) / 100
    return iof, ir


# ------------------------------------------------------------------ índices
class Indices:
    """CDI e IPCA realizados (Banco Central) e projetados (Focus)."""

    def __init__(self, m: dict | None, today: date | None = None):
        self.ok = bool(m)
        self.today = today or date.today()
        m = m or {}
        self.cdi = {date.fromisoformat(k): v / 100 for k, v in (m.get("cdi") or {}).items()}
        self.cdi_last = max(self.cdi) if self.cdi else self.today - timedelta(days=1)
        self.cdi_now = float(m.get("cdi_hoje") or 0)
        self.ipca = {k: v / 100 for k, v in (m.get("ipca") or {}).items()}
        focus = m.get("focus") or {}
        self.focus_date = focus.get("data")
        self.ipca_year = {int(k): v for k, v in (focus.get("IPCA") or {}).items()}
        pts = [(self.today, self.cdi_now)] + sorted(
            (date(int(y), 12, 31), v - CDI_BELOW_SELIC) for y, v in (focus.get("Selic") or {}).items()
            if date(int(y), 12, 31) > self.today)
        self._cdi_pts = [(np.datetime64(d).astype(int), v) for d, v in pts]

    def cdi_annual(self, d: date) -> float:
        """CDI anual (%) esperado no dia `d` (linha reta entre hoje e a Selic prevista no fim de cada ano)."""
        xs, ys = zip(*self._cdi_pts)
        return float(np.interp(np.datetime64(d).astype(int), xs, ys))

    def cdi_factor(self, a: date, b: date, pct: float = 100.0) -> float:
        f = 1.0
        for d in bday_list(a, b):
            if d <= self.cdi_last:
                r = self.cdi.get(d)
                if r is None:
                    continue  # dia sem CDI publicado (feriado local da B3)
            else:
                r = (1 + self.cdi_annual(d) / 100) ** (1 / 252) - 1
            f *= 1 + r * pct / 100
        return f

    def ipca_month(self, ym: str) -> float:
        if ym in self.ipca:
            return self.ipca[ym]
        y = int(ym[:4])
        annual = self.ipca_year.get(y) or (self.ipca_year[max(self.ipca_year)] if self.ipca_year else 4.0)
        return (1 + annual / 100) ** (1 / 12) - 1

    def ipca_factor(self, a: date, b: date) -> float:
        """Inflação acumulada em [a, b), dia a dia, com o IPCA do mês anterior (como o Tesouro aplica)."""
        if b <= a:
            return 1.0
        f, d = 1.0, a
        while d < b:
            nxt = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
            end = min(nxt, b)
            prev = (d.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            f *= (1 + self.ipca_month(prev)) ** ((end - d).days / (nxt - d.replace(day=1)).days)
            d = end
        return f


# ------------------------------------------------------------------ título
def _d(v) -> date | None:
    return date.fromisoformat(str(v)[:10]) if v else None


@dataclass
class Title:
    name: str
    source: str
    kind: str            # CDB, CRI, TREASURY, …  (fundo: INVESTMENT_FUND etc.)
    is_fund: bool
    issuer: str | None
    index: str | None    # PRE · CDI · IPCA · SELIC · None (fundo ou não informado)
    pct: float           # % do índice (110% do CDI)
    spread: float        # % a.a.: taxa do prefixado ou adicional ao índice
    applied: float | None
    start: date | None
    due: date | None
    grace: date | None
    exempt: bool
    market: bool         # Tesouro: o valor de hoje é a preço de mercado
    pays_from: date | None  # Renda+ / Educa+: quando começam as parcelas
    gross_now: float
    iof_now: float
    ir_now: float
    net_now: float
    ref: date
    rate_12m: float | None

    @property
    def rate_text(self) -> str:
        sp = f"{self.spread:.2f}".replace(".", ",")
        if self.index == "PRE":
            return f"Prefixado {sp}% a.a."
        if self.index == "IPCA":
            return f"IPCA + {sp}% a.a."
        if self.index in ("CDI", "SELIC"):
            base = f"{self.pct:g}% do {self.index.title() if self.index == 'SELIC' else 'CDI'}".replace(".", ",")
            return base + (f" + {sp}% a.a." if self.spread else "")
        return "Taxa não informada"

    @property
    def has_curve(self) -> bool:
        return bool(self.index and self.applied and self.start)


def from_raw(raw: dict, source: str) -> Title:
    sub = (raw.get("subtype") or raw.get("type") or "").upper()
    rt = (raw.get("rateType") or "").upper()
    fixed = raw.get("fixedAnnualRate")
    is_fund = (raw.get("type") or "").upper() in ("MUTUAL_FUND", "ETF", "EQUITY", "COE")
    if is_fund:
        index = None
    elif rt in ("CDI", "IPCA", "SELIC"):
        index = rt
    elif rt in ("", "PRE", "PREFIXADO") and fixed:
        index = "PRE"
    else:
        index = None
    pct = float(raw.get("rate") or 100) if index in ("CDI", "SELIC") else 100.0
    due = _d(raw.get("dueDate"))
    name = raw.get("name") or raw.get("code") or "?"
    pays_from = None
    if due and "RENDA+" in name.upper():
        pays_from = date(due.year - 19, 1, 15)   # 240 parcelas mensais até o vencimento
    elif due and "EDUCA+" in name.upper():
        pays_from = date(due.year - 4, 1, 15)    # 60 parcelas mensais
    gross = float(raw.get("amount") or raw.get("balance") or 0)
    net = float(raw.get("balance") or 0)
    return Title(
        name=name, source=source, kind=sub, is_fund=is_fund, issuer=raw.get("issuer"), index=index, pct=pct,
        spread=float(fixed or 0), applied=raw.get("amountOriginal"),
        start=_d(raw.get("purchaseDate") or raw.get("issueDate")), due=due, grace=_d(raw.get("gracePeriodDate")),
        exempt=bool(raw.get("taxExempt")) or sub in EXEMPT, market=sub == "TREASURY", pays_from=pays_from,
        gross_now=gross, iof_now=float(raw.get("taxes2") or 0), ir_now=float(raw.get("taxes") or 0), net_now=net,
        ref=_d(raw.get("date")) or date.today(), rate_12m=raw.get("lastTwelveMonthsRate"))


def growth(t: Title, idx: Indices, a: date, b: date) -> float:
    """Quanto o título multiplica entre `a` e `b` pela taxa contratada."""
    fixed = (1 + t.spread / 100) ** (bdays(a, b) / 252)
    if t.index == "PRE":
        return fixed
    if t.index == "CDI":
        return idx.cdi_factor(a, b, t.pct) * fixed
    if t.index == "SELIC":
        return idx.cdi_factor(a, b, t.pct) * (1 + CDI_BELOW_SELIC / 100) ** (bdays(a, b) / 252) * fixed
    if t.index == "IPCA":
        return idx.ipca_factor(a, b) * fixed
    return 1.0


def needs_market(t: Title) -> bool:
    return t.index in ("CDI", "SELIC", "IPCA")


def last_day(t: Title) -> date | None:
    """Até quando dá para projetar como um valor só: vencimento ou início das parcelas."""
    return t.pays_from or t.due


def value_at(t: Title, idx: Indices, when: date) -> dict | None:
    """Resgate estimado em `when` (limitado ao vencimento): bruto, IOF, IR, líquido e líquido em dinheiro de hoje."""
    if not t.has_curve or (needs_market(t) and not idx.ok):
        return None
    end = last_day(t)
    capped = bool(end and when >= end)
    when = end if capped else max(when, t.ref)
    if t.market:  # Tesouro: o de hoje é a mercado; o futuro vai pela curva (taxa contratada desde a compra)
        gross = t.applied * growth(t, idx, t.start, when)
    else:
        gross = t.gross_now * growth(t, idx, t.ref, when)
    iof, ir = taxes(t.applied, gross, t.start, when, t.exempt)
    net = gross - iof - ir
    infl = idx.ipca_factor(idx.today, when) if idx.ok else None
    return {"when": when, "capped": capped, "gross": gross, "iof": iof, "ir": ir, "net": net,
            "real": net / infl if infl else None, "gain_net": net - t.applied}


def curve_now(t: Title, idx: Indices) -> dict | None:
    """Valor pela taxa contratada hoje (para o Tesouro, comparar com o preço de mercado)."""
    if not t.has_curve or (needs_market(t) and not idx.ok):
        return None
    gross = t.applied * growth(t, idx, t.start, t.ref)
    iof, ir = taxes(t.applied, gross, t.start, t.ref, t.exempt)
    return {"gross": gross, "net": gross - iof - ir}


def summary(t: Title, idx: Indices) -> dict:
    """Como está indo: ganho até hoje, ao ano, e comparação com o CDI do mesmo período."""
    out: dict = {"net_now": t.net_now, "gross_now": t.gross_now, "taxes_now": t.iof_now + t.ir_now}
    if t.applied and t.start:
        out["applied"] = t.applied
        out["gain_gross"] = t.gross_now - t.applied
        out["gain_net"] = t.net_now - t.applied
        out["gain_pct"] = 100 * (t.gross_now / t.applied - 1)
        n = bdays(t.start, t.ref)
        out["days"] = (t.ref - t.start).days
        # título pela curva (CDB, CRI…) rende liso: dá para anualizar desde a primeira semana. Tesouro (a preço
        # de mercado) oscila: só depois de um mês, para um dia ruim não virar "-50% ao ano"
        if n >= 21 or (n >= 5 and t.has_curve and not t.market):
            out["annual_pct"] = 100 * ((t.gross_now / t.applied) ** (252 / n) - 1)
        if idx.ok and t.start >= min(idx.cdi, default=t.ref):
            cdi = idx.cdi_factor(t.start, t.ref)
            out["cdi_period_pct"] = 100 * (cdi - 1)
            if cdi > 1:
                out["pct_of_cdi"] = 100 * (t.gross_now / t.applied - 1) / (cdi - 1)
    if t.has_curve and t.due and t.due > t.ref and (not needs_market(t) or idx.ok) and idx.ok:
        # daqui ao fim, quanto a taxa contratada rende perto do CDI previsto (para comparar com alternativas)
        end = last_day(t)
        mine, cdi = growth(t, idx, t.ref, end), idx.cdi_factor(t.ref, end)
        if cdi > 1:
            out["ahead_pct_of_cdi"] = 100 * (mine - 1) / (cdi - 1)
    if t.is_fund and t.rate_12m is not None and idx.ok:
        a = idx.today - timedelta(days=365)
        if a >= min(idx.cdi, default=idx.today):
            out["cdi_12m"] = 100 * (idx.cdi_factor(a, idx.today) - 1)
    return out


def titles(hold_rows) -> list[Title]:
    """Títulos da posição mais recente que têm o registro completo da corretora."""
    out = []
    for r in hold_rows:
        raw = r.get("raw") if isinstance(r, dict) else getattr(r, "raw", None)
        if not isinstance(raw, (str, dict)) or not raw:  # sem registro (Binance, posições antigas): NaN/None
            continue
        data = json.loads(raw) if isinstance(raw, str) else raw
        src = r.get("source") if isinstance(r, dict) else r.source
        if float(data.get("balance") or 0) > 0:
            out.append(from_raw(data, src))
    return out


def oldest_start(ts: list[Title]) -> date | None:
    starts = [t.start for t in ts if t.start]
    return min(starts) if starts else None
