"""Dinheiro físico: identificação de saque, divisão que fecha no valor exato, dinheiro recebido. Sem rede."""
import json
from datetime import date, timedelta

import pytest

from financas import analytics, correcoes, db, dinheiro, pessoas
from financas.categorize import categorize, recategorize
from financas.connectors.pluggy import drop_replaced_pending

DAY = date.today() - timedelta(days=5)


def _account(conn):
    conn.execute("INSERT INTO accounts(id, source, institution, name, type) VALUES ('cc','pluggy','Banco','Conta','BANK')")


def _tx(conn, tx_id, desc, amount, op=None, status="POSTED", day=DAY, src=None):
    conn.execute("INSERT INTO transactions(id, account_id, source, date, description, amount, source_category, raw) "
                 "VALUES (?,'cc','pluggy',?,?,?,?,?)",
                 (tx_id, day.isoformat(), desc, amount, src, json.dumps({"operationType": op, "status": status})))


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        dinheiro.set_since(c, date(2000, 1, 1))
        _account(c)
        _tx(c, "s1", "SAQUE 24H", -1000.0)
        _tx(c, "m1", "SUPERMERCADO X", -200.0)
        recategorize(c)
        yield c


def spent(conn):
    sp = analytics.spending(analytics.transactions(conn))
    return sp.groupby("category")["value"].sum().round(2).to_dict()


def waiting(conn):
    """Saques do controle que ainda esperam saída."""
    return [w for w in dinheiro.withdrawals(conn) if w["left"] and not w["old"]]


def cat(conn, tx_id):
    return conn.execute("SELECT category FROM transactions WHERE id=?", (tx_id,)).fetchone()[0]


@pytest.mark.parametrize("desc,amount,src,op,expected", [
    ("SAQUE BANCO 24 HORAS", -100, None, None, "Saque"),
    ("Saque no caixa", -100, None, None, "Saque"),
    ("RETIRADA EM ESPÉCIE", -100, None, None, "Saque"),
    ("TERMINAL 0042", -100, None, "SAQUE", "Saque"),          # só o tipo da operação diz
    ("TERMINAL 0042", -100, "Transfer - Cash", None, "Saque"),
    ("TARIFA SAQUE", -6.5, None, None, "Outros"),             # tarifa é gasto
    ("Pix enviado - Maria Saque", -50, None, "PIX", "Pix enviado"),
    ("ESTORNO SAQUE", 100, None, None, "Transferência interna"),   # voltou para a conta: não é saque nem renda
    ("ESTORNO TARIFA SAQUE", 6.5, None, None, "Outras entradas"),
    ("TARIFAS SAQUE", -6.5, None, None, "Outros"), ("COMPRA DEBITO BAR DO SAQUE", -30, None, None, "Alimentação fora"),
    ("SAQUES 24H", -100, None, None, "Saque"), ("SAQUE24H", -100, None, None, "Saque"),
    ("SAQUE DEVOLVIDO", 100, None, "SAQUE", "Outras entradas"),
    ("DEPOSITO", 100, "Transfer - Cash", None, "Outras entradas"),
])
def test_identify(desc, amount, src, op, expected):
    assert categorize(desc, None, src, amount, operation=op) == expected


def test_split_must_close_exactly_and_never_double_counts(conn):
    assert spent(conn) == {"Saque sem destino": 1000.0, "Mercado": 200.0}
    dinheiro.spend(conn, 500, DAY, "Mercado")
    assert spent(conn) == {"Saque sem destino": 500.0, "Mercado": 700.0}
    with pytest.raises(dinheiro.Blocked, match="Você tem"):
        dinheiro.spend(conn, 500.01, DAY, "Moradia")
    assert len(waiting(conn)) == 1
    dinheiro.spend(conn, 500, DAY + timedelta(days=2), "Moradia")  # outro dia
    assert waiting(conn) == []
    assert spent(conn) == {"Mercado": 700.0, "Moradia": 500.0}
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 0.01, DAY, "Moradia")


