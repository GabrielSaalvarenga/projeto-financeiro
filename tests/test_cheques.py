"""Cheques: receber, repassar misturando com dinheiro, depositar sem contar duas vezes, devolução e desfazer. Sem rede."""
import json
from datetime import date, timedelta

import pytest

from financas import analytics, categorias, cheques, correcoes, db, dinheiro, pessoas
from financas.categorize import all_categories, recategorize
from financas.connectors.pluggy import drop_replaced_pending
from financas.dinheiro import Blocked

TODAY = date.today()


def ago(n):
    return TODAY - timedelta(days=n)


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        c.execute("INSERT INTO accounts(id, source, institution, name, type) VALUES ('cc','pluggy','Banco','Conta','BANK')")
        yield c


def who(conn, name="Ciclano Exemplo"):
    return pessoas.add(conn, name)


def bank(conn, tx_id, amount, day, desc="DEPOSITO CHEQUE", status="POSTED"):
    conn.execute("INSERT INTO transactions(id, account_id, source, date, description, amount, raw) VALUES (?,'cc','pluggy',?,?,?,?)",
                 (tx_id, day.isoformat(), desc, amount, json.dumps({"status": status})))
    recategorize(conn)


def totals(conn):
    df = analytics.transactions(conn)
    return round(float(analytics.income(df)["amount"].sum()), 2), round(float(analytics.spending(df)["value"].sum()), 2)


def cheque(conn, amount=1000.0, name="Ciclano Exemplo", day=None, **kw):
    day = day or ago(10)
    return cheques.receive(conn, amount, day, who(conn, name), kw.pop("issued", day), **kw)


def test_mixed_payment_is_one_expense(conn):
    """O exemplo do dono: 1.000 + 750 em cheques e o resto em dinheiro, numa compra de 3.000."""
    a, b = cheque(conn), cheque(conn, 750.0, "Beltrano Modelo")
    seller = who(conn, "Fulano Teste")
    with pytest.raises(Blocked, match="em dinheiro"):
        cheques.pay(conn, [a, b], 3000.0, ago(2), "Moradia", seller)
    dinheiro.receive(conn, 1300.0, ago(5), seller)
    assert totals(conn) == (3050.0, 0.0) and cheques.summary(conn)["held"] == 1750.0
    tx = cheques.pay(conn, [a, b], 3000.0, ago(2), "Moradia", seller, "Moto")
    assert totals(conn) == (3050.0, 3000.0)
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount<0").fetchone()[0] == 1
    assert dinheiro.balance(conn)["total"] == 50.0 and cheques.summary(conn)["n_held"] == 0
    p = cheques.payment(conn, tx)
    assert p["cash"] == -1250.0 and {c["person"] for c in p["cheques"]} == {"Ciclano Exemplo", "Beltrano Modelo"}
    with pytest.raises(Blocked):  # o dinheiro recebido já foi usado nesse pagamento
        dinheiro.delete(conn, conn.execute("SELECT id FROM transactions WHERE account_id='dinheiro'").fetchone()[0])
    assert "apagado" in cheques.undo(conn, a)
    assert totals(conn) == (3050.0, 0.0) and dinheiro.balance(conn)["total"] == 1300.0
    assert cheques.summary(conn)["held"] == 1750.0


def test_change_goes_to_cash(conn):
    a = cheque(conn)
    tx = cheques.pay(conn, [a], 700.0, ago(2), "Mercado", who(conn, "Loja Modelo"))
    assert totals(conn) == (1000.0, 700.0) and dinheiro.balance(conn)["total"] == 300.0
    out = dinheiro.spend(conn, 300.0, ago(1), "Lazer")
    assert dinheiro.balance(conn)["total"] == 0
    with pytest.raises(Blocked, match="troco"):
        cheques.undo(conn, a)
    dinheiro.delete(conn, out)
    cheques.undo(conn, a)
    assert dinheiro.balance(conn)["total"] == 0 and dinheiro.balance(conn)["short"] == 0
    assert conn.execute("SELECT 1 FROM transactions WHERE id=?", (tx,)).fetchone() is None


def test_pay_rules(conn):
    p = who(conn, "Fulano Teste")
    only_deposit, ok = cheque(conn, can_pass=False), cheque(conn, 200.0)
    for ids, total, day, cat, person, msg in (
            ([only_deposit], 1000.0, ago(1), "Moradia", p, "não pode ser repassado"),
            ([ok], 200.0, ago(11), "Moradia", p, "a partir de"), ([ok], 200.0, TODAY + timedelta(days=1), "Moradia", p, "futuro"),
            ([ok], 200.0, ago(1), "Salário", p, "não serve"), ([ok], 200.0, ago(1), "Transferência interna", p, "Depositar"),
            ([ok], 200.0, ago(1), "Moradia", None, "para quem"), ([], 200.0, ago(1), "Moradia", p, "pelo menos um"),
            ([ok, ok], 400.0, ago(1), "Moradia", p, "pelo menos um"), ([ok], 0, ago(1), "Moradia", p, "maior que zero")):
        with pytest.raises(Blocked, match=msg):
            cheques.pay(conn, ids, total, day, cat, person)
    cheques.pay(conn, [ok], 200.0, ago(1), "Moradia", p)
    with pytest.raises(Blocked, match="não está mais guardado"):
        cheques.pay(conn, [ok], 200.0, ago(1), "Moradia", p)


