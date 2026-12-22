"""Binance moeda a moeda: preço médio, lucro, aportes em reais, imposto de renda e variações.

Funções puras sobre o que a sincronização guarda (crypto_trades, crypto_fiat, crypto_prices, holdings).
Regras:
- custo médio ponderado (o que a Receita pede), em reais e em dólar;
- operação em USDT/USDC/FDUSD vira reais pela cotação USDT/BRL do dia (fechamento diário da Binance);
- trocar uma cripto por outra (ex.: comprar BTC com USDT) é venda da que saiu, pelo valor do dia;
- taxa paga na própria moeda reduz a quantidade; taxa paga em outra moeda (BNB) sai do saldo dela.
O histórico começa na primeira operação que a Binance devolve; cripto que entrou de fora (airdrop,
depósito de outra corretora) não tem custo conhecido e o painel avisa. Nada aqui é recomendação.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

STABLES = {"USDT", "USDC", "FDUSD", "BUSD"}
MONTHLY_EXEMPTION = 35_000.0   # vendas de cripto no mês até este valor: isentas (regra de corretora nacional)


@dataclass
class Position:
    qty: float = 0.0
    cost_brl: float = 0.0
    cost_usd: float = 0.0
    realized_brl: float = 0.0
    realized_usd: float = 0.0
    fees_brl: float = 0.0
    uncovered: float = 0.0          # quantidade vendida além do que o histórico mostra comprado (custo desconhecido)
    estimated_qty: float = 0.0      # quanto entrou de fora (custo estimado pelo preço do dia da entrada)
    since: str | None = None        # desde quando o preço médio vale: a primeira compra depois de zerar a moeda
    bought_brl: float = 0.0         # tudo o que entrou de custo (compras), acumulado: o "aporte" de um período
    bought_usd: float = 0.0
    uncovered_brl: float = 0.0      # quanto entrou vendendo a parte sem compra registrada (fica fora dos períodos)
    uncovered_usd: float = 0.0
    realized_by_year: dict = field(default_factory=lambda: defaultdict(float))

    @property
    def avg_brl(self) -> float | None:
        return self.cost_brl / self.qty if self.qty > 1e-12 else None

    @property
    def avg_usd(self) -> float | None:
        return self.cost_usd / self.qty if self.qty > 1e-12 else None


class Rates:
    """USDT/BRL do dia (o último fechamento conhecido até aquela data)."""

    def __init__(self, closes: dict[str, float]):
        self.days = sorted(closes)
        self.vals = [closes[d] for d in self.days]

    def at(self, day: str) -> float | None:
        i = bisect_right(self.days, day) - 1
        return self.vals[i] if i >= 0 else (self.vals[0] if self.vals else None)


@dataclass
class Disposal:
    when: str           # AAAA-MM-DD
    asset: str
    qty: float
    proceeds_brl: float
    cost_brl: float

    @property
    def gain_brl(self) -> float:
        return self.proceeds_brl - self.cost_brl


def ledger(trades, rates: Rates, usd_price=None, negative: bool = False, marks: dict | None = None):
    """trades: dicts com time, base, quote, is_buyer, qty, quote_qty, commission, commission_asset (em ordem).
    usd_price(moeda, dia): preço em dólar, para trocas entre duas criptos (BTC → BNB).
    Venda maior do que o histórico mostra comprado tem duas explicações possíveis:
      negative=False: entrou cripto por fora ANTES (a posição zera e a venda extra fica sem custo);
      negative=True:  a moeda entrou por fora e saiu por fora depois (a posição fica "devendo" e a próxima
                      compra só tapa o buraco, sem entrar no preço médio).
    `reconcile` escolhe, moeda a moeda, a explicação que bate com o saldo de hoje.
    marks: {"AAAA-MM-DD": {}} a preencher com a foto de cada moeda no fim daquele dia
      (qtd, custo R$, custo US$, realizado R$, realizado US$, comprado R$, comprado US$, vendido sem custo R$, idem US$),
      para resultados por período.
    Devolve (posições por moeda, vendas, fotos de fim de ano {ano: {moeda: (qtd, custo R$)}}, trocas sem preço)."""
    unpriced = 0
    pos: dict[str, Position] = defaultdict(Position)
    sales: list[Disposal] = []
    year_end: dict[int, dict] = {}
    last_year = None

    pending_marks = sorted(marks) if marks is not None else []

    def take_marks(until: str) -> None:  # fotos dos dias que terminaram antes de `until`
        while pending_marks and pending_marks[0] < until:
            marks[pending_marks.pop(0)] = {a: (p.qty, p.cost_brl, p.cost_usd, p.realized_brl, p.realized_usd,
                                               p.bought_brl, p.bought_usd, p.uncovered_brl, p.uncovered_usd)
                                           for a, p in pos.items()}

    def snapshot(year: int) -> None:
        year_end[year] = {a: (p.qty, p.cost_brl) for a, p in pos.items() if p.qty > 1e-9}

    def acquire(asset, qty, brl, usd, day=None):
        p = pos[asset]
        if p.qty < 0 and qty > 0:  # tapa primeiro o buraco de uma venda sem compra (modo negative)
            fill = min(qty, -p.qty)
            p.qty += fill
            keep = (qty - fill) / qty
            qty, brl, usd = qty - fill, brl * keep, usd * keep
            if qty <= 0:
                return
        if p.cost_brl < 1.0 or p.since is None:  # estava zerada (ou quase): as compras de agora contam daqui
            p.since = day
        p.qty += qty
        p.cost_brl += brl
        p.cost_usd += usd
        p.bought_brl += brl
        p.bought_usd += usd

    def dispose(asset, qty, brl, usd, day, sale=True):
        p = pos[asset]
        cover = min(qty, max(p.qty, 0))
        frac = cover / p.qty if p.qty > 1e-12 else 0
        c_brl, c_usd = p.cost_brl * frac, p.cost_usd * frac
        before = p.qty
        p.qty -= qty if negative else cover
        if sale and before > 0 and p.qty < 0.05 * before:  # vendeu (quase) tudo: o "desde" recomeça na próxima compra
            p.since = None
        p.cost_brl -= c_brl
        p.cost_usd -= c_usd
        if qty - cover > 1e-9 * max(1, qty):
            p.uncovered += qty - cover          # vendeu mais do que o histórico mostra: custo desconhecido (zero)
            if sale:
                p.uncovered_brl += brl * (qty - cover) / qty
                p.uncovered_usd += usd * (qty - cover) / qty
        if sale:
            p.realized_brl += brl - c_brl
            p.realized_usd += usd - c_usd
            p.realized_by_year[int(day[:4])] += brl - c_brl
            sales.append(Disposal(day, asset, qty, brl, c_brl))
        return c_brl

    for t in trades:
        day = str(t["time"])[:10]
        take_marks(day)
        year = int(day[:4])
        if last_year is not None and year > last_year:
            for y in range(last_year, year):
                snapshot(y)
        last_year = year
        quote, base = t["quote"], t["base"]
        usdbrl = rates.at(day) or 0
        if quote == "DEPOSIT":  # entrou de fora: custo estimado pelo preço do dia
            p = usd_price(base, day) if usd_price else None
            usd = t["qty"] * (p or 0)
            acquire(base, t["qty"], usd * usdbrl, usd, day)
            pos[base].estimated_qty += t["qty"]
            unpriced += not p
            continue
        if quote == "WITHDRAW":  # saiu para fora (sua carteira, outra corretora): não é venda
            dispose(base, t["qty"], 0, 0, day, sale=False)
            continue
        if quote == "BRL":
            brl = t["quote_qty"]
            usd = brl / usdbrl if usdbrl else 0
        elif quote in STABLES:  # USDT, USDC, FDUSD ≈ 1 dólar
            usd = t["quote_qty"]
            brl = usd * usdbrl
        else:  # cripto por cripto: pelo preço em dólar de um dos lados, naquele dia
            p_q = usd_price(quote, day) if usd_price else None
            p_b = usd_price(base, day) if usd_price else None
            usd = t["quote_qty"] * p_q if p_q else (t["qty"] * p_b if p_b else 0)
            unpriced += not usd
            brl = usd * usdbrl
        fee, fee_asset = float(t.get("commission") or 0), t.get("commission_asset")
        got_base = t["qty"] - (fee if fee_asset == base and t["is_buyer"] else 0)
        got_quote = t["quote_qty"] - (fee if fee_asset == quote and not t["is_buyer"] else 0)
        if t["is_buyer"]:
            acquire(base, got_base, brl, usd, day)
            if quote != "BRL":
                dispose(quote, t["quote_qty"], brl, usd, day)
        else:
            dispose(base, t["qty"], brl, usd, day)
            if quote != "BRL":
                acquire(quote, got_quote, brl, usd, day)
        if fee and fee_asset not in (base, quote):  # taxa em BNB: sai do saldo de BNB, pelo custo médio dele
            pos[base if t["is_buyer"] else quote].fees_brl += dispose(fee_asset, fee, 0, 0, day, sale=False)
    take_marks("9999")
    if last_year is not None:
        for y in range(last_year, date.today().year):
            snapshot(y)
    return dict(pos), sales, year_end, unpriced


def reconcile(trades, rates: Rates, usd_price, balances: dict[str, float], marks: dict | None = None):
    """Roda as duas explicações e fica, para cada moeda, com a que termina mais perto do saldo real de hoje.
    Moeda que você não tem mais: a padrão (zera a posição). Devolve o mesmo que `ledger`."""
    ma = {d: {} for d in marks} if marks is not None else None
    mb = {d: {} for d in marks} if marks is not None else None
    a = ledger(trades, rates, usd_price, negative=False, marks=ma)
    b = ledger(trades, rates, usd_price, negative=True, marks=mb)
    pick = {}
    for asset in set(a[0]) | set(b[0]):
        real = balances.get(asset, 0.0)
        qa = a[0].get(asset, Position()).qty
        qb = max(b[0].get(asset, Position()).qty, 0.0)
        pick[asset] = b if asset in balances and abs(qb - real) + 1e-12 < abs(qa - real) else a
    pos = {k: pick[k][0][k] for k in pick if k in pick[k][0]}
    if marks is not None:  # a foto de cada moeda vem da mesma explicação escolhida para ela
        for d in marks:
            src = {id(a): ma[d], id(b): mb[d]}
            marks[d] = {k: (max(v[0], 0.0),) + tuple(v[1:]) for k in pick
                        if (v := src[id(pick[k])].get(k)) is not None}
    for p in pos.values():
        p.qty = max(p.qty, 0.0)
    sales = [s for s in a[1] if pick.get(s.asset, a) is a] + [s for s in b[1] if pick.get(s.asset) is b]
    sales.sort(key=lambda s: s.when)
    year_end = {}
    for y in set(a[2]) | set(b[2]):
        assets = set(a[2].get(y, {})) | set(b[2].get(y, {}))
        row = {k: pick.get(k, a)[2].get(y, {}).get(k) for k in assets}
        year_end[y] = {k: v for k, v in row.items() if v is not None}
    return pos, sales, year_end, a[3]


def usd_lookup(closes: dict[tuple, float]):
    """Preço em dólar de uma moeda num dia, a partir dos fechamentos guardados ({(par, dia): preço})."""
    by: dict[str, Rates] = {}
    tmp: dict[str, dict] = defaultdict(dict)
    for (sym, day), c in closes.items():
        if sym.endswith("USDT"):
            tmp[sym[:-4]][day] = c
    for a, d in tmp.items():
        by[a] = Rates(d)

    def price(asset: str, day: str) -> float | None:
        if asset in STABLES:
            return 1.0
        r = by.get(asset)
        return r.at(day) if r else None
    return price


def monthly_sales(sales: list[Disposal]) -> list[dict]:
    """Por mês: total vendido em reais (inclui troca de cripto por cripto), lucro e se passou de R$ 35 mil."""
    by: dict[str, dict] = {}
    for s in sales:
        m = by.setdefault(s.when[:7], {"month": s.when[:7], "proceeds": 0.0, "gain": 0.0, "n": 0})
        m["proceeds"] += s.proceeds_brl
        m["gain"] += s.gain_brl
        m["n"] += 1
    for m in by.values():
        m["over"] = m["proceeds"] > MONTHLY_EXEMPTION
    return sorted(by.values(), key=lambda m: m["month"], reverse=True)


def coins(pos: dict[str, Position], hold_rows: list[dict]) -> list[dict]:
    """Junta o que o histórico calcula com o saldo de hoje de cada moeda."""
    out = []
    for h in hold_rows:
        a = h["asset"]
        p = pos.get(a, Position())
        qty_now = float(h.get("quantity") or 0)
        value = float(h["value_brl"])
        row = {"asset": a, "qty": qty_now, "value_brl": value, "price_usd": h.get("price_usd"),
               "qty_tracked": p.qty, "realized_brl": p.realized_brl, "realized_usd": p.realized_usd,
               "realized_by_year": dict(p.realized_by_year), "uncovered": p.uncovered,
               "estimated_qty": p.estimated_qty, "since": p.since,
               "uncovered_brl": p.uncovered_brl, "uncovered_usd": p.uncovered_usd}
        if a == "BRL":
            row["kind"] = "reais"
        elif p.qty > 1e-12:
            # custo do saldo de hoje: se o histórico mostra menos do que tem (entrou de fora), o resto fica sem custo
            covered = min(qty_now, p.qty) if qty_now else p.qty
            row.update(avg_brl=p.avg_brl, avg_usd=p.avg_usd, cost_brl=p.avg_brl * covered,
                       cost_usd=p.avg_usd * covered, covered_qty=covered)
            value_cov = value * (covered / qty_now) if qty_now else 0
            row["gain_brl"] = value_cov - row["cost_brl"]
            row["gain_pct"] = 100 * row["gain_brl"] / row["cost_brl"] if row["cost_brl"] else None
            pusd = float(h.get("price_usd") or 0)
            if pusd:  # o mesmo resultado em dólar: cripto se mede nas duas moedas
                row["value_usd"] = qty_now * pusd
                row["gain_usd"] = covered * pusd - row["cost_usd"]
                row["gain_usd_pct"] = 100 * row["gain_usd"] / row["cost_usd"] if row["cost_usd"] else None
                row["fx_now"] = value / row["value_usd"] if row["value_usd"] else None   # dólar de hoje
            row["fx_buy"] = row["cost_brl"] / row["cost_usd"] if row["cost_usd"] else None  # dólar médio das compras
        row["missing_qty"] = max(0.0, qty_now - p.qty)        # entrou de fora (sem custo conhecido)
        row["extra_qty"] = max(0.0, p.qty - qty_now)           # histórico mostra mais do que tem (saiu por fora)
        out.append(row)
    return sorted(out, key=lambda r: -r["value_brl"])


def changes(asset: str, price_usd_now: float | None, closes: dict[tuple, float], today: date) -> dict:
    """Variação do preço em dólar em 1, 7 e 30 dias (fechamento diário da Binance)."""
    out = {}
    if not price_usd_now or asset in STABLES or asset == "BRL":
        return out
    for n in (1, 7, 30):
        d = (today - timedelta(days=n)).isoformat()
        c = closes.get((f"{asset}USDT", d))
        if c:
            out[n] = 100 * (price_usd_now / c - 1)
    return out


def load(conn, source: str = "binance") -> dict | None:
    """Tudo o que a tela precisa, lido do banco. None se a sincronização nova ainda não rodou."""
    trades = [dict(r) for r in conn.execute("SELECT * FROM crypto_trades ORDER BY time, trade_id")]
    if not trades:
        return None
    closes = {(s, d): c for s, d, c in conn.execute("SELECT symbol, day, close FROM crypto_prices")}
    rates = Rates({d: c for (s, d), c in closes.items() if s == "USDTBRL"})
    snap = conn.execute("SELECT MAX(snapshot) FROM holdings WHERE source=?", (source,)).fetchone()[0]
    hold = [dict(r) for r in conn.execute("SELECT * FROM holdings WHERE source=? AND snapshot=? AND value_brl >= 1",
                                          (source, snap))]
    pos, sales, year_end, unpriced = reconcile(trades, rates, usd_lookup(closes),
                                               {h["asset"]: float(h.get("quantity") or 0) for h in hold})
    history = {d: v for d, v in conn.execute(
        "SELECT snapshot, SUM(value_brl) FROM holdings WHERE source=? GROUP BY snapshot", (source,))}
    fiat = [dict(r) for r in conn.execute(
        "SELECT * FROM crypto_fiat WHERE lower(status) IN ('successful','success','completed') ORDER BY time")]
    return {"pos": pos, "sales": sales, "year_end": year_end, "unpriced": unpriced, "closes": closes,
            "trades": trades, "rates": rates, "balances": {h["asset"]: float(h.get("quantity") or 0) for h in hold},
            "coins": coins(pos, hold), "history": history, "fiat": fiat, "snapshot": snap,
            "first_trade": trades[0]["time"][:10], "value_now": sum(h["value_brl"] for h in hold),
            "value_now_usd": sum(h["quantity"] * h["price_usd"] for h in hold if h.get("price_usd"))}


def period_marks(data: dict, days) -> dict:
    """Fotos das moedas no fim de cada dia pedido (mesma escolha de explicação que o cartão usa)."""
    marks = {d.isoformat() if hasattr(d, "isoformat") else d: {} for d in days}
    reconcile(data["trades"], data["rates"], usd_lookup(data["closes"]), data["balances"], marks)
    return marks


def total_changes(history: dict[str, float], today: date) -> dict:
    """Variação do total da Binance em reais (posições diárias guardadas): 1, 7 e 30 dias."""
    if not history:
        return {}
    days = sorted(history)
    now = history[days[-1]]
    ref = date.fromisoformat(days[-1])  # a última posição guardada (não o relógio: o servidor pode estar em UTC)
    out = {}
    for n in (1, 7, 30):
        target = (ref - timedelta(days=n)).isoformat()
        prev = [d for d in days if d <= target]
        if prev:
            out[n] = (now - history[prev[-1]], 100 * (now / history[prev[-1]] - 1) if history[prev[-1]] else None)
    return out


IDEAL_BUY_PCT = 10.0  # preço atual pelo menos 10% abaixo do preço médio: "momento ideal de compra" (regra do dono)


def buy_moment(price_usd: float | None, avg_usd: float | None, ideal_pct: float = IDEAL_BUY_PCT) -> dict | None:
    """Regra do dono para a etiqueta de compra, pela cotação em dólar comparada ao preço médio em dólar:
    abaixo do médio = momento de compra; `ideal_pct`% ou mais abaixo = momento ideal. Não é recomendação."""
    if not price_usd or not avg_usd or price_usd >= avg_usd:
        return None
    below = 100 * (1 - price_usd / avg_usd)
    if below >= ideal_pct - 1e-9:  # 10% exatos contam (1 - 0,9 dá 9,99999…)
        txt = (f"Momento ideal de compra por preço atual estar {below:.1f}% menor que o preço médio"
               .replace(".", ","))
        return {"level": "ideal", "below_pct": below, "text": txt}
    return {"level": "compra", "below_pct": below,
            "text": "Momento de compra por preço atual estar menor que o preço médio"}


FIAT_STABLE_PAIRS = {f"{s}BRL" for s in STABLES}


@dataclass
class Lot:
    """Uma compra (as execuções da mesma ordem, no mesmo minuto, viram uma só) e o que resta dela hoje."""
    when: str                 # AAAA-MM-DD HH:MM (UTC)
    asset: str
    qty: float                # quantidade comprada (já sem a taxa paga na própria moeda)
    cost_brl: float | None
    cost_usd: float | None
    paid_with: str            # USDT, BRL, BNB…
    fx: float | None = None   # dólar usado no custo em reais
    left: float = 0.0         # quanto desta compra você ainda tem (as vendas consomem as compras mais antigas)

    @property
    def share(self) -> float:
        return self.left / self.qty if self.qty > 1e-12 else 0.0

    def result(self, price_usd: float | None, fx_now: float | None) -> dict:
        """Resultado só da parte que você ainda tem desta compra, em real e em dólar."""
        out = {"value_usd": None, "value_brl": None, "gain_usd": None, "gain_brl": None,
               "pct_usd": None, "pct_brl": None,
               "cost_usd": self.cost_usd * self.share if self.cost_usd is not None else None,
               "cost_brl": self.cost_brl * self.share if self.cost_brl is not None else None,
               "price_paid_usd": self.cost_usd / self.qty if self.cost_usd and self.qty else None}
        if price_usd:
            out["value_usd"] = self.left * price_usd
            if out["cost_usd"]:
                out["gain_usd"] = out["value_usd"] - out["cost_usd"]
                out["pct_usd"] = 100 * out["gain_usd"] / out["cost_usd"]
            if fx_now:
                out["value_brl"] = out["value_usd"] * fx_now
                if out["cost_brl"]:
                    out["gain_brl"] = out["value_brl"] - out["cost_brl"]
                    out["pct_brl"] = 100 * out["gain_brl"] / out["cost_brl"]
        return out


def _own_fx(trades) -> list[tuple[str, float]]:
    """Dólar (USDT/BRL) das suas próprias conversões de real em stablecoin, em ordem de tempo."""
    return [(t["time"], float(t["price"])) for t in trades
            if t["symbol"] in FIAT_STABLE_PAIRS and t["is_buyer"]]


def _fx_at(when: str, own: list[tuple[str, float]], rates: Rates) -> float | None:
    """O dólar que você pagou: a sua conversão de reais mais recente nas 48 h antes da compra; senão, o do dia."""
    i = bisect_right([t for t, _ in own], when) - 1
    if i >= 0:
        t, p = own[i]
        if when[:10] <= (date.fromisoformat(t[:10]) + timedelta(days=2)).isoformat():
            return p
    return rates.at(when[:10])


def lots(trades, rates: Rates, usd_price, asset: str, balance: float | None = None) -> list[Lot]:
    """Compra a compra de uma moeda, da mais recente para a mais antiga, só as que você ainda tem (parte ou toda).
    Vendas (e trocas por outra cripto, e taxas pagas nesta moeda) consomem as compras mais antigas primeiro;
    venda maior do que as compras feitas até ali vendeu cripto que entrou por fora e não consome compras futuras.
    Se o saldo de hoje for menor do que o histórico mostra (saiu por fora), a diferença também sai das mais antigas."""
    if asset in STABLES or asset == "BRL":
        return []
    own = _own_fx(trades)
    bought: list[Lot] = []
    last_key = None

    def consume(q: float) -> None:  # FIFO, só entre as compras que já existiam; o que sobrar entrou por fora antes
        for lt in bought:
            if q <= 0:
                return
            take = min(lt.left, q)
            lt.left -= take
            q -= take

    for t in trades:
        day = t["time"][:10]
        fee = float(t.get("commission") or 0) if t.get("commission_asset") == asset else 0.0
        if t["base"] == asset and t["is_buyer"]:
            qty, quote, qq = float(t["qty"]) - fee, t["quote"], float(t["quote_qty"])
            fx = _fx_at(t["time"], own, rates)
            if quote in STABLES:
                usd, brl = qq, (qq * fx if fx else None)
            elif quote == "BRL":
                brl, usd = qq, (qq / fx if fx else None)
            else:
                pu = usd_price(quote, day) if usd_price else None
                usd = qq * pu if pu else None
                brl = usd * fx if usd is not None and fx else None
            key = (t["symbol"], t["time"][:16])
            if key == last_key and bought:  # mesma ordem executada em partes
                lt = bought[-1]
                lt.qty += qty
                lt.left += qty
                lt.cost_usd = None if lt.cost_usd is None or usd is None else lt.cost_usd + usd
                lt.cost_brl = None if lt.cost_brl is None or brl is None else lt.cost_brl + brl
            else:
                bought.append(Lot(t["time"][:16], asset, qty, brl, usd, quote, fx, left=qty))
            last_key = key
            continue
        last_key = None
        if t["quote"] == asset and not t["is_buyer"]:  # vendeu outra cripto e recebeu esta
            qty = float(t["quote_qty"]) - fee
            pu = usd_price(asset, day) if usd_price else None
            fx = _fx_at(t["time"], own, rates)
            usd = qty * pu if pu else None
            bought.append(Lot(t["time"][:16], asset, qty, usd * fx if usd is not None and fx else None, usd,
                              t["base"], fx, left=qty))
        elif t["base"] == asset and not t["is_buyer"]:
            consume(float(t["qty"]) + fee)
        elif t["quote"] == asset and t["is_buyer"]:
            consume(float(t["quote_qty"]) + fee)
        elif fee:
            consume(fee)
    if balance is not None:  # saldo de hoje menor que o histórico: o resto saiu por fora (das mais antigas)
        consume(sum(lt.left for lt in bought) - balance)
    keep = [lt for lt in bought if lt.left > 1e-10 and lt.left * 1.0 >= 1e-6 * lt.qty]
    return sorted(keep, key=lambda lt: lt.when, reverse=True)
