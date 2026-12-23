"""Categorias: criar, desativar sem mexer no passado, entradas e saídas separadas. Sem rede."""
from datetime import date, timedelta

import pytest

from financas import analytics, categorias, correcoes, db, dinheiro, pessoas
from financas.categorize import recategorize

DAY = date.today() - timedelta(days=3)


def _tx(conn, tx_id, desc, amount):
    conn.execute("INSERT INTO transactions(id, source, date, description, amount) VALUES (?,'pluggy',?,?,?)",
                 (tx_id, DAY.isoformat(), desc, amount))


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        _tx(c, "m1", "SUPERMERCADO X", -200.0)
        _tx(c, "in", "CREDITO", 90.0)
        _tx(c, "l1", "CLUBE", -30.0)
        recategorize(c)
        correcoes.set_category(c, "l1", "Lazer")
        yield c


def cat(conn, tx_id):
    return conn.execute("SELECT category FROM transactions WHERE id=?", (tx_id,)).fetchone()[0]


def test_disabling_never_changes_the_past(conn):
    categorias.disable(conn, "Mercado")
    categorias.disable(conn, "Lazer")
    _tx(conn, "m2", "SUPERMERCADO X", -50.0)                   # chegou depois
    recategorize(conn, only_missing=True)                      # como faz a sincronização
    assert (cat(conn, "m1"), cat(conn, "m2"), cat(conn, "l1")) == ("Mercado", "Outros", "Lazer")
    recategorize(conn)                                         # reaplicar todas as regras também não muda
    assert (cat(conn, "m1"), cat(conn, "m2"), cat(conn, "l1")) == ("Mercado", "Outros", "Lazer")
    change = correcoes.set_rule(conn, "supermercado x", "Moradia")[1]
    assert cat(conn, "m1") == "Moradia"
    correcoes.undo(conn, change)                               # desfazer devolve cada um ao que era
    assert (cat(conn, "m1"), cat(conn, "m2")) == ("Mercado", "Outros")
    change = correcoes.set_category(conn, "m1", "Moradia")     # editar à mão o antigo continua possível
    correcoes.undo(conn, change)
    assert cat(conn, "m1") == "Mercado"


def test_disabled_leaves_the_lists_but_stays_on_its_own_entry(conn):
    everything = categorias.cz.all_categories(conn)
    categorias.disable(conn, "Mercado")
    assert "Mercado" not in correcoes.allowed_categories(conn, "l1", everything)
    assert "Mercado" in correcoes.allowed_categories(conn, "m1", everything)
    assert categorias.label(conn, "Mercado", -1) == "Mercado (desativada)"
    assert "Mercado" not in dinheiro.categories(conn)
    with pytest.raises(correcoes.Blocked, match="desativada"):
        correcoes.set_category(conn, "l1", "Mercado")
    with pytest.raises(correcoes.Blocked, match="desativada"):
        correcoes.set_rule(conn, "x", "Mercado", tx_id="m1")
    categorias.enable(conn, "Mercado")
    correcoes.set_category(conn, "l1", "Mercado")


def test_user_rule_to_a_disabled_category_only_keeps_the_old_ones(conn):
    correcoes.set_rule(conn, "clube azul", "Lazer")
    _tx(conn, "a", "CLUBE AZUL", -10.0)
    recategorize(conn)
    categorias.disable(conn, "Lazer")
    _tx(conn, "b", "CLUBE AZUL", -10.0)
    recategorize(conn)
    assert (cat(conn, "a"), cat(conn, "b")) == ("Lazer", "Outros")


def test_disable_again_after_enable_keeps_what_came_between(conn):
    categorias.disable(conn, "Mercado")
    categorias.enable(conn, "Mercado")
    _tx(conn, "m2", "SUPERMERCADO X", -50.0)
    recategorize(conn)
    categorias.disable(conn, "Mercado")
    _tx(conn, "m3", "SUPERMERCADO X", -50.0)
    recategorize(conn)
    assert [cat(conn, k) for k in ("m1", "m2", "m3")] == ["Mercado", "Mercado", "Outros"]


def test_lists_are_separated_and_refund_is_still_possible(conn):
    everything = categorias.cz.all_categories(conn)
    out = correcoes.allowed_categories(conn, "m1", everything)
    assert not {"Salário", "Outras entradas", "Pix recebido"} & set(out) and "Moradia" in out
    inc = correcoes.allowed_categories(conn, "in", everything)
    assert "Salário" in inc and "Pix enviado" not in inc and "Saque" not in inc
    assert inc.index("Salário") < inc.index("Transferência interna") < inc.index("Moradia")
    assert categorias.label(conn, "Moradia", 90) == "Reembolso de Moradia"
    with pytest.raises(correcoes.Blocked, match="entrada"):
        correcoes.set_category(conn, "m1", "Salário")
    correcoes.set_category(conn, "in", "Mercado")              # reembolso abate o gasto
    sp = analytics.spending(analytics.transactions(conn))
    assert sp.groupby("category")["value"].sum()["Mercado"] == 110


def test_new_categories(conn):
    assert categorias.create(conn, "  Aluguel   recebido ", categorias.IN) == "Aluguel recebido"
    categorias.create(conn, "Pets", categorias.OUT)
    for bad, way in (("pets", "saida"), ("MERCADO", "saida"), ("Saque sem destino", "saida"), (" ", "saida"),
                     ("x" * 51, "saida"), ("Bicho", "neutra")):
        with pytest.raises(categorias.Invalid):
            categorias.create(conn, bad, way)
    correcoes.set_category(conn, "in", "Aluguel recebido")
    inc = analytics.income(analytics.transactions(conn))
    assert inc["category"].tolist() == ["Aluguel recebido"]    # conta como renda, não como reembolso
    with pytest.raises(correcoes.Blocked):
        correcoes.set_category(conn, "m1", "Aluguel recebido")
    ana = pessoas.add(conn, "Ana Exemplo")
    assert "Aluguel recebido" in dinheiro.in_categories(conn)
    dinheiro.receive(conn, 100, DAY, ana, "Aluguel recebido")
    with pytest.raises(dinheiro.Blocked):
        dinheiro.spend(conn, 10, DAY, "aluguel recebido")
    assert not categorias.can_delete(conn, "Aluguel recebido")
    categorias.delete(conn, "Pets")
    assert "Pets" not in categorias.cz.all_categories(conn)
    dinheiro.spend(conn, 10, DAY, "Feirinha")                  # digitada na hora: entra na lista
    assert "Feirinha" in categorias.available(conn, categorias.OUT)


def test_disabled_category_cannot_come_back_by_typing(conn):
    ana = pessoas.add(conn, "Ana Exemplo")
    dinheiro.receive(conn, 100, DAY, ana)
    categorias.disable(conn, "Lazer")
    with pytest.raises(dinheiro.Blocked, match="desativada"):
        dinheiro.spend(conn, 10, DAY, "lazer")
    with pytest.raises(categorias.Invalid, match="Reative"):
        categorias.create(conn, "Lazer", categorias.OUT)


def test_what_the_app_needs_cannot_be_disabled(conn):
    for name in ("Outros", "Saque", "Transferência interna", "Salário", "Compra de produtos"):
        with pytest.raises(categorias.Invalid):
            categorias.disable(conn, name)
