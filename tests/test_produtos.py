"""Tela Produtos: vínculo por compra (todas as parcelas), sem vínculo duplicado, compra cancelada fora dos gastos,
migração dos vínculos antigos e as regras do Mercado Livre. Sem rede."""
import json
from datetime import date

import pytest

from financas import correcoes as cr
from financas import db, produtos
from financas.categorize import categorize, non_spending, recategorize


def _card(conn, tx_id, day, desc, amount, n, tot, bought, card="1234", account="gold"):
    raw = {"creditCardMetadata": {"cardNumber": card, "purchaseDate": f"{bought}T11:14:36.000Z",
                                  "totalInstallments": tot, "installmentNumber": n}}
    conn.execute("INSERT INTO transactions(id, account_id, source, date, description, amount, installment_number, "
                 "total_installments, raw) VALUES (?,?,?,?,?,?,?,?,?)",
                 (tx_id, account, "pluggy", day, desc, amount, n, tot, json.dumps(raw)))


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "f.db") as c:
        c.execute("INSERT INTO accounts(id, source, institution, name, type) VALUES "
                  "('gold','pluggy','Inter','GOLD','CREDIT')")
        # HD: 3x de 381,50 (a 1ª já caiu, 2 futuras) e outra compra no mesmo dia com parcela de mesmo valor
        for i, d in enumerate(["2026-12-17", "2027-01-15", "2027-02-15"], 1):
            _card(c, f"hd{i}", d, "MERCADOLIVRE MERCADOL  OSASCO        BRA", -150.5, i, 3, "2026-12-17")
        _card(c, "outra1", "2026-12-17", "MERCADOLIVRE MERCADOL  OSASCO        BRA", -150.5, 1, 2, "2026-12-17")
        # Switch: só as parcelas 4..12 de 12 estão no histórico
        for i in range(4, 13):
            _card(c, f"sw{i}", f"{2025 + (i + 6) // 12}-{(i + 6) % 12 + 1:02d}-14",
                  "MERCADOPAGO  EBAZARCO  OSASCO        BRA", -199.99, i, 12, "2025-07-17", card="4321")
        recategorize(c)
        yield c


def test_mercado_livre_is_not_supermarket():
    assert categorize("MERCADO MERCADOLIVRE   CAJAMAR       BRA", None, "Investments", -80.0) == "Compra de produtos"
    assert categorize("MERCADOPAGO  EBAZARCO  OSASCO        BRA", None, "Shopping", -199.99) == "Compra de produtos"
    assert categorize("SUPERMERCADOS BH 474   CONTAGEM", None, None, -50) == "Mercado"
    assert categorize("MERCADO DO ZE", None, None, -20) == "Mercado"
    # Pix pelo Mercado Pago pode ser para qualquer loja: não vira supermercado
    assert categorize("Pix enviado  - Pix Marketplace", "MERCADO PAGO INSTITUICAO DE PAGAMENTO LTDA", "Services",
                      -250.0) != "Mercado"


def test_link_covers_every_installment_and_only_that_purchase(conn):
    lid, replaced = produtos.link(conn, "hd2", "HD 6TB", "Mercado Livre", "Online")
    assert replaced == []
    rows = conn.execute("SELECT id, product, category FROM transactions WHERE product_link_id=? ORDER BY id",
                        (lid,)).fetchall()
    assert [r["id"] for r in rows] == ["hd1", "hd2", "hd3"]  # a compra de 2x com parcela igual fica de fora
    assert {r["category"] for r in rows} == {"Compra de produtos"}


def test_linking_again_replaces_instead_of_duplicating(conn):
    first, _ = produtos.link(conn, "hd1", "HD", "Mercado Livre", "Online")
    second, replaced = produtos.link(conn, "hd3", "HD 6TB Seagate", "Mercado Livre", "Online")
    assert [r["id"] for r in replaced] == [first]
    assert conn.execute("SELECT COUNT(*) FROM product_links").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE product='HD 6TB Seagate'").fetchone()[0] == 3


def test_purchase_totals_and_installments(conn):
    produtos.link(conn, "hd1", "HD 6TB", "Mercado Livre", "Online")
    produtos.link(conn, "sw4", "Nintendo Switch 2", "Mercado Livre", "Online")
    p = produtos.purchases(conn, date(2026, 12, 20)).set_index("product")
    hd = p.loc["HD 6TB"]
    assert hd["total"] == pytest.approx(451.5) and hd["paid_n"] == 1 and hd["remaining"] == pytest.approx(301.0)
    assert str(hd["bought"].date()) == "2026-12-17"
    sw = p.loc["Nintendo Switch 2"]
    assert sw["total"] == pytest.approx(12 * 199.99)  # parcelas 1..3, de antes do histórico, entram no total
    assert sw["paid_n"] == 12 and sw["remaining"] == 0
    assert str(sw["bought"].date()) == "2025-07-17"
    assert produtos.paid_in_year(produtos.purchases(conn, date(2026, 12, 20)), 2026, date(2026, 12, 20)) == \
        pytest.approx(150.5 + 7 * 199.99)  # o que caiu em 2026: 1 parcela do HD + 7 do Switch (jan a jul)


