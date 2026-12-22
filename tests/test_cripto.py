"""Binance: preço médio, lucro, imposto por mês e variações. Sem rede: operações falsas."""
from datetime import date

import pytest

from financas import cripto

RATES = cripto.Rates({"2025-01-01": 6.0, "2025-02-01": 5.0, "2025-03-01": 5.5})


def T(time, base, quote, buyer, qty, quote_qty, fee=0.0, fee_asset=None):
    return {"time": time, "base": base, "quote": quote, "is_buyer": buyer, "qty": qty, "quote_qty": quote_qty,
            "commission": fee, "commission_asset": fee_asset}


def test_weighted_average_cost_in_reais_and_dollars():
    trades = [T("2025-01-10 10:00:00", "BTC", "BRL", 1, 0.01, 3000),        # R$ 300 mil por BTC
              T("2025-02-10 10:00:00", "BTC", "USDT", 1, 0.01, 1000),       # US$ 100 mil, USDT a R$ 5
              T("2025-03-10 10:00:00", "BTC", "BRL", 0, 0.01, 4000)]        # vende metade por R$ 4.000
    pos, sales, _, _ = cripto.ledger(trades, RATES)
    btc = pos["BTC"]
    assert btc.qty == pytest.approx(0.01)
    assert btc.avg_brl == pytest.approx(400_000)          # (3000 + 5000) / 0,02, e a venda não muda o médio
    assert btc.realized_brl == pytest.approx(4000 - 4000)
    assert pos["USDT"].uncovered == pytest.approx(1000)   # USDT gasto sem compra registrada: custo desconhecido
    assert [s.asset for s in sales] == ["USDT", "BTC"]   # comprar BTC com USDT é venda de USDT


def test_fee_in_base_reduces_quantity_and_bnb_fee_leaves_bnb():
    trades = [T("2025-01-01 00:00:00", "BNB", "BRL", 1, 1.0, 3000),
              T("2025-01-02 00:00:00", "SOL", "BRL", 1, 2.0, 1000, 0.01, "SOL"),
              T("2025-01-03 00:00:00", "ETH", "BRL", 1, 0.1, 1500, 0.1, "BNB")]
    pos, _, _, _ = cripto.ledger(trades, RATES)
    assert pos["SOL"].qty == pytest.approx(1.99)
    assert pos["BNB"].qty == pytest.approx(0.9) and pos["BNB"].cost_brl == pytest.approx(2700)
    assert pos["ETH"].fees_brl == pytest.approx(300)


def test_crypto_for_crypto_uses_dollar_price_of_the_day():
    price = lambda a, d: {"BTC": 100_000.0}.get(a)  # noqa: E731
    trades = [T("2025-01-01 00:00:00", "BTC", "BRL", 1, 0.01, 6000),
              T("2025-02-01 00:00:00", "BNB", "BTC", 1, 2.0, 0.01)]   # troca 0,01 BTC (US$ 1.000) por 2 BNB
    pos, sales, _, unpriced = cripto.ledger(trades, RATES, price)
    assert not unpriced
    assert pos["BNB"].cost_brl == pytest.approx(1000 * 5.0)
    assert sales[0].asset == "BTC" and sales[0].gain_brl == pytest.approx(5000 - 6000)


def test_deposit_from_outside_uses_price_of_the_day_and_withdrawal_is_not_a_sale():
    price = lambda a, d: 20.0 if a == "RVN" else None  # noqa: E731
    trades = [T("2025-01-01 00:00:00", "RVN", "DEPOSIT", 1, 10, 0),
              T("2025-02-01 00:00:00", "RVN", "WITHDRAW", 0, 4, 0)]
    pos, sales, _, _ = cripto.ledger(trades, RATES, price)
    assert pos["RVN"].estimated_qty == 10 and pos["RVN"].qty == pytest.approx(6)
    assert pos["RVN"].cost_brl == pytest.approx(6 * 20 * 6.0) and not sales


def test_monthly_sales_flag_over_35k_and_year_end_snapshot():
    trades = [T("2024-12-01 00:00:00", "BTC", "BRL", 1, 1.0, 300_000),
              T("2025-01-05 00:00:00", "BTC", "BRL", 0, 0.1, 40_000),
              T("2025-01-20 00:00:00", "BTC", "BRL", 0, 0.01, 4_000),
              T("2025-02-05 00:00:00", "BTC", "BRL", 0, 0.01, 4_000)]
    pos, sales, year_end, _ = cripto.ledger(trades, RATES)
    months = {m["month"]: m for m in cripto.monthly_sales(sales)}
    assert months["2025-01"]["over"] and months["2025-01"]["proceeds"] == 44_000
    assert months["2025-01"]["gain"] == pytest.approx(44_000 - 33_000)
    assert not months["2025-02"]["over"]
    assert year_end[2024]["BTC"] == (1.0, 300_000)