def test_receive_rules(conn):
    a = cheque(conn, number="000123", bank="Banco X")
    with pytest.raises(Blocked, match="já está guardado"):
        cheque(conn, number="000123", bank="banco x")
    with pytest.raises(Blocked, match="número da conta"):
        cheque(conn, number="123456789012")
    with pytest.raises(Blocked, match="bom para"):
        cheque(conn, good_for=ago(30))
    with pytest.raises(Blocked, match="maior que zero"):
        cheque(conn, 0)
    cheque(conn, 5.0, issued=TODAY + timedelta(days=30))  # pré-datado: a emissão pode ser depois do recebimento
    cheques.delete(conn, a)
    assert totals(conn)[0] == 5.0


def test_deposit_does_not_count_twice(conn):
    a = cheque(conn)
    cheques.deposit(conn, [a], ago(5))
    assert cheques.candidates(conn, a) == [] and cheques.needs_link(cheques.get(conn, a)) == "deposito"
    bank(conn, "b1", 1000.0, ago(4))
    bank(conn, "b2", 999.0, ago(4))
    assert totals(conn)[0] == 2999.0
    assert [x["id"] for x in cheques.candidates(conn, a)] == ["b1"]
    cheques.link(conn, a, "b1")
    assert totals(conn)[0] == 1999.0 and not cheques.summary(conn)["to_link"]
    recategorize(conn)
    assert totals(conn)[0] == 1999.0
    with pytest.raises(correcoes.Blocked, match="Cheques"):
        correcoes.set_category(conn, "b1", "Outras entradas")
    with pytest.raises(correcoes.Blocked, match="Cheques"):
        correcoes.undo(conn, correcoes.history(conn)[0]["id"])
    cheques.undo(conn, a)
    assert totals(conn)[0] == 2999.0 and cheques.get(conn, a)["status"] == cheques.HELD


def test_one_credit_for_many_cheques(conn):
    a, b = cheque(conn), cheque(conn, 250.0, "Beltrano Modelo")
    cheques.deposit(conn, [a, b], ago(5))
    bank(conn, "b1", 1250.0, ago(4))
    hit, = cheques.candidates(conn, a)
    assert sorted(hit["cheques"]) == sorted([a, b])
    cheques.link(conn, a, "b1")
    assert totals(conn)[0] == 1250.0 and not cheques.summary(conn)["to_link"]
    cheques.undo(conn, a)  # solta o crédito dos dois: o outro volta a pedir ligação
    assert [c["id"] for c in cheques.summary(conn)["to_link"]] == [b]


def test_bounced_deposit_nets_to_zero(conn):
    a = cheque(conn)
    cheques.deposit(conn, [a], ago(6))
    bank(conn, "b1", 1000.0, ago(5))
    cheques.link(conn, a, "b1")
    cheques.bounce(conn, a, ago(4), "11")
    bank(conn, "b2", -1000.0, ago(4), "DEVOLUCAO CHEQUE")
    assert totals(conn) == (0.0, 1000.0)
    with pytest.raises(Blocked, match="ligue"):
        cheques.retry(conn, a, ago(3))
    assert [x["id"] for x in cheques.candidates(conn, a)] == ["b2"]
    cheques.link(conn, a, "b2")
    assert totals(conn) == (0.0, 0.0)
    cheques.retry(conn, a, ago(3))
    assert totals(conn) == (1000.0, 0.0) and cheques.summary(conn)["held"] == 1000.0
    cheques.undo(conn, a)
    c = cheques.get(conn, a)
    assert (c["status"], c["bank_tx_id"], c["return_tx_id"]) == (cheques.BOUNCED, "b1", "b2") and totals(conn) == (0.0, 0.0)
    cheques.undo(conn, a)
    c = cheques.get(conn, a)
    assert (c["status"], c["bank_tx_id"], c["return_tx_id"]) == (cheques.DEPOSITED, "b1", None) and totals(conn) == (1000.0, 1000.0)


def test_bounced_after_passing(conn):
    """O gasto diminui; pagar de novo por Pix completa o valor, sem contar em dobro."""
    a, b = cheque(conn), cheque(conn, 750.0, "Beltrano Modelo")
    seller = who(conn, "Fulano Teste")
    tx = cheques.pay(conn, [a, b], 1750.0, ago(5), "Moradia", seller)
    with pytest.raises(Blocked, match="a partir de"):
        cheques.bounce(conn, a, ago(6))
    cheques.bounce(conn, a, ago(3), "11")
    assert totals(conn) == (750.0, 750.0)
    assert [c["valid"] for c in cheques.payment(conn, tx)["cheques"]] == [False, True]
    with pytest.raises(Blocked, match="outro passo"):
        cheques.undo(conn, b)
    bank(conn, "pix", -1000.0, ago(2), "PIX ENVIADO")
    assert totals(conn) == (750.0, 1750.0)
    cheques.close(conn, a, ago(1), "acertou por Pix")
    assert cheques.summary(conn)["n_bounced"] == 0
    cheques.undo(conn, a)
    cheques.undo(conn, a)
    assert totals(conn) == (1750.0, 2750.0) and cheques.get(conn, a)["status"] == cheques.PASSED


