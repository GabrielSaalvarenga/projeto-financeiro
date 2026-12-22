"""Binance — SOMENTE LEITURA.

Criar a chave na Binance com APENAS "Enable Reading" marcado (sem trade, sem
saque) e, de preferência, com restrição de IP. Só endpoints de consulta são usados.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from urllib.parse import urlencode

import requests

from .. import config
from ..db import log_sync

BASE = "https://api.binance.com"
STABLES = {"USDT", "USDC", "FDUSD", "BUSD"}


def _signed_get(path: str, **params) -> dict | list:
    """GET assinado (só leitura). Se a Binance pedir para esperar (429, limite de chamadas), espera e tenta de novo."""
    for attempt in range(4):
        params["timestamp"] = int(time.time() * 1000)
        query = urlencode(params)
        sig = hmac.new(config.BINANCE_API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
        r = requests.get(f"{BASE}{path}?{query}&signature={sig}",
                         headers={"X-MBX-APIKEY": config.BINANCE_API_KEY}, timeout=30)
        if r.status_code == 429 and attempt < 3:
            time.sleep(min(90, int(r.headers.get("Retry-After") or 60)))
            continue
        r.raise_for_status()
        return r.json()


def _price(symbol: str) -> float | None:
    r = requests.get(f"{BASE}/api/v3/ticker/price", params={"symbol": symbol}, timeout=15)
    return float(r.json()["price"]) if r.ok else None


def balances() -> dict[str, float]:
    total: dict[str, float] = defaultdict(float)
    for b in _signed_get("/api/v3/account", omitZeroBalances="true")["balances"]:
        asset = b["asset"][2:] if b["asset"].startswith("LD") else b["asset"]  # LDBTC = Earn legado
        total[asset] += float(b["free"]) + float(b["locked"])
    for path in ("/sapi/v1/simple-earn/flexible/position", "/sapi/v1/simple-earn/locked/position"):
        try:
            for row in _signed_get(path, size=100).get("rows", []):
                total[row["asset"]] += float(row.get("totalAmount") or row.get("amount") or 0)
        except requests.HTTPError:
            pass  # conta sem Earn ou permissão não concedida
    return {a: q for a, q in total.items() if q > 0}


# ------------------------------------------------------------------ histórico (só leitura)
QUOTES = ("USDT", "BRL", "USDC", "FDUSD", "BTC", "ETH", "BNB")  # pares contra cripto (SOLBTC) também contam
DAY_MS = 86_400_000
LOG = logging.getLogger("financas.binance")


def _ts(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _public(path: str, **params):
    r = requests.get(f"{BASE}{path}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_trades(conn, assets) -> int:
    """Compras e vendas no spot, par a par, só as novas (a partir do último tradeId guardado)."""
    valid = {x["symbol"] for x in _public("/api/v3/ticker/price")}  # todos os pares que existem hoje
    known = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM crypto_trades WHERE symbol NOT LIKE '%:%'")}
    # moedas que você tem hoje + as que já passaram pelo Converter/compra com reais (podem ter ido ao spot também)
    seen = {r[0] for r in conn.execute("SELECT base FROM crypto_trades UNION SELECT quote FROM crypto_trades")}
    assets = set(assets) | seen
    wanted = {f"{a}{q}" for a in assets for q in QUOTES if a != q} | known
    new = 0
    for sym in sorted(wanted & valid | known):
        quote = next((q for q in QUOTES if sym.endswith(q)), None)
        if not quote:
            continue
        last = conn.execute("SELECT MAX(trade_id) FROM crypto_trades WHERE symbol=?", (sym,)).fetchone()[0]
        # sem fromId a Binance devolve as MAIS RECENTES; fromId=0 começa da primeira operação
        params = {"symbol": sym, "limit": 1000, "fromId": 0 if last is None else last + 1}
        while True:
            try:
                rows = _signed_get("/api/v3/myTrades", **params)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 400:
                    break  # par sem negociação para esta conta
                raise
            for t in rows:
                conn.execute(
                    """INSERT OR IGNORE INTO crypto_trades(id, symbol, base, quote, trade_id, time, is_buyer, qty,
                       price, quote_qty, commission, commission_asset) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (f"{sym}:{t['id']}", sym, sym[: -len(quote)], quote, t["id"], _ts(t["time"]),
                     int(t["isBuyer"]), float(t["qty"]), float(t["price"]), float(t["quoteQty"]),
                     float(t.get("commission") or 0), t.get("commissionAsset")))
                new += 1
            if len(rows) < 1000:
                break
            params["fromId"] = rows[-1]["id"] + 1
    return new


