"""Histórico das correções de categoria, com "Desfazer", e as travas contra correção errada.

Toda mudança de categoria feita pelo dono passa por aqui e fica gravada em `category_changes` com o estado de
antes. "Desfazer" devolve exatamente esse estado, sem precisar voltar um backup inteiro:
- lancamento: a correção manual de um lançamento (ou a volta dele à categoria automática);
- regra: "sempre que aparecer este nome" criada ou trocada;
- emprestimo: uma saída registrada como empréstimo concedido (desfazer apaga o empréstimo e devolve a saída);
- produto: uma compra ligada a um produto, ou desligada (desfazer volta o vínculo que existia antes).
"""
from __future__ import annotations

import json

from . import categorias
from . import categorize as cz
from . import dinheiro
from . import produtos

INVESTMENT = "Investimento"
LOAN = "Empréstimo concedido"

SCHEMA = """
CREATE TABLE IF NOT EXISTS category_changes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           TEXT DEFAULT CURRENT_TIMESTAMP,
    kind         TEXT NOT NULL,        -- lancamento | regra | emprestimo | produto
    tx_id        TEXT,                 -- lançamento corrigido (lancamento/emprestimo)
    label        TEXT,                 -- data · descrição · valor, para mostrar mesmo se o lançamento sumir
    pattern      TEXT,                 -- regra: nome normalizado
    old_category TEXT,                 -- categoria que aparecia antes
    old_manual   TEXT,                 -- lancamento/emprestimo: correção manual de antes (NULL = automática)
    old_rule     TEXT,                 -- regra: categoria anterior da regra (NULL = regra não existia)
    new_category TEXT,                 -- categoria escolhida (NULL = voltou à automática)
    extra        TEXT,                 -- emprestimo: {"loan_id": .., "links": [..]}
    undone_at    TEXT
);
"""


def ensure(conn) -> None:
    conn.executescript(SCHEMA)


class Blocked(ValueError):
    """Correção recusada por uma trava (a mensagem explica ao dono)."""


def is_spending(conn, tx_id: str) -> bool:
    """Saída que conta como gasto pela categoria automática (regras/banco), ignorando a correção manual atual."""
    r = conn.execute("SELECT t.description, t.counterparty, t.source_category, t.amount, t.counterparty_ispb, "
                     "a.force_category, CASE WHEN json_valid(t.raw) THEN json_extract(t.raw, '$.operationType') END AS operation "
                     "FROM transactions t LEFT JOIN accounts a ON a.id=t.account_id WHERE t.id=?",
                     (tx_id,)).fetchone()
    if r is None or r["amount"] >= 0:
        return False
    auto = r["force_category"] or cz.categorize(r["description"], r["counterparty"], r["source_category"],
                                                r["amount"], cz.user_rules(conn), r["counterparty_ispb"], r["operation"])
    return auto not in cz.non_spending() or auto == cz.WITHDRAWAL