def test_cents_add_up(conn):
    conn.execute("UPDATE transactions SET amount=-0.3 WHERE id='s1'")
    for _ in range(3):
        dinheiro.spend(conn, 0.1, DAY, "Lazer")
    assert dinheiro.balance(conn) == {"withdrawn": 0, "received": 0, "total": 0, "short": 0}


def test_deleting_a_part_reopens_the_withdrawal(conn):
    part = dinheiro.spend(conn, 1000, DAY, "Moradia")
    assert not waiting(conn)
    dinheiro.delete(conn, part)
    assert waiting(conn)[0]["left"] == 1000
    with pytest.raises(dinheiro.Blocked):
        dinheiro.delete(conn, "m1")                            # lançamento do banco não se apaga


def test_split_withdrawal_stays_a_withdrawal(conn):
    dinheiro.spend(conn, 400, DAY, "Moradia")
    for new in ("Mercado", None):
        with pytest.raises(correcoes.Blocked):
            correcoes.set_category(conn, "s1", new)
    correcoes.set_rule(conn, "saque 24h", "Lazer")             # uma regra ampla não pode contar o saque em dobro
    assert cat(conn, "s1") == "Saque"
    assert sum(spent(conn).values()) == 1200


def test_mark_by_hand_and_undo(conn):
    _tx(conn, "x", "TERMINAL XPTO", -80.0)
    _tx(conn, "in", "CREDITO", 80.0)
    recategorize(conn)
    change = correcoes.set_category(conn, "x", "Saque")
    assert spent(conn)["Saque sem destino"] == 1080
    with pytest.raises(correcoes.Blocked):
        correcoes.set_category(conn, "in", "Saque")
    assert "Saque" not in correcoes.allowed_categories(conn, "in", ["Saque", "Lazer"])
    part = dinheiro.spend(conn, 1010, DAY, "Lazer")            # precisa dos dois saques
    with pytest.raises(correcoes.Blocked):
        correcoes.undo(conn, change)
    with pytest.raises(correcoes.Blocked):
        correcoes.set_category(conn, part, "Saque")
    dinheiro.delete(conn, part)
    correcoes.undo(conn, change)
    assert cat(conn, "x") == "Outros"


def test_withdrawal_never_becomes_investment(conn):
    with pytest.raises(correcoes.Blocked):
        correcoes.set_category(conn, "s1", "Investimento")


def test_received_cash_and_balance(conn):
    ana = pessoas.add(conn, "Ana Exemplo")
    got = dinheiro.receive(conn, 500, DAY, ana)
    inc = analytics.income(analytics.transactions(conn))
    assert inc[["counterparty", "amount"]].values.tolist() == [["Ana Exemplo", 500.0]]
    assert dinheiro.balance(conn) == {"withdrawn": 1000, "received": 500, "total": 1500, "short": 0}
    one = dinheiro.spend(conn, 200, DAY, "Lazer", person_id=ana)   # sai primeiro o dinheiro de saque
    assert dinheiro.balance(conn) == {"withdrawn": 800, "received": 500, "total": 1300, "short": 0}
    assert sum(spent(conn).values()) == 1200                       # o saque já contava: o total não muda
    two = dinheiro.spend(conn, 900, DAY, "Moradia")                # um gasto só, de duas origens
    assert dinheiro.allocate(conn)["origin"] == {one: [("s1", 20000)], two: [("s1", 80000), (None, 10000)]}
    assert spent(conn) == {"Lazer": 200, "Moradia": 900, "Mercado": 200}
    with pytest.raises(dinheiro.Blocked, match="já foi gasta"):
        dinheiro.delete(conn, got)
    with pytest.raises(dinheiro.Blocked, match="Registre antes"):
        dinheiro.spend(conn, 400.01, DAY, "Lazer")
    with pytest.raises(dinheiro.Blocked):
        dinheiro.receive(conn, 10, DAY, None)
    with pytest.raises(dinheiro.Blocked):
        dinheiro.receive(conn, 10, date.today() + timedelta(days=1), ana)