def _swap(conn, uid: str, when_ms: int, give: str, give_qty: float, get: str, get_qty: float, fee: float = 0.0):
    """Guarda uma troca (Converter, compra com reais) no mesmo formato das operações do spot:
    se o que chegou é real ou dólar digital, é VENDA do que saiu; senão é COMPRA do que chegou."""
    if get == "BRL" or (get in STABLES and give not in STABLES and give != "BRL"):
        base, quote, buyer, qty, qq = give, get, 0, give_qty, get_qty
    else:
        base, quote, buyer, qty, qq = get, give, 1, get_qty, give_qty
    conn.execute(
        """INSERT OR IGNORE INTO crypto_trades(id, symbol, base, quote, trade_id, time, is_buyer, qty, price, quote_qty,
           commission, commission_asset) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid, f"{uid.split(':')[0]}:{base}{quote}", base, quote, 0, _ts(when_ms), buyer, qty,
         qq / qty if qty else 0, qq, fee, quote if fee else None))


def fetch_convert(conn) -> int:
    """Trocas pelo "Converter" (o botão Comprar/Vender do app usa isso): janelas de 30 dias, só leitura."""
    now = int(time.time() * 1000)
    last = conn.execute("SELECT MAX(time) FROM crypto_trades WHERE id LIKE 'CONVERT:%'").fetchone()[0]
    first_fiat = conn.execute("SELECT MIN(time) FROM crypto_fiat").fetchone()[0]
    ref = last or "2020-01-01"  # o Converter existe desde 2020; depois, só o que falta
    a = int(datetime.fromisoformat(ref[:10]).replace(tzinfo=timezone.utc).timestamp() * 1000) - 30 * DAY_MS
    n = 0
    while a < now:
        b = min(now, a + 30 * DAY_MS)
        for o in _signed_get("/sapi/v1/convert/tradeFlow", startTime=a, endTime=b, limit=1000).get("list") or []:
            if o.get("orderStatus") == "SUCCESS":
                _swap(conn, f"CONVERT:{o['orderId']}", int(o["createTime"]), o["fromAsset"], float(o["fromAmount"]),
                      o["toAsset"], float(o["toAmount"]))
                n += 1
        a = b
        time.sleep(1.2)  # consulta pesada: no máximo ~50 por minuto (a primeira vez cobre desde 2020)
    return n


def fetch_transfers(conn) -> int:
    """Cripto que entrou de fora (outra corretora, carteira, mineração) ou saiu para fora: janelas de 90 dias.
    Entrada não tem custo conhecido: o painel usa o preço do dia (custo estimado). Saída não é venda."""
    now = int(time.time() * 1000)
    last = conn.execute("SELECT MAX(time) FROM crypto_trades WHERE id LIKE 'DEP:%' OR id LIKE 'WD:%'").fetchone()[0]
    a = (int(datetime.fromisoformat(last[:10]).replace(tzinfo=timezone.utc).timestamp() * 1000) - 90 * DAY_MS
         if last else int(datetime(2018, 1, 1, tzinfo=timezone.utc).timestamp() * 1000))
    n = 0
    while a < now:
        b = min(now, a + 89 * DAY_MS)
        for d in _signed_get("/sapi/v1/capital/deposit/hisrec", startTime=a, endTime=b) or []:
            if int(d.get("status", 0)) in (1, 6):  # 1 = sucesso, 6 = creditado (sem saque liberado)
                conn.execute(
                    """INSERT OR IGNORE INTO crypto_trades(id, symbol, base, quote, trade_id, time, is_buyer, qty, price,
                       quote_qty) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (f"DEP:{d.get('id') or d['txId']}", f"DEP:{d['coin']}", d["coin"], "DEPOSIT", 0,
                     _ts(int(d["insertTime"])), 1, float(d["amount"]), 0, 0))
                n += 1
        for w in _signed_get("/sapi/v1/capital/withdraw/history", startTime=a, endTime=b) or []:
            if int(w.get("status", 0)) == 6:  # 6 = concluído
                when = w.get("completeTime") or w.get("applyTime")
                conn.execute(
                    """INSERT OR IGNORE INTO crypto_trades(id, symbol, base, quote, trade_id, time, is_buyer, qty, price,
                       quote_qty, commission, commission_asset) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (f"WD:{w['id']}", f"WD:{w['coin']}", w["coin"], "WITHDRAW", 0, str(when)[:19], 0,
                     float(w["amount"]), 0, 0, float(w.get("transactionFee") or 0), w["coin"]))
                n += 1
        a = b
    return n


def fetch_buy_with_brl(conn) -> int:
    """Compra direta de cripto com reais (cartão ou Pix, sem passar pelo spot)."""
    n = 0
    start = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    for code in (0, 1):  # 0 = comprou cripto com reais · 1 = vendeu cripto por reais
        res = _signed_get("/sapi/v1/fiat/payments", transactionType=code, beginTime=start,
                          endTime=int(time.time() * 1000), rows=500)
        for o in res.get("data") or []:
            if str(o.get("status", "")).lower() not in ("completed", "successful", "success"):
                continue
            fiat, crypto = o.get("fiatCurrency") or "BRL", o["cryptoCurrency"]
            src, got = float(o["sourceAmount"]), float(o["obtainAmount"])
            if code == 0:
                _swap(conn, f"PAY:{o['orderNo']}", int(o["createTime"]), fiat, src, crypto, got)
            else:
                _swap(conn, f"PAY:{o['orderNo']}", int(o["createTime"]), crypto, src, fiat, got)
            n += 1
    return n


def fetch_fiat(conn) -> int:
    """Depósitos e saques em reais (Pix/TED). Primeira vez: desde 2019; depois, os últimos 60 dias.
    Consulta "pesada" para a Binance (poucas por minuto): uma chamada por tipo, o período todo de uma vez.
    `amount` é o que de fato entrou (depósito) ou chegou na sua conta (saque, já sem a taxa)."""
    now = int(time.time() * 1000)
    last = conn.execute("SELECT MAX(time) FROM crypto_fiat").fetchone()[0]
    if last:
        start = int(datetime.fromisoformat(last).replace(tzinfo=timezone.utc).timestamp() * 1000) - 60 * DAY_MS
    else:
        start = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    n = 0
    for kind, code in (("deposito", 0), ("saque", 1)):
        page = 1
        while True:
            res = _signed_get("/sapi/v1/fiat/orders", transactionType=code, beginTime=start, endTime=now,
                              page=page, rows=500)
            rows = res.get("data") or []
            for o in rows:
                conn.execute(
                    """INSERT OR REPLACE INTO crypto_fiat(order_no, kind, time, amount, fee, currency, method, status)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (o["orderNo"], kind, _ts(int(o["createTime"])), float(o["amount"]),
                     float(o.get("totalFee") or 0), o.get("fiatCurrency"), o.get("method"), o.get("status")))
                n += 1
            if len(rows) < 500:
                break
            page += 1
    return n