def test_coins_compare_history_with_balance_and_price_changes():
    pos, _, _, _ = cripto.ledger([T("2025-01-01 00:00:00", "SOL", "BRL", 1, 2.0, 1000)], RATES)
    [c] = cripto.coins(pos, [{"asset": "SOL", "quantity": 3.0, "value_brl": 1800.0, "price_usd": 100.0}])
    assert c["missing_qty"] == pytest.approx(1.0)       # 1 SOL sem custo conhecido
    assert c["cost_brl"] == pytest.approx(1000) and c["gain_brl"] == pytest.approx(1200 - 1000)
    closes = {("SOLUSDT", "2026-11-19"): 110.0, ("SOLUSDT", "2026-11-13"): 80.0}
    ch = cripto.changes("SOL", 100.0, closes, date(2026, 11, 20))
    assert ch[1] == pytest.approx(-9.0909, abs=1e-3) and ch[7] == pytest.approx(25.0) and 30 not in ch
    hist = {"2026-11-19": 1000.0, "2026-11-20": 900.0}
    assert cripto.total_changes(hist, date(2026, 11, 22))[1] == (pytest.approx(-100.0), pytest.approx(-10.0))


def test_average_restarts_after_selling_everything():
    trades = [T("2025-01-01 00:00:00", "BTC", "BRL", 1, 0.01, 6000),
              T("2025-02-01 00:00:00", "BTC", "BRL", 0, 0.01, 7000),     # zerou
              T("2025-03-01 00:00:00", "BTC", "BRL", 1, 0.01, 3000)]     # voltou a comprar
    pos, _, _, _ = cripto.ledger(trades, RATES)
    assert pos["BTC"].avg_brl == pytest.approx(300_000) and pos["BTC"].since == "2025-03-01"


def test_reconcile_picks_the_explanation_that_matches_todays_balance():
    # vendeu 1 ETH sem compra antes e depois comprou 1,05: o saldo real é 0,05 (a venda veio antes da compra)
    trades = [T("2025-01-01 00:00:00", "ETH", "BRL", 0, 1.0, 10_000),
              T("2025-02-01 00:00:00", "ETH", "BRL", 1, 1.05, 10_500),
              T("2025-03-01 00:00:00", "ETH", "BRL", 1, 1.0, 20_000)]
    pos, _, _, _ = cripto.reconcile(trades, RATES, None, {"ETH": 1.05})
    assert pos["ETH"].qty == pytest.approx(1.05)
    assert pos["ETH"].avg_brl == pytest.approx((500 + 20_000) / 1.05)   # a compra que tapou o buraco não entra
    # mesma sequência, mas o saldo real é 2,05: a cripto tinha entrado por fora antes da venda
    pos, _, _, _ = cripto.reconcile(trades, RATES, None, {"ETH": 2.05})
    assert pos["ETH"].qty == pytest.approx(2.05)


def test_result_in_reais_and_dollars_with_exchange_rate():
    # comprou 0,01 BTC por US$ 1.000 com dólar a R$ 5 (R$ 5.000); hoje US$ 90.000/BTC e dólar a R$ 6
    pos, _, _, _ = cripto.ledger([T("2025-02-10 00:00:00", "BTC", "USDT", 1, 0.01, 1000)], RATES)
    [c] = cripto.coins(pos, [{"asset": "BTC", "quantity": 0.01, "value_brl": 5400.0, "price_usd": 90_000.0}])
    assert c["gain_usd"] == pytest.approx(-100.0) and c["gain_usd_pct"] == pytest.approx(-10.0)  # perde em dólar
    assert c["gain_brl"] == pytest.approx(400.0)                                                  # ganha em real
    assert c["fx_buy"] == pytest.approx(5.0) and c["fx_now"] == pytest.approx(6.0)


@pytest.mark.parametrize("price,avg,level,pct", [(100, 100, None, None), (110, 100, None, None),
                                                   (95, 100, "compra", 5.0), (90, 100, "ideal", 10.0),
                                                   (62_356.0, 70_000.0, "ideal", 10.92)])
def test_buy_moment_rule(price, avg, level, pct):
    m = cripto.buy_moment(price, avg)
    assert (m or {}).get("level") == level
    if m:
        assert m["below_pct"] == pytest.approx(pct, abs=0.01)
        assert ("ideal" in m["text"]) == (level == "ideal")
    if level == "ideal":
        assert "10,9% menor" in cripto.buy_moment(62_356.0, 70_000.0)["text"]