def test_category_rules_for_cash(conn):
    for bad in ("Saque", "Saque sem destino", "Investimento", "Salário", "Empréstimo concedido", " "):
        with pytest.raises(dinheiro.Blocked):
            dinheiro.spend(conn, 1, DAY, bad)
    dinheiro.spend(conn, 100, DAY, "Transferência interna")  # depositou de volta: não é gasto
    assert spent(conn) == {"Saque sem destino": 900.0, "Mercado": 200.0}
    dinheiro.spend(conn, 100, DAY, "moradia")                # não cria "moradia" e "Moradia"
    assert "Moradia" in spent(conn)


def test_everything_survives_recategorize(conn):
    ana = pessoas.add(conn, "Ana Exemplo")
    dinheiro.receive(conn, 50, DAY, ana)
    dinheiro.spend(conn, 300, DAY, "Moradia", "SAQUE para o pedreiro")
    before = spent(conn)
    recategorize(conn)
    assert spent(conn) == before


def test_cash_from_debtor_is_not_taken_as_pix(conn):
    ana = pessoas.add(conn, "Ana Exemplo")
    conn.execute("UPDATE people SET match_name='Ana Exemplo' WHERE id=?", (ana,))
    conn.execute("INSERT INTO loans(person, date, principal) VALUES ('Ana Exemplo','2020-01-01',100)")
    dinheiro.receive(conn, 50, DAY, ana)
    assert analytics.match_loan_payments(conn) == 0
    assert analytics.loan_pix_queue(conn) == []


def test_pending_withdrawals_are_replaced_without_losing_the_money(conn):
    """Dois saques iguais no mesmo dia, já gastos: cada confirmado substitui um só."""
    for k in ("p1", "p2"):
        _tx(conn, k, "SAQUE", -100.0, "SAQUE", "PENDING")
    recategorize(conn)
    dinheiro.spend(conn, 1130, DAY, "Lazer")
    drop_replaced_pending(conn, "cc", "2000-01-01", {"s1"})     # o confirmado ainda não chegou: nada se perde
    assert dinheiro.balance(conn) == {"withdrawn": 70, "received": 0, "total": 70, "short": 0}
    for k in ("t1", "t2"):
        _tx(conn, k, "SAQUE 24H AGENCIA", -100.0, "SAQUE")
    recategorize(conn)
    assert drop_replaced_pending(conn, "cc", "2000-01-01", {"s1", "t1", "t2"}) == 2
    assert {w["id"] for w in dinheiro.withdrawals(conn)} == {"s1", "t1", "t2"}
    assert dinheiro.balance(conn) == {"withdrawn": 70, "received": 0, "total": 70, "short": 0}


def test_confirmed_with_a_later_date_still_covers_the_spending(conn):
    _tx(conn, "p", "SAQUE 24H", -300.0, None, "PENDING")
    recategorize(conn)
    dinheiro.spend(conn, 1300, DAY, "Lazer")
    _tx(conn, "t", "SAQUE 24H", -300.0, day=DAY + timedelta(days=2))
    assert drop_replaced_pending(conn, "cc", "2000-01-01", {"s1", "t"}) == 1
    recategorize(conn)
    assert dinheiro.balance(conn)["short"] == 0 and sum(spent(conn).values()) == 1500


def test_removed_money_is_warned_and_never_hidden(conn):
    dinheiro.spend(conn, 1000, DAY, "Lazer")
    conn.execute("UPDATE transactions SET amount=-900 WHERE id='s1'")   # o banco corrigiu o valor
    assert dinheiro.balance(conn)["short"] == 100
    assert spent(conn)["Lazer"] == 1000


def test_owner_of_a_part_is_the_owner_of_the_withdrawal(conn):
    conn.execute("UPDATE accounts SET owner='Pessoa 2' WHERE id='cc'")
    part = dinheiro.spend(conn, 10, DAY, "Lazer")
    df = analytics.transactions(conn).set_index("id")
    assert df.loc[part, "owner"] == "Pessoa 2"