def _day_ms(day: str) -> int:
    return int(datetime.fromisoformat(day[:10]).replace(tzinfo=timezone.utc).timestamp() * 1000)


def fetch_prices(conn, symbol: str, since_ms: int) -> None:
    """Fechamento diário de um par (público): o que falta antes do que já está guardado e depois dele."""
    lo, hi = conn.execute("SELECT MIN(day), MAX(day) FROM crypto_prices WHERE symbol=?", (symbol,)).fetchone()
    ranges = []
    if lo and since_ms < _day_ms(lo) - DAY_MS:
        ranges.append((since_ms, _day_ms(lo) - DAY_MS))        # buraco antes (ex.: só tinha os últimos 70 dias)
    ranges.append((max(since_ms, _day_ms(hi)) if hi else since_ms, None))
    for start, end in ranges:
        while True:
            q = {"symbol": symbol, "interval": "1d", "startTime": start, "limit": 1000}
            if end:
                q["endTime"] = end
            try:
                ks = _public("/api/v3/klines", **q)
            except requests.HTTPError:
                return  # par que não existe (ex.: moeda sem par com USDT)
            for k in ks:
                conn.execute("INSERT OR REPLACE INTO crypto_prices(symbol, day, close) VALUES (?,?,?)",
                             (symbol, _ts(k[0])[:10], float(k[4])))
            if len(ks) < 1000:
                break
            start = ks[-1][0] + DAY_MS


def backfill_history(conn) -> int:
    """Os últimos 30 dias da conta, dia a dia (foto diária da Binance), para o gráfico de patrimônio.
    Só preenche dias que ainda não têm posição da Binance; avalia cada moeda pelo fechamento daquele dia."""
    snaps = _signed_get("/sapi/v1/accountSnapshot", type="SPOT", limit=30).get("snapshotVos") or []
    have = {r[0] for r in conn.execute("SELECT DISTINCT snapshot FROM holdings WHERE source='binance'")}
    price = {(s, d): c for s, d, c in conn.execute("SELECT symbol, day, close FROM crypto_prices")}
    days = 0
    for s in snaps:
        day = _ts(s["updateTime"])[:10]
        usd_brl = price.get(("USDTBRL", day))
        if day in have or day >= date.today().isoformat() or not usd_brl:
            continue
        rows = []
        for bal in (s.get("data") or {}).get("balances", []):
            asset = bal["asset"][2:] if bal["asset"].startswith("LD") else bal["asset"]
            qty = float(bal["free"]) + float(bal["locked"])
            if asset == "BRL":
                value, pusd = qty, 1 / usd_brl
            else:
                pusd = 1.0 if asset in STABLES else price.get((f"{asset}USDT", day))
                if pusd is None:
                    continue
                value = qty * pusd * usd_brl
            if value >= 1:
                rows.append((day, "binance", asset, "CRYPTO", qty, pusd, value))
        conn.executemany("""INSERT OR IGNORE INTO holdings(snapshot, source, asset, asset_type, quantity, price_usd,
                            value_brl) VALUES (?,?,?,?,?,?,?)""", rows)
        days += bool(rows)
    return days


