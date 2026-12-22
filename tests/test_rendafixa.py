"""Renda fixa título a título: dias úteis, impostos e projeções. Sem rede: índices falsos."""
import json
from datetime import date

import pytest

from financas import rendafixa as rf

CDB = {"name": "CDB - BANCO X", "type": "FIXED_INCOME", "subtype": "CDB", "fixedAnnualRate": 14.8,
       "amountOriginal": 1000, "amount": 1042.504, "taxes": 9.56, "taxes2": 0, "balance": 1032.944,
       "purchaseDate": "2026-08-03T03:00:00.000Z", "dueDate": "2032-08-02T03:00:00.000Z",
       "gracePeriodDate": "2032-08-02T03:00:00.000Z", "date": "2026-11-20T00:00:00.000Z"}


def fake_market(cdi_pct_day=0.05, today=date(2026, 11, 20)):
    days = rf.bday_list(date(2026, 1, 1), today)
    return rf.Indices({"cdi": {d.isoformat(): cdi_pct_day for d in days}, "cdi_hoje": 13.65,
                       "ipca": {"2026-%02d" % m: 0.4 for m in range(1, 11)},
                       "focus": {"data": "2026-11-13", "IPCA": {"2026": 5.0, "2027": 4.5}, "Selic": {"2027": 12.0}}},
                      today=today)


def test_business_days_include_national_holidays():
    assert rf.bdays(date(2026, 11, 16), date(2026, 11, 23)) == 4   # 20/11 é feriado nacional
    assert rf.bdays(date(2026, 12, 24), date(2026, 12, 28)) == 1   # Natal


def test_prefixed_matches_the_broker_to_the_cent():
    t = rf.from_raw(CDB, "xp")
    assert t.index == "PRE" and t.rate_text == "Prefixado 14,80% a.a."
    gross = t.applied * rf.growth(t, rf.Indices(None), t.start, t.ref)
    assert gross == pytest.approx(CDB["amount"], abs=0.01)
    iof, ir = rf.taxes(t.applied, gross, t.start, t.ref, t.exempt)
    assert iof == 0 and ir == pytest.approx(CDB["taxes"], abs=0.01)   # 22,5% até 180 dias


@pytest.mark.parametrize("days,rate", [(1, 22.5), (180, 22.5), (181, 20.0), (360, 20.0), (361, 17.5),
                                       (720, 17.5), (721, 15.0)])
def test_income_tax_table(days, rate):
    assert rf.ir_rate(days) == rate


def test_iof_only_in_first_29_days_and_exempt_titles():
    assert rf.iof_rate(1) == 96 and rf.iof_rate(29) == 3 and rf.iof_rate(30) == 0
    iof, ir = rf.taxes(1000, 1100, date(2026, 1, 1), date(2026, 1, 11), exempt=True)
    assert iof == pytest.approx(66.0) and ir == 0


def test_value_at_future_date_and_capped_at_maturity():
    t = rf.from_raw(CDB, "xp")
    idx = fake_market()
    one_year = rf.value_at(t, idx, date(2027, 11, 22))
    assert t.net_now < one_year["net"] < one_year["gross"]
    assert one_year["ir"] == pytest.approx((one_year["gross"] - 1000) * 0.175)   # 476 dias: 17,5%
    end = rf.value_at(t, idx, date(2099, 1, 1))
    assert end["capped"] and end["when"] == date(2032, 8, 2)
    assert end["ir"] == pytest.approx((end["gross"] - 1000) * 0.15)
    assert end["real"] < end["net"]   # em dinheiro de hoje, descontada a inflação prevista


def test_indexed_title_needs_market_data():
    raw = dict(CDB, rateType="CDI", rate=110, fixedAnnualRate=None)
    t = rf.from_raw(raw, "xp")
    assert t.index == "CDI" and t.rate_text == "110% do CDI"
    assert rf.value_at(t, rf.Indices(None), date(2027, 1, 1)) is None
    assert rf.value_at(t, fake_market(), date(2027, 1, 1))["net"] > t.net_now


def test_summary_compares_with_cdi_of_the_period():
    s = rf.summary(rf.from_raw(CDB, "xp"), fake_market())
    assert s["gain_net"] == pytest.approx(32.944)
    assert s["annual_pct"] == pytest.approx(14.8, abs=0.01)
    assert s["pct_of_cdi"] > 100 and "ahead_pct_of_cdi" in s


def test_treasury_is_market_priced_and_renda_plus_projects_to_installments():
    raw = {"name": "Tesouro Renda+ Aposentadoria Extra 2065", "type": "FIXED_INCOME", "subtype": "TREASURY",
           "rateType": "IPCA", "fixedAnnualRate": 7.0, "amountOriginal": 300, "amount": 250, "balance": 250,
           "purchaseDate": "2026-01-23", "dueDate": "2084-12-15", "date": "2026-11-20"}
    t = rf.from_raw(raw, "inter")
    assert t.market and t.pays_from == date(2065, 1, 15)
    idx = fake_market()
    assert rf.curve_now(t, idx)["gross"] > 300   # pela curva rendeu, a mercado está abaixo do aplicado
    assert rf.value_at(t, idx, date(2099, 1, 1))["when"] == date(2065, 1, 15)


def test_titles_skip_rows_without_record_or_balance():
    rows = [{"source": "binance", "raw": float("nan")}, {"source": "xp", "raw": None},
            {"source": "xp", "raw": json.dumps(dict(CDB, balance=0))}, {"source": "xp", "raw": json.dumps(CDB)}]
    ts = rf.titles(rows)
    assert len(ts) == 1 and ts[0].source == "xp"


def test_funds_have_no_curve():
    t = rf.from_raw({"name": "Fundo X", "type": "MUTUAL_FUND", "balance": 100, "lastTwelveMonthsRate": 9.0}, "xp")
    assert t.is_fund and not t.has_curve and rf.value_at(t, fake_market(), date(2027, 1, 1)) is None


def test_recent_curve_title_already_has_annual_rate():
    # CDB aplicado há poucos dias: o % ao ano já é a taxa contratada (para ordenar por rendimento)
    raw = dict(CDB, amountOriginal=2000, purchaseDate="2026-10-27", date="2026-11-20", fixedAnnualRate=15.15)
    t = rf.from_raw(raw, "xp")
    t.gross_now = 2000 * rf.growth(t, rf.Indices(None), t.start, t.ref)
    assert rf.summary(t, rf.Indices(None))["annual_pct"] == pytest.approx(15.15, abs=0.01)