def test_cancelled_purchase_leaves_spending(conn):
    assert "Compra cancelada" in non_spending()
    produtos.link(conn, "sw4", "Nintendo Switch 2 (cancelado)", "Amazon", "Online", cancelled=True)
    cats = {r[0] for r in conn.execute("SELECT category FROM transactions WHERE id LIKE 'sw%'")}
    assert cats == {"Compra cancelada"}
    p = produtos.purchases(conn, date(2026, 12, 20))
    assert bool(p.iloc[0]["cancelled"])
    assert produtos.paid_in_year(p, 2026, date(2026, 12, 20)) == 0


def test_undo_restores_previous_link(conn):
    first, _ = produtos.link(conn, "hd1", "HD", "Mercado Livre", "Online")
    old = conn.execute("SELECT category FROM transactions WHERE id='hd1'").fetchone()[0]
    second, replaced = produtos.link(conn, "hd1", "Outro nome", "ML", "Online")
    change = cr.log_product(conn, "hd1", old, second, replaced)
    cr.undo(conn, change)
    assert conn.execute("SELECT product FROM transactions WHERE id='hd3'").fetchone()[0] == "HD"
    assert [r[0] for r in conn.execute("SELECT id FROM product_links")] == [first]


def test_migration_converts_old_links_and_dedupes(tmp_path):
    path = tmp_path / "old.db"
    with db.session(path) as c:
        c.execute("INSERT INTO accounts(id, source, institution, name, type) VALUES "
                  "('gold','pluggy','Inter','GOLD','CREDIT')")
        for i, d in enumerate(["2026-12-17", "2027-01-15", "2027-02-15"], 1):
            _card(c, f"hd{i}", d, "MERCADOLIVRE MERCADOL  OSASCO        BRA", -150.5, i, 3, "2026-12-17")
        c.execute("INSERT INTO user_rules(pattern, category) VALUES ('mercadolivre mercadol', 'Compras online')")
        # o estado da 0.13.3: o mesmo HD vinculado duas vezes (loja + valor e só a 1ª parcela)
        c.execute("INSERT INTO product_links(product, pattern, amount, category) VALUES "
                  "('HD', 'mercadolivre mercadol', 150.5, 'Compras online')")
        c.execute("INSERT INTO product_links(product, tx_id, category) VALUES ('HD', 'hd1', 'Compras online')")
        c.execute("INSERT INTO product_links(product, pattern, amount, category) VALUES "
                  "('Empréstimo a Ana', 'loja x', 10, 'Empréstimo concedido')")
        c.execute("DELETE FROM settings WHERE key='produtos_v1'")
    with db.session(path) as c:
        links = c.execute("SELECT product, purchase_key, store, channel, category FROM product_links ORDER BY id"
                          ).fetchall()
        assert [(r["product"], r["category"]) for r in links] == [("Empréstimo a Ana", "Empréstimo concedido"),
                                                                    ("HD", "Compra de produtos")]
        assert links[1]["purchase_key"].startswith("card|gold|1234|2026-12-17|3|")
        assert (links[1]["store"], links[1]["channel"]) == ("Mercado Livre", "Online")
        assert c.execute("SELECT category FROM user_rules").fetchone()[0] == "Compra de produtos"
        assert c.execute("SELECT COUNT(*) FROM transactions WHERE product='HD'").fetchone()[0] == 3


def test_card_names(conn):
    produtos.set_card_name(conn, "1234", "virtual Mercado Livre")
    assert produtos.card_names(conn) == {"1234": "virtual Mercado Livre"}
    produtos.set_card_name(conn, "1234", "")
    assert produtos.card_names(conn) == {}


def test_screen_opens_without_any_linked_purchase(tmp_path):
    """Instalação nova: sem compra vinculada, os cálculos da tela não podem quebrar (tabela vazia com tipos certos)."""
    with db.session(tmp_path / "vazio.db") as c:
        p = produtos.purchases(c, date(2026, 12, 20))
    assert p[p["bought"].dt.year == 2026].empty and p[~p["cancelled"].astype(bool)]["total"].sum() == 0
    assert produtos.paid_in_year(p, 2026, date(2026, 12, 20)) == 0