def allowed_categories(conn, tx_id: str, cats: list[str]) -> list[str]:
    """Categorias que podem ser escolhidas para este lançamento: um gasto nunca vira Investimento, e só uma saída
    da conta ou do cartão pode ser Saque. Entradas e saídas têm listas separadas e as desativadas ficam de fora; a
    categoria atual aparece sempre."""
    t = conn.execute("SELECT amount, category FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if t is not None:
        have = set(cats)
        cats = [c for c in categorias.options(conn, t["amount"], t["category"]) if c in have]
    spending, withdrawal = is_spending(conn, tx_id), can_be_withdrawal(conn, tx_id)
    return [c for c in cats if not (c == INVESTMENT and spending) and not (c == cz.WITHDRAWAL and not withdrawal)]


def can_be_withdrawal(conn, tx_id: str) -> bool:
    r = conn.execute("SELECT amount, account_id FROM transactions WHERE id=?", (tx_id,)).fetchone()
    return r is not None and r["amount"] < 0 and r["account_id"] not in cz.OWN_ACCOUNTS


def _spent(conn, tx_id: str) -> bool:
    """É um saque (ou dinheiro recebido) de que algum gasto já lançado depende?"""
    return dinheiro.is_needed(conn, tx_id)


_SPENT_MSG = ("O dinheiro deste saque já foi usado em gastos lançados. Apague antes esses gastos (em Gastos → Dinheiro "
              "físico) para mudar a categoria.")


def _check_cheque(conn, tx_id: str, category: str | None) -> None:
    """O crédito (ou a devolução) ligado a um cheque fica neutro, e a entrada de um cheque devolvido, desfeita."""
    if category != "Transferência interna" and conn.execute(
            "SELECT 1 FROM cheques WHERE bank_tx_id=? OR return_tx_id=?", (tx_id, tx_id)).fetchone():
        raise Blocked("Este lançamento está ligado a um cheque depositado. Desfaça o depósito em **Cheques** para mudar.")
    now = _state(conn, tx_id)
    if category == cz.BOUNCED_CHECK or (now is not None and now["category"] == cz.BOUNCED_CHECK):
        raise Blocked(f"**{cz.BOUNCED_CHECK}** é controlada pela tela **Cheques**.")


def check(conn, tx_id: str, category: str | None) -> None:
    _check_cheque(conn, tx_id, category)
    if category == INVESTMENT and is_spending(conn, tx_id):
        raise Blocked("Um gasto não pode ir para **Investimento**. Se o dinheiro foi emprestado a alguém, escolha "
                      f"**{LOAN}**; se foi para uma conta sua, **Transferência interna**.")
    t = conn.execute("SELECT amount, category FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if category and t is not None and category != t["category"]:
        _check_active(conn, category)
        if t["amount"] < 0 and categorias.kind(conn, category) == categorias.IN:
            raise Blocked(f"**{category}** é uma categoria de entrada e este lançamento é uma saída.")
    if category == cz.WITHDRAWAL and not can_be_withdrawal(conn, tx_id):
        raise Blocked("Só uma saída da conta ou do cartão pode ser marcada como **Saque**.")
    if t is not None and t["category"] == cz.WITHDRAWAL and category != cz.WITHDRAWAL and _spent(conn, tx_id):
        raise Blocked(_SPENT_MSG)


def _check_active(conn, category: str) -> None:
    if category in cz.disabled_categories(conn):
        raise Blocked(f"**{category}** está desativada. Para usar de novo, reative em Configurações → Categorias.")


def _label(conn, tx_id: str) -> str:
    r = conn.execute("SELECT date, description, counterparty, amount FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if r is None:
        return tx_id
    d = r["date"] or ""
    d = f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 else d
    v = f"R$ {abs(r['amount']):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return " · ".join(x for x in (d, " ".join((r["counterparty"] or r["description"] or "").split()), v) if x)


def _state(conn, tx_id: str):
    return conn.execute("SELECT category, manual_category FROM transactions WHERE id=?", (tx_id,)).fetchone()


def set_category(conn, tx_id: str, category: str | None) -> int:
    """Corrige um lançamento (None = voltar à categoria automática) e grava no histórico. Retorna o id do registro."""
    check(conn, tx_id, category)
    old = _state(conn, tx_id)
    if old is None:
        raise Blocked("Lançamento não encontrado.")
    if category is None:
        conn.execute("UPDATE transactions SET manual_category=NULL WHERE id=?", (tx_id,))
        cz.recategorize(conn)
    else:
        cz.set_manual(conn, tx_id, category)
    cur = conn.execute("INSERT INTO category_changes(kind, tx_id, label, old_category, old_manual, new_category) "
                       "VALUES ('lancamento',?,?,?,?,?)",
                       (tx_id, _label(conn, tx_id), old["category"], old["manual_category"], category))
    return cur.lastrowid


def set_rule(conn, name: str, category: str, tx_id: str | None = None) -> tuple[int, int]:
    """Cria/troca a regra "sempre que aparecer este nome" e grava no histórico. Retorna (nº de lançamentos, id)."""
    if tx_id:
        check(conn, tx_id, category)
    _check_active(conn, category)  # a regra vale para os próximos, mesmo que este lançamento já esteja nela
    pattern = cz.normalize(name)
    prev = conn.execute("SELECT category FROM user_rules WHERE pattern=?", (pattern,)).fetchone()
    n = cz.add_rule(conn, name, category)
    cur = conn.execute("INSERT INTO category_changes(kind, tx_id, label, pattern, old_rule, new_category) "
                       "VALUES ('regra',?,?,?,?,?)",
                       (tx_id, f"Regra: {pattern}", pattern, prev["category"] if prev else None, category))
    return n, cur.lastrowid


def log_loan(conn, tx_id: str, loan_id: int, old_category: str | None, old_manual: str | None,
             links: list[int] | None = None) -> int:
    """Chamado logo depois de registrar um empréstimo a partir de uma saída."""
    cur = conn.execute("INSERT INTO category_changes(kind, tx_id, label, old_category, old_manual, new_category, extra) "
                       "VALUES ('emprestimo',?,?,?,?,?,?)",
                       (tx_id, _label(conn, tx_id), old_category, old_manual, LOAN,
                        json.dumps({"loan_id": loan_id, "links": links or []})))
    return cur.lastrowid


def log_product(conn, tx_id: str, old_category: str | None, new_link: int | None, replaced: list[dict]) -> int:
    """Chamado logo depois de ligar (new_link) ou desligar (new_link=None) uma compra de um produto."""
    new = conn.execute("SELECT category FROM transactions WHERE id=?", (tx_id,)).fetchone()
    name = conn.execute("SELECT product FROM product_links WHERE id=?", (new_link,)).fetchone() if new_link else None
    before = ", ".join(sorted({r.get("product") or "" for r in replaced} - {""}))
    cur = conn.execute("INSERT INTO category_changes(kind, tx_id, label, old_category, new_category, extra) "
                       "VALUES ('produto',?,?,?,?,?)",
                       (tx_id, _label(conn, tx_id), old_category, new["category"] if new else None,
                        json.dumps({"link": new_link, "replaced": replaced, "product": name[0] if name else None,
                                   "before": before or None}, ensure_ascii=False, default=str)))
    return cur.lastrowid


def history(conn, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM category_changes ORDER BY id DESC LIMIT ?", (limit,))]


def undo(conn, change_id: int) -> str:
    """Desfaz uma correção. Só a mais recente de cada lançamento/regra pode ser desfeita (senão desfaria por cima
    de uma correção posterior). Retorna a mensagem para o dono; levanta Blocked se não der."""
    c = conn.execute("SELECT * FROM category_changes WHERE id=?", (change_id,)).fetchone()
    if c is None:
        raise Blocked("Correção não encontrada.")
    if c["undone_at"]:
        raise Blocked("Essa correção já foi desfeita.")
    key, val = ("pattern", c["pattern"]) if c["kind"] == "regra" else ("tx_id", c["tx_id"])
    same = "kind='regra'" if c["kind"] == "regra" else "kind<>'regra'"
    later = conn.execute(f"SELECT 1 FROM category_changes WHERE {key}=? AND {same} AND id>? AND undone_at IS NULL",
                         (val, change_id)).fetchone()
    if later:
        raise Blocked("Este lançamento foi corrigido de novo depois. Desfaça antes a correção mais recente.")
    old_cat = c["old_category"] or "categoria automática"
    if c["kind"] == "regra":
        if c["old_rule"] is None:
            conn.execute("DELETE FROM user_rules WHERE pattern=?", (c["pattern"],))
            msg = f"Regra **{c['pattern']}** apagada."
        else:
            conn.execute("UPDATE user_rules SET category=? WHERE pattern=?", (c["old_rule"], c["pattern"]))
            msg = f"Regra **{c['pattern']}** voltou para **{c['old_rule']}**."
        cz.recategorize(conn)
    else:
        if _state(conn, c["tx_id"]) is None:
            raise Blocked("O lançamento não existe mais no banco.")
        _check_cheque(conn, c["tx_id"], None)
        if _spent(conn, c["tx_id"]):
            raise Blocked(_SPENT_MSG)
        if c["kind"] == "produto":
            extra = json.loads(c["extra"] or "{}")
            now = produtos.current(conn, c["tx_id"])
            if now is not None and now["id"] != extra.get("link"):
                raise Blocked("Esta compra foi vinculada de novo depois. Desfaça antes o vínculo mais recente.")
            if extra.get("link"):
                conn.execute("DELETE FROM product_links WHERE id=?", (extra["link"],))
            produtos.restore(conn, extra.get("replaced") or [])
            cz.recategorize(conn)
            conn.execute("UPDATE category_changes SET undone_at=CURRENT_TIMESTAMP WHERE id=?", (change_id,))
            return "Vínculo de produto desfeito: a compra voltou a como estava."
        if c["kind"] == "emprestimo":
            extra = json.loads(c["extra"] or "{}")
            loan_id = extra.get("loan_id")
            if conn.execute("SELECT 1 FROM loan_payments WHERE loan_id=?", (loan_id,)).fetchone():
                raise Blocked("Esse empréstimo já tem pagamentos registrados. Apague os pagamentos em Empréstimos e "
                              "vendas antes de desfazer.")
            conn.execute("DELETE FROM loan_schedule WHERE loan_id=?", (loan_id,))
            conn.execute("DELETE FROM loans WHERE id=?", (loan_id,))
            for link in extra.get("links") or []:
                conn.execute("DELETE FROM product_links WHERE id=?", (link,))
        conn.execute("UPDATE transactions SET manual_category=? WHERE id=?", (c["old_manual"], c["tx_id"]))
        if c["old_manual"]:
            conn.execute("UPDATE transactions SET category=? WHERE id=?", (c["old_manual"], c["tx_id"]))
        cz.recategorize(conn)
        now = _state(conn, c["tx_id"])["category"]
        msg = (("Empréstimo apagado e " if c["kind"] == "emprestimo" else "")
               + f"lançamento de volta para **{now}**" + ("" if now == old_cat else f" (antes: {old_cat})") + ".")
        msg = msg[0].upper() + msg[1:]
    conn.execute("UPDATE category_changes SET undone_at=CURRENT_TIMESTAMP WHERE id=?", (change_id,))
    return msg


def describe(c: dict) -> str:
    """Uma linha legível: o que mudou."""
    new = c["new_category"] or "categoria automática"
    if c["kind"] == "regra":
        return f"{c['old_rule'] or 'sem regra'} → {new} (sempre que aparecer o nome)"
    if c["kind"] == "emprestimo":
        return f"{c['old_category'] or '—'} → empréstimo concedido"
    if c["kind"] == "produto":
        extra = json.loads(c.get("extra") or "{}")
        if not extra.get("link"):
            return f"produto {extra.get('before') or ''} desvinculado da compra".replace("  ", " ")
        what = f"produto {extra.get('product')}" if extra.get("product") else "produto da compra"
        if extra.get("before") and extra.get("before") != extra.get("product"):
            what += f" (antes: {extra['before']})"
        if c["old_category"] != c["new_category"]:
            what = f"{c['old_category'] or '—'} → {c['new_category'] or '—'} · {what}"
        return what
    return f"{c['old_category'] or '—'} → {new}"
