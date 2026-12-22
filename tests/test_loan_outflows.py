"""Saídas que podem virar empréstimo: Pix da conta e compra no cartão (parcelada vira uma linha com o total)."""
from datetime import date

import pandas as pd

from financas import analytics


def tx(id_, d, desc, amount, acc_type="BANK", acc="c1", n=None, tot=None, cat="Pix enviado", flow=True, product=None):
    return {"id": id_, "date": pd.Timestamp(d), "description": desc, "amount": amount, "account_type": acc_type,
            "account_id": acc, "installment_number": n, "total_installments": tot, "category": cat,
            "is_flow": flow, "product": product, "counterparty": None, "card_tail": "1234"}


def test_bank_and_card_outflows_with_installments_grouped():
    df = pd.DataFrame([
        tx("p1", "2026-11-10", "PIX ENVIADO JOAO", -500.0),
        tx("p2", "2026-11-11", "PAGAMENTO FATURA", -900.0, cat="Pagamento de fatura", flow=False),
        tx("in", "2026-11-12", "PIX RECEBIDO", 300.0),
        tx("k2", "2026-03-08", "LOJA X   SAO PAULO", -200.49, "CREDIT", "cc", 2, 6),
        tx("k3", "2026-04-07", "LOJA X SAO PAULO", -200.49, "CREDIT", "cc", 3, 6),
        tx("v1", "2026-05-01", "MERCADO", -80.0, "CREDIT", "cc"),
        tx("f1", "2026-05-02", "IOF ADICIONAL DB PF", -4.89, "CREDIT", "cc"),
        tx("f2", "2026-05-02", "seguro cartao ctp", -5.90, "CREDIT", "cc"),
        tx("old", "2026-01-01", "PIX ENVIADO MARIA", -200.0),
        tx("g1", "2026-09-08", "farmacia exemplo", -90.03, "CREDIT", "cc", 1, 3),
        tx("g2", "2026-10-08", "FARMACIA EXEMPLO", -90.03, "CREDIT", "cc", 2, 3),
        tx("g3", "2026-11-09", "FARMACIA EXEMPLO", -90.01, "CREDIT", "cc", 3, 3),
    ])
    items = analytics.loan_outflows(df, linked_ids=["old"])
    ids = [i["id"] for i in items]
    assert sorted(ids) == sorted(["p1", "v1", "k2", "g1"])  # sem fatura, entrada, encargos nem o que já está ligado
    g = next(i for i in items if i["id"] == "g1")         # parcela com centavos de diferença: a mesma compra
    assert abs(g["amount"] - (90.03 * 2 + 90.01)) < 1e-6 and g["parcels"] == [90.01, 90.03]
    k = next(i for i in items if i["id"] == "k2")
    assert k["kind"] == "cartao" and k["installments"] == 6
    assert abs(k["amount"] - 6 * 200.49) < 1e-6 and k["parcel"] == 200.49
    assert k["date"] == date(2026, 2, 8)                   # parcela 2 em março → compra em fevereiro


def test_purchase_already_linked_to_a_loan_leaves_the_list():
    df = pd.DataFrame([tx("k1", "2026-02-08", "LOJA X", -100.0, "CREDIT", "cc", 1, 3,
                          cat="Empréstimo concedido", product="Empréstimo a Ana")])
    assert analytics.loan_outflows(df) == []


def test_find_outflow_by_id_and_by_any_card_installment():
    import pandas as pd
    from financas import analytics
    df = pd.DataFrame([
        {"id": "pix1", "date": pd.Timestamp("2026-11-27"), "description": "Pix enviado - Fulano", "amount": -600.0,
         "account_type": "BANK", "installment_number": None, "total_installments": None},
        {"id": "p1", "date": pd.Timestamp("2026-10-05"), "description": "LOJA X", "amount": -100.0,
         "account_type": "CREDIT", "installment_number": 1, "total_installments": 3},
        {"id": "p2", "date": pd.Timestamp("2026-11-05"), "description": "LOJA X", "amount": -100.0,
         "account_type": "CREDIT", "installment_number": 2, "total_installments": 3},
    ])
    outs = [{"id": "pix1", "kind": "conta", "date": pd.Timestamp("2026-11-27").date(), "description": "Pix enviado - Fulano",
             "installments": 1},
            {"id": "p1", "kind": "cartao", "date": pd.Timestamp("2026-10-05").date(), "description": "LOJA X",
             "installments": 3}]
    assert analytics.find_outflow(outs, df, "pix1")["id"] == "pix1"
    assert analytics.find_outflow(outs, df, "p2")["id"] == "p1"  # 2ª parcela acha a compra
    assert analytics.find_outflow(outs, df, "nao-existe") is None
