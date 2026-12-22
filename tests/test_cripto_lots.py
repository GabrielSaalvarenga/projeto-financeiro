"""Compra a compra: cada compra que ainda resta, com resultado em real e em dólar. Sem rede."""
from financas import cripto


def tr(time, symbol, base, quote, buyer, qty, price, fee=0.0, fee_asset=None, tid=[0]):
    tid[0] += 1
    return {"time": time, "symbol": symbol, "base": base, "quote": quote, "is_buyer": int(buyer), "qty": qty,
            "price": price, "quote_qty": qty * price, "commission": fee, "commission_asset": fee_asset,
            "trade_id": tid[0]}


RATES = cripto.Rates({"2026-01-01": 5.0, "2026-06-01": 5.5})


def usd_price(asset, day):
    return {"USDT": 1.0, "BNB": 600.0}.get(asset)


def test_each_purchase_alone_in_real_and_dollar():
    trades = [
        tr("2026-12-03 10:00:19", "USDTBRL", "USDT", "BRL", 1, 200.0, 5.0),        # converteu R$ 1.000 a 5,00
        tr("2026-12-03 10:00:40", "BTCUSDT", "BTC", "USDT", 1, 0.002, 50000.0, 0.00001, "BTC"),
        tr("2026-12-03 10:00:40", "BTCUSDT", "BTC", "USDT", 1, 0.002, 50000.0),    # mesma ordem, outra parte
        tr("2026-03-01 10:00:00", "BTCUSDT", "BTC", "USDT", 1, 0.001, 80000.0),
    ]
    trades.sort(key=lambda t: t["time"])
    lots = cripto.lots(trades, RATES, usd_price, "BTC")
    assert [lt.when[:10] for lt in lots] == ["2026-12-03", "2026-03-01"]   # mais recente primeiro
    new, old = lots
    assert abs(new.qty - 0.00399) < 1e-12 and new.cost_usd == 200.0
    assert new.fx == 5.0 and new.cost_brl == 1000.0                        # o dólar que você pagou
    assert old.fx == 5.0 and old.cost_brl == 400.0                         # sem conversão sua: o do dia
    r = new.result(price_usd=60000.0, fx_now=5.5)
    assert abs(r["gain_usd"] - (0.00399 * 60000 - 200)) < 1e-9
    assert abs(r["gain_brl"] - (0.00399 * 60000 * 5.5 - 1000)) < 1e-9
    r_old = old.result(price_usd=60000.0, fx_now=5.5)
    assert r_old["gain_usd"] < 0 and r_old["pct_usd"] == -25.0              # pagou 80 mil, vale 60 mil


def test_sales_consume_oldest_first_and_sold_out_purchases_disappear():
    trades = [
        tr("2026-01-10 10:00:00", "ETHUSDT", "ETH", "USDT", 1, 1.0, 2000.0),
        tr("2026-02-10 10:00:00", "ETHUSDT", "ETH", "USDT", 1, 1.0, 3000.0),
        tr("2026-03-10 10:00:00", "ETHUSDT", "ETH", "USDT", 0, 1.5, 3500.0),   # vende 1,5
    ]
    lots = cripto.lots(trades, RATES, usd_price, "ETH")
    assert len(lots) == 1 and lots[0].when.startswith("2026-02-10")
    assert abs(lots[0].left - 0.5) < 1e-12 and abs(lots[0].share - 0.5) < 1e-12
    r = lots[0].result(price_usd=4000.0, fx_now=5.0)
    assert abs(r["cost_usd"] - 1500.0) < 1e-9 and abs(r["gain_usd"] - 500.0) < 1e-9


def test_sale_of_coins_from_outside_does_not_eat_later_purchases():
    trades = [
        tr("2026-01-10 10:00:00", "BTCUSDT", "BTC", "USDT", 0, 0.01, 90000.0),  # vendeu BTC que entrou por fora
        tr("2026-02-10 10:00:00", "BTCUSDT", "BTC", "USDT", 1, 0.002, 70000.0),
    ]
    lots = cripto.lots(trades, RATES, usd_price, "BTC", balance=0.002)
    assert len(lots) == 1 and abs(lots[0].left - 0.002) < 1e-12


def test_balance_below_history_takes_from_oldest():
    trades = [tr("2026-01-10 10:00:00", "SOLUSDT", "SOL", "USDT", 1, 2.0, 100.0),
              tr("2026-02-10 10:00:00", "SOLUSDT", "SOL", "USDT", 1, 2.0, 150.0)]
    lots = cripto.lots(trades, RATES, usd_price, "SOL", balance=3.0)            # 1 SOL saiu por fora
    assert [round(lt.left, 9) for lt in lots] == [2.0, 1.0]


def test_brl_and_crypto_paid_purchases_and_stables_ignored():
    trades = [tr("2026-07-01 10:00:00", "BTCBRL", "BTC", "BRL", 1, 0.001, 300000.0),
              tr("2026-07-02 10:00:00", "SOLBNB", "SOL", "BNB", 1, 1.0, 0.25)]
    btc = cripto.lots(trades, RATES, usd_price, "BTC")[0]
    assert btc.cost_brl == 300.0 and abs(btc.cost_usd - 300.0 / 5.5) < 1e-9
    sol = cripto.lots(trades, RATES, usd_price, "SOL")[0]
    assert sol.paid_with == "BNB" and sol.cost_usd == 150.0 and sol.cost_brl == 150.0 * 5.5
    assert cripto.lots(trades, RATES, usd_price, "USDT") == []
