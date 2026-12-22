"""Resultado no período escolhido: títulos, fundos, cripto e os dias do calendário. Sem rede."""
from datetime import date

import pytest

from financas import cripto, periodo
from financas import rendafixa as rf
from financas.fundos import Flow

TODAY = date(2026, 11, 21)


class NoIdx:
    ok = False


def pre_title(**kw):
    base = dict(name="CDB X", source="xp", kind="CDB", is_fund=False, issuer=None, index="PRE", pct=100.0,
                spread=12.0, applied=1000.0, start=date(2025, 11, 21), due=date(2028, 1, 1), grace=None,
                exempt=False, market=False, pays_from=None, gross_now=1120.0, iof_now=0.0, ir_now=0.0,
                net_now=1100.0, ref=TODAY, rate_12m=None)
    base.update(kw)
    return rf.Title(**base)


def test_presets():
    first = date(2021, 8, 19)
    assert periodo.preset_range("1m", TODAY, first) == (date(2026, 10, 21), TODAY)
    assert periodo.preset_range("3m", TODAY, first) == (date(2026, 8, 21), TODAY)
    assert periodo.preset_range("1 ano", TODAY, first) == (date(2025, 11, 21), TODAY)
    assert periodo.preset_range("6m", TODAY, first) == (date(2026, 5, 21), TODAY)
    assert periodo.preset_range("YTD", TODAY, first) == (date(2026, 1, 1), TODAY)
    assert periodo.preset_range("Desde o início", TODAY, first) == (first, TODAY)
    assert periodo.preset_range("Personalizado", TODAY, first, (date(2026, 2, 28), date(2026, 2, 5))) == \
        (date(2026, 2, 5), date(2026, 2, 28))
    assert periodo.months_back(date(2026, 3, 31), 1) == date(2026, 2, 28)


def test_calendar_months_for_spending():
    """Gastos e Entradas: Mês atual é o mês (dia 1 até hoje), 3m é o mês atual + os 2 anteriores inteiros."""
    first, today = date(2021, 8, 19), date(2026, 12, 6)
    cr = periodo.calendar_range
    assert cr("Mês atual", today, first) == (date(2026, 12, 1), today)
    assert cr("Mês passado", today, first) == (date(2026, 11, 1), date(2026, 11, 30))
    assert cr("3m", today, first) == (date(2026, 10, 1), today)
    assert cr("6m", today, first) == (date(2026, 7, 1), today)
    assert cr("1 ano", today, first) == (date(2026, 1, 1), today)
    assert cr("3m", date(2026, 2, 10), first) == (date(2025, 12, 1), date(2026, 2, 10))
    assert cr("Mês passado", date(2026, 1, 15), first) == (date(2025, 12, 1), date(2025, 12, 31))
    assert cr("YTD", today, first) == (date(2026, 1, 1), today)
    assert cr("Mês atual", today, date(2026, 12, 3)) == (date(2026, 12, 3), today)  # não começa antes dos dados


def test_previous_blocks_compare_the_same_days():
    pb = periodo.previous_blocks
    # Mês atual em 06/12: dias 1 a 6 dos meses anteriores
    assert pb(date(2026, 12, 1), date(2026, 12, 6), 1, 1) == (date(2026, 11, 1), date(2026, 11, 6))
    assert pb(date(2026, 12, 1), date(2026, 12, 6), 1, 3) == (date(2026, 9, 1), date(2026, 9, 6))
    # mês fechado: o anterior também inteiro
    assert pb(date(2026, 11, 1), date(2026, 11, 30), 1, 1) == (date(2026, 10, 1), date(2026, 10, 31))
    assert pb(date(2026, 3, 1), date(2026, 3, 31), 1, 1) == (date(2026, 2, 1), date(2026, 2, 28))
    # 3m em 06/12 (out–dez até o dia 6): jul–set até o dia 6
    assert pb(date(2026, 10, 1), date(2026, 12, 6), 3, 1) == (date(2026, 7, 1), date(2026, 9, 6))
    # dia 30 de março: fevereiro vai até o último dia dele
    assert pb(date(2026, 3, 1), date(2026, 3, 30), 1, 1) == (date(2026, 2, 1), date(2026, 2, 28))


