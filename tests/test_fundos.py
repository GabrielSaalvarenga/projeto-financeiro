"""Fundos: aplicado e rendimento a partir do extrato da corretora (nome do fundo cortado nas aplicações)."""
from datetime import date

import pytest

from financas import fundos

FUNDS = ["A1 CP High Grade FIF CIC RF CP RL", "BB Asset RF Ativa Plus LP FIC FIF RL", "Trend Ouro FIF Multi RL"]
ROWS = [
    (date(2025, 12, 26), -20000.0, "TED TER BCO 17 AGE 1 CTA 1 - TED APLICAÇÃO FUNDOS Drys"),   # fundo já resgatado
    (date(2026, 2, 10), 20357.5, "RESGATE Drys Shelter FIC FIF RF CP LP RL"),
    (date(2026, 6, 17), -8000.0, "TED TER BCO 1 AGE 1 CTA 2 - TED APLICAÇÃO FUNDOS B"),
    (date(2026, 6, 23), -3000.0, "TED TER BCO 752 AGE 1 CTA 3 - TED APLICAÇÃO FUNDOS T"),
    (date(2026, 7, 10), -4000.0, "TED TER BCO 341 AGE 1 CTA 4 - TED APLICAÇÃO FUNDOS"),        # nome cortado
    (date(2026, 9, 2), -7000.0, "TED TER BCO 341 AGE 1 CTA 4 - TED APLICAÇÃO FUNDOS"),
    (date(2026, 11, 13), -29.5, "IRRF S/RESGATE FUNDOS - A1 CP High Grade FIF CIC RF CP RL"),
    (date(2026, 11, 13), 3500.0, "RESGATE A1 CP High Grade FIF CIC RF CP RL"),
    (date(2026, 11, 14), 1000.0, "Cred Pontos Cashback - Resgate Pontos"),                     # não é fundo
]


def test_hints_and_full_names_are_matched_and_truncated_name_is_asked():
    by_fund, pending = fundos.classify(ROWS, FUNDS, {}, "XP")
    assert [f.amount for f in by_fund[FUNDS[1]]] == [8000.0]
    assert [f.amount for f in by_fund[FUNDS[2]]] == [3000.0]
    assert [(f.amount, f.ir) for f in by_fund[FUNDS[0]]] == [(-3500.0, 29.5)]   # só o resgate, com o IR
    assert len(pending) == 1 and pending[0].key == "XP:341" and pending[0].total == 11000
    assert pending[0].suggestion == FUNDS[0]   # o único fundo sem aplicação encontrada


def test_confirmed_link_is_remembered():
    by_fund, pending = fundos.classify(ROWS, FUNDS, {"XP:341": FUNDS[0]}, "XP")
    assert not pending
    assert [f.amount for f in by_fund[FUNDS[0]]] == [4000.0, 7000.0, -3500.0]
    by_fund, pending = fundos.classify(ROWS, FUNDS, {"XP:341": ""}, "XP")   # "não é de nenhum fundo"
    assert not pending and [f.amount for f in by_fund[FUNDS[0]]] == [-3500.0]


def test_performance_counts_redemptions_and_tax():
    flows = [fundos.Flow(date(2026, 7, 10), 4000), fundos.Flow(date(2026, 9, 2), 7000),
             fundos.Flow(date(2026, 11, 12), -3500, 29.5)]
    p = fundos.performance(flows, gross_now=7800.0, net_now=7760.0, ref=date(2026, 11, 18))
    assert p["applied"] == 11000 and p["redeemed_net"] == pytest.approx(3470.5)
    assert p["gain_gross"] == pytest.approx(300.0)            # 7800 + 3500 − 11000
    assert p["gain_net"] == pytest.approx(230.5)             # 7760 + 3.470,50 − 11000
    assert 0 < p["annual_pct"] < 20 and not p["incomplete"]


def test_performance_ignores_applications_after_quote_date_and_flags_missing_history():
    flows = [fundos.Flow(date(2026, 6, 1), 2000), fundos.Flow(date(2026, 11, 20), 1000)]
    p = fundos.performance(flows, 2100, 2080, ref=date(2026, 11, 18), history_start=date(2026, 5, 25))
    assert p["applied"] == 2000 and p["incomplete"]
    assert fundos.performance([], 200, 200, date(2026, 11, 18)) is None