# ---------------- ficha de pessoas
def test_same_person_is_not_created_twice(conn):
    a = pessoas.add(conn, "João da Silva")
    assert pessoas.add(conn, "  joao  DA silva ") == a
    assert len(pessoas.everyone(conn)) == 1


@pytest.mark.parametrize("a,b,same", [
    ("Fulano", "Fulano Ciclano", True), ("Fulano Ciclano", "Fulano", True), ("Fulano Ciclano", "Fulano de Tal Ciclano", True),
    ("Glauber Reis", "Glaubre Reis", True), ("João S.", "João Silva", True),
    ("Luiz Souza", "Luis Souza", True), ("Mª Conceição", "Maria Conceição", True), ("Thiago Melo", "Tiago Melo", True),
    ("João Silva", "João Souza", False), ("Ana Lima", "Bruno Lima", False), ("", "Ana", False)])
def test_looks_like(a, b, same):
    assert pessoas.looks_like(a, b) is same


def test_rename_reaches_everything(conn):
    p = pessoas.add(conn, "Fulano")
    other = pessoas.add(conn, "Beltrano")
    dinheiro.receive(conn, 10, DAY, p)
    conn.execute("INSERT INTO loans(person, date, principal) VALUES ('Fulano','2026-01-01',100)")
    assert [x["name"] for x in pessoas.similar(conn, "Fulano Ciclano")] == ["Fulano"]
    pessoas.rename(conn, p, "Fulano Ciclano")
    assert conn.execute("SELECT person FROM loans").fetchone()[0] == "Fulano Ciclano"
    assert conn.execute("SELECT counterparty FROM transactions WHERE person_id=?", (p,)).fetchone()[0] == "Fulano Ciclano"
    with pytest.raises(pessoas.Invalid):
        pessoas.rename(conn, other, "fulano ciclano")
    with pytest.raises(pessoas.Invalid):
        pessoas.delete(conn, p)
    pessoas.delete(conn, other)


def test_upgrade_of_an_old_database(tmp_path):
    """Banco de uma versão anterior, sem as colunas novas: abre, reconhece o saque e guarda as partes."""
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE transactions (id TEXT PRIMARY KEY, account_id TEXT, source TEXT NOT NULL, date TEXT NOT NULL, "
                "description TEXT, amount REAL NOT NULL, category TEXT, source_category TEXT, counterparty TEXT, "
                "payment_method TEXT, installment_number INTEGER, total_installments INTEGER, raw TEXT)")
    old.execute("INSERT INTO transactions(id, source, date, description, amount, category) "
                "VALUES ('a','pluggy','2026-01-10','SAQUE 24H',-50,'Outros')")
    old.commit()
    old.close()
    with db.session(path) as c:
        recategorize(c)
        dinheiro.set_since(c, date(2026, 1, 1))
        dinheiro.spend(c, 50, date(2026, 1, 11), "Lazer")
        assert waiting(c) == []


@pytest.mark.parametrize("desc,new_desc,new_amount,op,manual,left", [
    ("TERMINAL XPTO", "TERMINAL XPTO", -300.0, None, True, 0),        # marcado à mão: vale a mesma descrição
    ("BANCO 24H AG 1", "BANCO 24H AG 1", -300.0, None, False, 0),
    ("SAQUE 24H", "TERMINAL 9", -300.0, "SAQUE", False, 0),
    ("SAQUE 24H", "SAQUE 24H", -306.5, None, False, 6.5),             # o banco somou a tarifa
])
def test_confirmed_withdrawal_replaces_the_split_pending(conn, desc, new_desc, new_amount, op, manual, left):
    dinheiro.spend(conn, 1000, DAY, "Lazer")
    _tx(conn, "p", desc, -300.0, None, "PENDING")
    recategorize(conn)
    if manual:
        correcoes.set_category(conn, "p", "Saque")
    dinheiro.spend(conn, 300, DAY, "Mercado")
    _tx(conn, "t", new_desc, new_amount, op)
    assert drop_replaced_pending(conn, "cc", "2000-01-01", {"s1", "t"}) == 1
    recategorize(conn)
    assert sum(w["left"] for w in waiting(conn)) == left
    assert sum(spent(conn).values()) == 1000 + 200 + 300 + left


