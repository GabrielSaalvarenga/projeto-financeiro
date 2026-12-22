"""Histórico de correções com Desfazer e a trava "gasto não vira Investimento". Sem rede."""
import pytest

from financas import correcoes as cr
from financas import db


def _tx(conn, tx_id, desc, amount, source_category="Transfer - PIX"):
    conn.execute("INSERT INTO transactions(id, source, date, description, amount, source_category) "
                 "VALUES (?,?,?,?,?,?)", (tx_id, "pluggy", "2026-12-04", desc, amount, source_category))


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        _tx(c, "pix", "Pix enviado - Fulano Silva", -1000.0)
        _tx(c, "cdb", "COMPRA CDB BANCO C6", -1000.0, "Shopping")
        _tx(c, "in", "Pix recebido de Fulano", 300.0)
        from financas.categorize import recategorize
        recategorize(c)
        yield c


def cat(conn, tx_id):
    return tuple(conn.execute("SELECT category, manual_category FROM transactions WHERE id=?", (tx_id,)).fetchone())


def test_spending_cannot_become_investment(conn):
    assert cr.is_spending(conn, "pix")
    assert "Investimento" not in cr.allowed_categories(conn, "pix", ["Investimento", "Lazer"])
    with pytest.raises(cr.Blocked):
        cr.set_category(conn, "pix", "Investimento")
    with pytest.raises(cr.Blocked):
        cr.set_rule(conn, "Fulano Silva", "Investimento", tx_id="pix")
    assert cat(conn, "pix") == ("Pix enviado", None)          # nada gravado


def test_real_investment_and_income_still_allowed(conn):
    assert cat(conn, "cdb")[0] == "Investimento"              # aporte reconhecido pelas regras
    assert "Investimento" in cr.allowed_categories(conn, "cdb", ["Investimento"])
    assert not cr.is_spending(conn, "in")
    cr.set_category(conn, "in", "Investimento")               # entrada (resgate) pode


def test_already_wrong_investment_is_still_a_spending(conn):
    conn.execute("UPDATE transactions SET category='Investimento', manual_category='Investimento' WHERE id='pix'")
    assert cr.is_spending(conn, "pix")                        # vale a categoria automática, não a errada


def test_undo_manual_correction(conn):
    cid = cr.set_category(conn, "pix", "Lazer")
    assert cat(conn, "pix") == ("Lazer", "Lazer")
    msg = cr.undo(conn, cid)
    assert cat(conn, "pix") == ("Pix enviado", None) and "Pix enviado" in msg
    with pytest.raises(cr.Blocked):
        cr.undo(conn, cid)                                    # não desfaz duas vezes


def test_undo_restores_previous_manual_and_only_latest(conn):
    a = cr.set_category(conn, "pix", "Lazer")
    b = cr.set_category(conn, "pix", "Saúde")
    with pytest.raises(cr.Blocked):
        cr.undo(conn, a)                                      # tem uma correção mais nova por cima
    cr.undo(conn, b)
    assert cat(conn, "pix") == ("Lazer", "Lazer")
    cr.undo(conn, a)
    assert cat(conn, "pix") == ("Pix enviado", None)


def test_back_to_automatic_is_logged_and_undoable(conn):
    conn.execute("UPDATE transactions SET category='Lazer', manual_category='Lazer' WHERE id='pix'")
    cid = cr.set_category(conn, "pix", None)
    assert cat(conn, "pix") == ("Pix enviado", None)
    cr.undo(conn, cid)
    assert cat(conn, "pix") == ("Lazer", "Lazer")


def test_undo_rule(conn):
    n, cid = cr.set_rule(conn, "Fulano Silva", "Lazer", tx_id="pix")
    assert n == 1 and cat(conn, "pix")[0] == "Lazer"
    cr.undo(conn, cid)
    assert conn.execute("SELECT COUNT(*) FROM user_rules").fetchone()[0] == 0
    assert cat(conn, "pix")[0] == "Pix enviado"


def test_undo_rule_change_restores_old_rule(conn):
    cr.set_rule(conn, "Fulano Silva", "Lazer")
    _, cid = cr.set_rule(conn, "Fulano Silva", "Saúde")
    cr.undo(conn, cid)
    assert conn.execute("SELECT category FROM user_rules").fetchone()[0] == "Lazer"


def test_undo_loan(conn):
    old = cat(conn, "pix")
    cur = conn.execute("INSERT INTO loans(person, date, principal, transaction_id) VALUES ('Ana','2026-12-04',1000,'pix')")
    conn.execute("INSERT INTO loan_schedule(loan_id, due_date, amount) VALUES (?, '2027-01-04', 1000)", (cur.lastrowid,))
    conn.execute("UPDATE transactions SET category=?, manual_category=? WHERE id='pix'", (cr.LOAN, cr.LOAN))
    cid = cr.log_loan(conn, "pix", cur.lastrowid, *old)
    assert "empréstimo" in cr.describe(cr.history(conn)[0])
    cr.undo(conn, cid)
    assert conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM loan_schedule").fetchone()[0] == 0
    assert cat(conn, "pix") == ("Pix enviado", None)


def test_loan_with_payments_is_not_undone(conn):
    cur = conn.execute("INSERT INTO loans(person, date, principal, transaction_id) VALUES ('Ana','2026-12-04',1000,'pix')")
    conn.execute("INSERT INTO loan_payments(loan_id, date, amount) VALUES (?, '2026-12-10', 100)", (cur.lastrowid,))
    cid = cr.log_loan(conn, "pix", cur.lastrowid, "Pix enviado", None)
    with pytest.raises(cr.Blocked):
        cr.undo(conn, cid)
    assert conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0] == 1