def test_open_cost_like_the_broker_shows():
    # A1: aplicou 14.400, resgatou 3.500; a XP mostra "valor aplicado" 11.031,12 (o custo do que ficou)
    flows = [fundos.Flow(date(2026, 7, 10), 4000), fundos.Flow(date(2026, 8, 5), 3400),
             fundos.Flow(date(2026, 9, 2), 7000), fundos.Flow(date(2026, 11, 12), -3500, 29.5)]
    p = fundos.performance(flows, 11300.0, 11239.52, date(2026, 11, 18), ir_now=60.48)
    assert p["cost_open"] == pytest.approx(11031.12, abs=0.1)
    assert p["gain_open_gross"] == pytest.approx(268.8, abs=0.1)
    assert p["cost_redeemed"] + p["cost_open"] == pytest.approx(14400)
    assert p["gain_realized_gross"] + p["gain_open_gross"] == pytest.approx(p["gain_gross"])
    # sem resgate: o aplicado é tudo; com prejuízo e sem IR, não dá para separar
    assert fundos.performance(flows[:2], 7600, 7580, date(2026, 11, 18), ir_now=20)["cost_open"] == 7400
    assert "cost_open" not in fundos.performance(flows, 10000, 10000, date(2026, 11, 18), ir_now=0)


# --- casar pelo valor: só pergunta quando mais de um fundo fecha a conta
GROSS = {FUNDS[1]: 8300.0, FUNDS[2]: 2800.0}          # BB (aplicou 8000) e Trend (aplicou 3000): já explicados
CLOSED_ROWS = [r for r in ROWS if "A1 CP" not in r[2]] + [
    (date(2026, 11, 26), 11300.0, "RESGATE A1 CP High Grade FIF CIC RF CP RL"),          # resgatou tudo
    (date(2026, 11, 26), -35.22, "IRRF S/RESGATE FUNDOS - A1 CP High Grade FIF CIC RF CP RL")]


def test_truncated_name_matched_to_fully_redeemed_fund_by_value():
    auto = []
    by_fund, pending = fundos.classify(CLOSED_ROWS, FUNDS[1:], {}, "XP", GROSS, auto)
    assert not pending                                   # não pergunta
    assert len(auto) == 1 and auto[0].fund == "A1 CP High Grade FIF CIC RF CP RL" and auto[0].closed
    assert auto[0].total == 11000 and auto[0].returned == 11300
    assert [f.amount for f in by_fund[FUNDS[1]]] == [8000.0]   # não foi parar no BB


def test_truncated_name_matched_to_current_fund_by_value():
    auto = []
    gross = {FUNDS[0]: 7800.0, **GROSS}                  # A1 ainda aberto: 7800 + 3500 resgatado ≈ 11000
    by_fund, pending = fundos.classify(ROWS, FUNDS, {}, "XP", gross, auto)
    assert not pending and auto[0].fund == FUNDS[0] and not auto[0].closed
    assert [f.amount for f in by_fund[FUNDS[0]]] == [4000.0, 7000.0, -3500.0]


def test_asks_when_two_funds_fit():
    auto = []
    gross = {FUNDS[0]: 7800.0, FUNDS[1]: 8000.0 + 11200.0, FUNDS[2]: 2800.0}   # BB também teria espaço
    by_fund, pending = fundos.classify(ROWS, FUNDS, {}, "XP", gross, auto)
    assert not auto and len(pending) == 1 and pending[0].suggestion in (FUNDS[0], FUNDS[1])


def test_asks_when_no_fund_fits_and_does_not_suggest_wrong_one():
    auto = []
    by_fund, pending = fundos.classify(ROWS, FUNDS, {}, "XP", {FUNDS[0]: 0.0, **GROSS}, auto)
    assert not auto and len(pending) == 1 and pending[0].suggestion is None


def test_confirmed_link_still_wins():
    auto = []
    by_fund, pending = fundos.classify(CLOSED_ROWS, FUNDS[1:], {"XP:341": FUNDS[1]}, "XP", GROSS, auto)
    assert not auto and not pending and [f.amount for f in by_fund[FUNDS[1]]] == [8000.0, 4000.0, 7000.0]


def test_confirmed_link_to_fund_redeemed_since_is_not_asked_again():
    by_fund, pending = fundos.classify(CLOSED_ROWS, FUNDS[1:], {"XP:341": FUNDS[0]}, "XP", GROSS, [])
    assert not pending and [f.amount for f in by_fund[FUNDS[1]]] == [8000.0]
    by_fund, pending = fundos.classify(CLOSED_ROWS, FUNDS[1:], {"XP:341": FUNDS[0]}, "XP")   # sem casar pelo valor
    assert not pending