def test_another_withdrawal_is_not_taken_as_the_confirmed_one(conn):
    _tx(conn, "p", "SAQUE 24H", -300.0, None, "PENDING")
    _tx(conn, "other", "SAQUE 24H", -500.0)
    recategorize(conn)
    dinheiro.spend(conn, 1800, DAY, "Mercado")                 # gastou tudo: precisa do pendente
    assert drop_replaced_pending(conn, "cc", "2000-01-01", {"s1", "other"}) == 0


def test_old_withdrawals_are_recognized_when_the_app_is_updated(tmp_path):
    path = tmp_path / "f.db"
    with db.session(path) as c:
        _account(c)
        _tx(c, "a", "SAQUE 24H", -50.0)
        c.execute("UPDATE transactions SET category='Outros'")
        c.execute("DELETE FROM settings WHERE key='saques_v1'")
    with db.session(path) as c:
        assert [w["id"] for w in dinheiro.withdrawals(c)] == ["a"]


def test_backup_already_opened_by_an_older_version(tmp_path, monkeypatch):
    import sqlite3
    import zipfile
    from financas import backup
    monkeypatch.setattr(backup, "backup_dir", lambda: tmp_path)
    src = tmp_path / "financas.db"
    with db.session(src) as c:
        _account(c)
        _tx(c, "a", "SAQUE 24H", -50.0)
        recategorize(c)
    z = tmp_path / "backup-x.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.write(src, "financas.db")
    view = backup.open_for_view(z)
    old = sqlite3.connect(view)                                # como a versão anterior deixaria a cópia
    old.execute("ALTER TABLE transactions DROP COLUMN person_id")
    old.commit()
    old.close()
    with db.session(backup.open_for_view(z), readonly=True) as c:
        assert dinheiro.withdrawals(c)


def test_start_date_old_withdrawals_are_plain_spending(conn):
    _tx(conn, "old", "SAQUE 24H", -400.0, day=DAY - timedelta(days=30))
    recategorize(conn)
    total = sum(spent(conn).values())
    dinheiro.set_since(conn, DAY)                              # o próprio dia já entra no controle
    assert [w["id"] for w in waiting(conn)] == ["s1"]
    assert spent(conn) == {"Saque antigo": 400.0, "Saque sem destino": 1000.0, "Mercado": 200.0}
    assert sum(spent(conn).values()) == total
    assert dinheiro.balance(conn)["withdrawn"] == 1000         # o antigo não está "em mãos"
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 1000.01, DAY, "Lazer")            # o antigo não pode ser gasto
    dinheiro.set_since(conn, DAY - timedelta(days=60))         # voltar a data traz o antigo para o total
    assert dinheiro.balance(conn)["withdrawn"] == 1400
    dinheiro.spend(conn, 100, DAY - timedelta(days=10), "Lazer")
    dinheiro.set_since(conn, DAY)                              # adiantar de novo não deixa o gasto sem dinheiro
    assert dinheiro.balance(conn) == {"withdrawn": 1000, "received": 0, "total": 1000, "short": 0}
    assert spent(conn)["Saque antigo"] == 300 and sum(spent(conn).values()) == total
    with pytest.raises(dinheiro.Blocked):
        dinheiro.set_since(conn, date.today() + timedelta(days=1))
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 1, DAY, "Saque antigo")