def sync_history(conn, assets) -> str:
    """Tudo o que alimenta preço médio, aportes, IR e variações. Cada parte falha sozinha, sem derrubar o saldo."""
    notes = []
    for label, fn in (("depósitos/saques em reais", fetch_fiat), ("conversões", fetch_convert),
                      ("compras com reais", fetch_buy_with_brl), ("entradas/saídas de cripto", fetch_transfers)):
        try:
            notes.append(f"{fn(conn)} {label}")
        except Exception:  # noqa: BLE001
            LOG.exception("Binance: %s", label)
            notes.append(f"{label}: falhou")
    try:
        notes.append(f"{fetch_trades(conn, assets)} operações")
    except Exception:  # noqa: BLE001
        LOG.exception("Binance: histórico de operações")
        notes.append("operações: falhou")
    try:
        first = conn.execute("SELECT MIN(time) FROM crypto_trades").fetchone()[0] or date.today().isoformat()
        first_ms = int(datetime.fromisoformat(first[:10]).replace(tzinfo=timezone.utc).timestamp() * 1000)
        fetch_prices(conn, "USDTBRL", first_ms - 7 * DAY_MS)           # converter operações em USDT para reais
        # trocas entre duas criptos (BTC → BNB): vale pelo preço em dólar do que saiu, naquele dia
        for (q,) in conn.execute("SELECT DISTINCT quote FROM crypto_trades WHERE quote NOT IN "
                                 "('BRL','USDT','USDC','FDUSD','BUSD','DEPOSIT','WITHDRAW')").fetchall():
            fetch_prices(conn, f"{q}USDT", first_ms - 7 * DAY_MS)
        # cripto que entrou de fora: preço do dia da entrada (custo estimado)
        for (c, t0) in conn.execute("SELECT base, MIN(time) FROM crypto_trades WHERE quote='DEPOSIT' "
                                    "GROUP BY base").fetchall():
            if c not in STABLES:
                fetch_prices(conn, f"{c}USDT", int(datetime.fromisoformat(t0[:10]).replace(
                    tzinfo=timezone.utc).timestamp() * 1000) - 7 * DAY_MS)
        # moedas de hoje: desde a primeira operação de cada uma (resultado em qualquer período) ou 70 dias
        recent = int(time.time() * 1000) - 70 * DAY_MS
        firsts = dict(conn.execute("SELECT base, MIN(time) FROM crypto_trades GROUP BY base").fetchall())
        for a in assets:
            if a not in STABLES and a != "BRL":
                since = min(recent, _day_ms(firsts[a]) - 7 * DAY_MS) if firsts.get(a) else recent
                fetch_prices(conn, f"{a}USDT", since)
        notes.append(f"{backfill_history(conn)} dias de histórico preenchidos")
    except Exception:  # noqa: BLE001
        LOG.exception("Binance: preços diários e histórico")
        notes.append("histórico: falhou")
    return " · ".join(notes)


def sync(conn) -> str:
    if not (config.BINANCE_API_KEY and config.BINANCE_API_SECRET):
        raise RuntimeError("Binance não configurada (.env: BINANCE_API_KEY, BINANCE_API_SECRET)")
    usd_brl = _price("USDTBRL")
    snap = date.today().isoformat()
    total_brl = 0.0
    held = balances()
    for asset, qty in held.items():
        if asset == "BRL":
            price_usd, value_brl = 1 / usd_brl, qty
        else:
            price_usd = 1.0 if asset in STABLES else _price(f"{asset}USDT")
            if price_usd is None:
                continue
            value_brl = qty * price_usd * usd_brl
        if value_brl < 1:  # poeira
            continue
        conn.execute(
            """INSERT OR REPLACE INTO holdings(snapshot, source, asset, asset_type, quantity, price_usd, value_brl)
               VALUES (?,?,?,?,?,?,?)""",
            (snap, "binance", asset, "CRYPTO", qty, price_usd, value_brl),
        )
        total_brl += value_brl
    msg = f"total R$ {total_brl:,.2f} (USDT/BRL {usd_brl:.2f}) · " + sync_history(conn, list(held))
    log_sync(conn, "binance", True, msg)
    return msg