def test_title_value_hits_both_ends_and_whole_period_is_the_gain():
    t = pre_title()
    assert periodo.title_value(t, NoIdx(), date(2025, 11, 20)) == 0
    assert periodo.title_value(t, NoIdx(), t.start) == pytest.approx(1000)
    assert periodo.title_value(t, NoIdx(), TODAY) == pytest.approx(1120)
    mid = periodo.title_value(t, NoIdx(), date(2026, 5, 21))
    assert 1000 < mid < 1120
    whole = periodo.title_period(t, NoIdx(), date(2025, 1, 1), TODAY)
    assert whole.gain == pytest.approx(120) and whole.inflow == 1000
    a = periodo.title_period(t, NoIdx(), date(2025, 1, 1), date(2026, 5, 21))
    b = periodo.title_period(t, NoIdx(), date(2026, 5, 22), TODAY)
    assert a.gain + b.gain == pytest.approx(120)          # os pedaços somam o todo
    assert periodo.title_period(t, NoIdx(), date(2025, 1, 1), date(2025, 6, 1)) is None   # comprado depois


def test_fund_period_counts_flows_inside_the_window():
    flows = [Flow(date(2026, 1, 5), 1000.0), Flow(date(2026, 6, 1), 500.0), Flow(date(2026, 9, 1), -300.0)]
    whole = periodo.fund_period(flows, 1300.0, TODAY, 8.0, date(2025, 1, 1), TODAY)
    assert whole.gain == pytest.approx(1300 + 300 - 1500)
    part = periodo.fund_period(flows, 1300.0, TODAY, 8.0, date(2026, 7, 1), TODAY)
    assert part.inflow == 0 and part.outflow == 300
    assert part.gain == pytest.approx(1300 - part.start_value + 300)


def T(time, base, quote, buyer, qty, quote_qty):
    return {"time": time, "base": base, "quote": quote, "is_buyer": buyer, "qty": qty, "quote_qty": quote_qty,
            "commission": 0, "commission_asset": None}


def test_coin_period_in_reais_and_dollars_from_daily_closes():
    rates = cripto.Rates({"2026-01-01": 5.0})
    trades = [T("2026-01-02 10:00:00", "BTC", "USDT", 1, 0.01, 1000)]   # US$ 100 mil o BTC
    closes = {("BTCUSDT", "2026-01-31"): 110_000.0, ("BTCUSDT", "2026-02-28"): 99_000.0,
              ("USDTBRL", "2026-01-31"): 5.0, ("USDTBRL", "2026-02-28"): 5.5}
    marks = {"2026-01-31": {}, "2026-02-28": {}}
    cripto.ledger(trades, rates, marks=marks)
    coin = {"asset": "BTC"}
    r = periodo.coin_period(coin, marks, closes, date(2026, 2, 1), date(2026, 2, 28), TODAY)
    assert r.gain_usd == pytest.approx(990 - 1100)                     # o preço caiu em dólar
    assert r.gain == pytest.approx(990 * 5.5 - 1100 * 5.0)            # e subiu em real (dólar subiu)
    r0 = periodo.coin_period(coin, marks, closes, date(2026, 1, 1), date(2026, 1, 31), TODAY)
    assert r0.inflow == pytest.approx(5000) and r0.gain == pytest.approx(500)


def test_sale_without_recorded_purchase_stays_out_of_the_period():
    rates = cripto.Rates({"2026-01-01": 5.0})
    trades = [T("2026-01-02 10:00:00", "BTC", "USDT", 1, 0.01, 1000),
              T("2026-02-10 10:00:00", "BTC", "USDT", 0, 0.02, 1800)]  # vendeu o dobro do que o histórico mostra
    closes = {("BTCUSDT", "2026-02-01"): 100_000.0, ("USDTBRL", "2026-02-01"): 5.0, ("USDTBRL", "2026-02-28"): 5.0}
    marks = {"2026-02-01": {}, "2026-02-28": {}}
    cripto.ledger(trades, rates, marks=marks)
    r = periodo.coin_period({"asset": "BTC"}, marks, closes, date(2026, 2, 2), date(2026, 2, 28), TODAY)
    assert r.gain_usd == pytest.approx(900 - 1000)   # só a parte que o histórico tinha: vendida a 90 mil


def test_calendar_marks_buys_and_sells():
    ev = {}
    periodo.crypto_events(ev, [T("2026-02-05 10:00:00", "BTC", "USDT", 0, 0.01, 600),
                               T("2026-02-08 10:00:00", "SOL", "BTC", 1, 2.0, 0.003),
                               T("2026-02-09 10:00:00", "BTC", "DEPOSIT", 1, 0.1, 0)], lambda v: f"US$ {v:.0f}")
    assert ev[date(2026, 2, 5)] == {"buy": [], "sell": ["Venda de BTC (US$ 600)"]}
    assert ev[date(2026, 2, 8)]["buy"] == ["Compra de SOL"] and ev[date(2026, 2, 8)]["sell"] == ["Venda de BTC"]
    assert date(2026, 2, 9) not in ev    # transferência não é compra