def test_bounced_cheque_can_be_used_again(conn):
    a = cheque(conn)
    first = cheques.pay(conn, [a], 1000.0, ago(8), "Moradia", who(conn, "Fulano Teste"))
    cheques.bounce(conn, a, ago(6))
    cheques.retry(conn, a, ago(5))
    second = cheques.pay(conn, [a], 1000.0, ago(4), "Lazer", who(conn, "Outra Pessoa"))
    amount = dict(conn.execute("SELECT id, amount FROM transactions WHERE amount<=0").fetchall())
    assert amount == {first: 0.0, second: -1000.0} and totals(conn) == (1000.0, 1000.0)
    assert [e["kind"] for e in cheques.events(conn, a)] == ["recebido", "repassado", "devolvido", "voltou", "repassado"]
    assert not cheques.payment(conn, first)["cheques"][0]["valid"]
    with pytest.raises(Blocked, match="outros passos"):
        cheques.delete(conn, a)


def test_income_category_survives_the_bounce(conn):
    a = cheque(conn, category="Salário")
    tx = cheques.get(conn, a)["tx_id"]
    cheques.deposit(conn, [a], ago(5))
    cheques.no_bank(conn, a)
    cheques.bounce(conn, a, ago(4))
    recategorize(conn)
    assert conn.execute("SELECT category FROM transactions WHERE id=?", (tx,)).fetchone()[0] == "Cheque devolvido"
    with pytest.raises(correcoes.Blocked, match="Cheques"):
        correcoes.set_category(conn, tx, "Outras entradas")
    cheques.undo(conn, a)
    assert conn.execute("SELECT category FROM transactions WHERE id=?", (tx,)).fetchone()[0] == "Salário"
    with pytest.raises(correcoes.Blocked):
        correcoes.set_category(conn, tx, "Cheque devolvido")


@pytest.mark.parametrize("place,days", [(True, 30), (None, 30), (False, 60)])
def test_deadline(place, days):
    c = {"issued": "2026-07-31", "same_place": None if place is None else int(place)}
    end = date(2026, 7, 31) + timedelta(days=days)
    d = cheques.deadline(c, end)
    assert d["present_by"] == end and d["state"] == "soon" and d["void_on"] == (date(2027, 2, 28) if days == 30 else date(2027, 3, 29))
    assert cheques.deadline(c, end - timedelta(days=8))["state"] == "ok"
    assert cheques.deadline(c, end + timedelta(days=1))["state"] == "late"
    assert cheques.deadline(c, d["void_on"])["state"] == "late"
    assert cheques.deadline(c, d["void_on"] + timedelta(days=1))["state"] == "void"


def test_turning_off_changes_no_number(conn):
    assert not cheques.enabled(conn)
    assert "Cheque devolvido" not in all_categories(conn)
    cheques.set_enabled(conn, True)
    a = cheque(conn)
    cheques.pay(conn, [a], 700.0, ago(2), "Mercado", who(conn, "Loja Modelo"))
    before = totals(conn), dinheiro.balance(conn), cheques.everyone(conn)
    cheques.set_enabled(conn, False)
    assert (totals(conn), dinheiro.balance(conn), cheques.everyone(conn)) == before
    with pytest.raises(categorias.Invalid, match="reservado"):
        categorias.create(conn, "cheque devolvido", categorias.OUT)


def test_person_with_cheque_cannot_be_erased(conn):
    issuer = who(conn, "Emitente Modelo")
    a = cheque(conn, issuer_id=issuer)
    assert cheques.get(conn, a)["issuer"] == "Emitente Modelo"
    with pytest.raises(pessoas.Invalid):
        pessoas.delete(conn, issuer)
    giver = who(conn)
    u = pessoas.usage(conn, giver)
    assert (u["received"], u["check_in"], u["checks"]) == (0.0, 1000.0, 1)


def test_pending_credit_replaced_by_confirmed(conn):
    a = cheque(conn)
    cheques.deposit(conn, [a], ago(5))
    bank(conn, "p1", 1000.0, ago(4), status="PENDING")
    cheques.link(conn, a, "p1")
    bank(conn, "c1", 1000.0, ago(3))
    drop_replaced_pending(conn, "cc", ago(30).isoformat(), {"c1"})
    recategorize(conn)
    assert cheques.get(conn, a)["bank_tx_id"] == "c1" and totals(conn)[0] == 1000.0
    cheques.undo(conn, a)
    assert totals(conn)[0] == 2000.0