def test_start_date_begins_in_the_current_month_and_is_kept(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        assert dinheiro.since(c) == date.today().replace(day=1)
        dinheiro.set_since(c, date(2026, 1, 5))
    with db.session(tmp_path / "f.db") as c:
        assert dinheiro.since(c) == date(2026, 1, 5)


def test_payment_to_a_person_is_spending_and_needs_the_name(conn):
    assert dinheiro.categories(conn)[0] == "Pagamento a pessoa"
    assert dinheiro.categories(conn).count("Pagamento a pessoa") == 1
    with pytest.raises(dinheiro.Blocked, match="para quem"):
        dinheiro.spend(conn, 100, DAY, "pagamento a pessoa")
    ana = pessoas.add(conn, "Ana Exemplo")
    dinheiro.spend(conn, 100, DAY, "Pagamento a pessoa", person_id=ana)
    assert spent(conn) == {"Pagamento a pessoa": 100.0, "Saque sem destino": 900.0, "Mercado": 200.0}
    assert pessoas.usage(conn, ana)["paid"] == 100


def test_cash_never_goes_negative_on_any_day(conn):
    """Dia 10 tenho 100; dia 11 recebo mais 50: no dia 10 cabe até 100, do dia 11 em diante até 150."""
    conn.execute("DELETE FROM transactions WHERE id='s1'")
    d10, d11, d12 = (date.today() - timedelta(days=n) for n in (12, 11, 10))
    ana = pessoas.add(conn, "Ana Exemplo")
    first = dinheiro.receive(conn, 100, d10, ana)
    dinheiro.receive(conn, 50, d11, ana)
    assert [dinheiro.room_on(conn, d) for d in (d10 - timedelta(days=1), d10, d11, d12)] == [0, 100, 150, 150]
    assert dinheiro.first_day_for(conn, 120) == d11 and dinheiro.first_day_for(conn, 151) is None
    with pytest.raises(dinheiro.Blocked, match=f"cabe a partir de {d11:%d/%m/%Y}"):
        dinheiro.spend(conn, 120, d10, "Lazer")
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 10, d10 - timedelta(days=1), "Lazer")  # ainda não havia dinheiro
    dinheiro.spend(conn, 119.90, d12, "Lazer")
    assert dinheiro.room_on(conn, d10) == 30.10                      # o resto já foi usado depois
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 30.11, d10, "Lazer")
    dinheiro.spend(conn, 30.10, d10, "Lazer")
    with pytest.raises(dinheiro.Blocked, match="já foi gasta"):
        dinheiro.delete(conn, first)
    assert dinheiro.balance(conn)["total"] == 0


def test_delete_of_an_entry_looks_at_that_day_not_only_at_today(conn):
    conn.execute("DELETE FROM transactions WHERE id='s1'")
    a, b, c = (date.today() - timedelta(days=n) for n in (12, 11, 10))
    ana = pessoas.add(conn, "Ana Exemplo")
    first = dinheiro.receive(conn, 100, a, ana)
    dinheiro.spend(conn, 80, b, "Lazer")
    dinheiro.receive(conn, 500, c, ana)                              # hoje sobra, mas em `b` faltaria
    with pytest.raises(dinheiro.Blocked):
        dinheiro.delete(conn, first)


def test_nothing_can_be_spent_before_the_withdrawal(conn):
    with pytest.raises(dinheiro.Blocked, match="cabe a partir de"):
        dinheiro.spend(conn, 10, DAY - timedelta(days=1), "Lazer")
    dinheiro.spend(conn, 10, DAY, "Lazer")


def test_statement_ends_with_what_is_in_hand(conn):
    ana = pessoas.add(conn, "Ana Exemplo")
    dinheiro.receive(conn, 300, DAY, ana)
    dinheiro.spend(conn, 176.90, DAY, "Pagamento a pessoa", person_id=ana)
    dinheiro.spend(conn, 250, DAY, "Mercado")
    rows = dinheiro.statement(conn)
    assert rows[-1]["balance"] == dinheiro.balance(conn)["total"]
    assert min(r["balance"] for r in rows) >= 0
    assert max((r for r in rows if r["mine"]), key=lambda r: r["seq"])["amount"] == -250
