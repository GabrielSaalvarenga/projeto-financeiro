"""Define a categoria de cada transação.

Ordem de prioridade (a primeira que decidir vence):
1. correção manual só daquele lançamento (transactions.manual_category)
2. regras criadas pelo usuário no painel (tabela user_rules)
3. regras padrão em rules.yaml
4. categoria sugerida pelo banco (Open Finance)
5. fallback: Pix enviado/recebido, Outros, Outras entradas
"""
from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache

import yaml

from .config import RULES_FILE


WITHDRAWAL = "Saque"               # dinheiro tirado da conta: não é gasto; o gasto são as partes dele (dinheiro.py)
UNASSIGNED = "Saque sem destino"   # só aparece nas telas: o que falta explicar de um saque (nunca é gravada)
OLD_WITHDRAWAL = "Saque antigo"    # só nas telas: saque anterior à data de início do controle, conta como gasto comum
CASH_ACCOUNT = "dinheiro"          # conta dos lançamentos em dinheiro físico
CHECK_ACCOUNT = "cheques"          # conta dos cheques recebidos e repassados (cheques.py)
OWN_ACCOUNTS = (CASH_ACCOUNT, CHECK_ACCOUNT)  # lançamentos feitos pelo dono, não pelo banco
BOUNCED_CHECK = "Cheque devolvido"  # só o app usa: a entrada de um cheque que voltou, fora das contas
# sempre à mão, mesmo numa instalação nova em que nenhum lançamento caiu nelas ainda
PERSON_PAYMENT = "Pagamento a pessoa"  # paguei alguém por algo genérico: é gasto (não confundir com Transferência interna)
BASE_CATEGORIES = {PERSON_PAYMENT, "Moradia", "Lazer", "Educação", "Viagem", "Presentes e doações"}


# só estas (e as de entrada criadas pelo dono) contam como renda; ver analytics.income
INCOME_CATEGORIES = {"Salário", "Mesada / ajuda de custos", "Outras entradas", "Pix recebido", "Venda recebida"}


def normalize(s: str | None) -> str:
    """Sem acento, minúsculo, só letras/números separados por um espaço."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


@lru_cache
def load_rules() -> dict:
    with open(RULES_FILE, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    data["_compiled"] = [(re.compile(r["match"], re.IGNORECASE), r["categoria"]) for r in data.get("regras", [])]
    return data


def non_spending() -> set[str]:
    return set(load_rules().get("nao_gasto", []))


def all_categories(conn=None) -> list[str]:
    rules = load_rules()
    cats = {c for _, c in rules["_compiled"]} | set(rules.get("pluggy", {}).values()) | set(rules.get("nao_gasto", []))
    cats |= set((rules.get("por_banco") or {}).values())
    cats |= {"Pix enviado", "Pix recebido", "Outros"} | BASE_CATEGORIES | INCOME_CATEGORIES
    cats.discard(BOUNCED_CHECK)  # só aparece quando existe algum
    if conn is not None:
        cats |= {r[0] for r in conn.execute("SELECT DISTINCT category FROM transactions WHERE category IS NOT NULL")}
        cats |= {r[0] for r in conn.execute("SELECT category FROM user_rules")}
        cats |= {r[0] for r in conn.execute("SELECT name FROM categories")}
    return sorted(cats, key=normalize)


def income_categories(conn) -> set[str]:
    return INCOME_CATEGORIES | {r[0] for r in conn.execute("SELECT name FROM categories WHERE kind='entrada'")}


def disabled_categories(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM categories WHERE active=0")}


def user_rules(conn) -> list[tuple[str, str]]:
    # padrões mais longos primeiro: "maria silva santos" vence "maria silva"
    return [(r["pattern"], r["category"]) for r in
            conn.execute("SELECT pattern, category FROM user_rules ORDER BY LENGTH(pattern) DESC")]


def categorize(description: str | None, counterparty: str | None, source_category: str | None, amount: float,
               custom: list[tuple[str, str]] | None = None, counterparty_ispb: str | None = None,
               operation: str | None = None) -> str:
    """`operation`: tipo da operação informado pelo banco no Open Finance (`operationType`); SAQUE é um saque.
    Só uma saída pode ser saque: o estorno de um saque é uma entrada comum."""
    rules = load_rules()
    text = f"{description or ''} {counterparty or ''}"
    norm = f" {normalize(text)} "
    for pattern, cat in custom or []:
        if f" {pattern} " in norm and not (cat == WITHDRAWAL and amount >= 0):
            return cat
    if operation == "SAQUE" and amount < 0:
        return WITHDRAWAL
    by_bank = {str(k): v for k, v in (rules.get("por_banco") or {}).items()}
    if counterparty_ispb and counterparty_ispb in by_bank:
        return by_bank[counterparty_ispb]
    for rx, cat in rules["_compiled"]:
        if rx.search(text) and not (cat == WITHDRAWAL and amount >= 0):
            return cat
    by_source = rules.get("pluggy", {}).get(source_category) if source_category else None
    if by_source and not (by_source == WITHDRAWAL and amount >= 0):
        return by_source
    return no_rule(text, amount)


def no_rule(text: str, amount: float) -> str:
    """Categoria de quem não caiu em nenhuma regra."""
    if amount > 0:
        return "Pix recebido" if "pix" in text.lower() else "Outras entradas"
    return "Pix enviado" if "pix" in text.lower() else "Outros"


def recategorize(conn, only_missing: bool = False) -> int:
    load_rules.cache_clear()
    custom = user_rules(conn)
    inv_inst = {i.lower() for i in (load_rules().get("contas_investimento") or [])}
    for a in conn.execute("SELECT id, institution FROM accounts"):
        conn.execute("UPDATE accounts SET force_category=? WHERE id=?",
                     ("Investimento" if (a["institution"] or "").lower() in inv_inst else None, a["id"]))
    sql = ("SELECT t.id, t.category, t.description, t.counterparty, t.source_category, t.amount, t.manual_category, "
           "t.counterparty_ispb, t.account_id, a.force_category, "
           "CASE WHEN json_valid(t.raw) THEN json_extract(t.raw, '$.operationType') END AS operation "
           "FROM transactions t LEFT JOIN accounts a ON a.id=t.account_id")
    if only_missing:
        sql += " WHERE t.category IS NULL"
    rows = conn.execute(sql).fetchall()
    # categoria desativada: as regras só a mantêm em quem já estava no app naquele momento
    keep = {c: {k[0] for k in conn.execute("SELECT tx_id FROM category_keep WHERE category=?", (c,))}
            for c in disabled_categories(conn)}
    lost = []
    for r in rows:
        cat = r["manual_category"] or r["force_category"] or categorize(r["description"], r["counterparty"], r["source_category"],
                                                 r["amount"], custom, r["counterparty_ispb"], r["operation"])
        if cat == WITHDRAWAL and r["account_id"] in OWN_ACCOUNTS:  # gasto em dinheiro nunca é, ele mesmo, um saque
            cat = "Outros"
        if cat in keep and not r["manual_category"] and r["id"] not in keep[cat]:
            cat = no_rule(f"{r['description'] or ''} {r['counterparty'] or ''}", r["amount"])
        if r["category"] == WITHDRAWAL and cat != WITHDRAWAL:
            lost.append((WITHDRAWAL, r["id"]))
        conn.execute("UPDATE transactions SET category=? WHERE id=?", (cat, r["id"]))
    apply_product_links(conn)
    if lost:  # saque cujo dinheiro já foi gasto continua saque, seja qual for a regra: senão contaria em dobro
        from . import dinheiro  # aqui para não criar import circular
        if dinheiro.balance(conn)["short"]:
            conn.executemany("UPDATE transactions SET category=? WHERE id=?", lost)
    return len(rows)


def set_manual(conn, tx_id: str, category: str) -> None:
    """Corrige só um lançamento."""
    conn.execute("UPDATE transactions SET manual_category=?, category=? WHERE id=?", (category, category, tx_id))


def set_tag(conn, tx_id: str, tag: str | None) -> None:
    """Subdivisão de um lançamento (vazio remove)."""
    conn.execute("UPDATE transactions SET tag=? WHERE id=?", ((tag or "").strip() or None, tx_id))


def set_comment(conn, tx_id: str, comment: str | None) -> None:
    """Comentário livre do dono num lançamento (vazio remove). Fica só no banco local."""
    conn.execute("UPDATE transactions SET comment=? WHERE id=?", ((comment or "").strip() or None, tx_id))


def all_tags(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT tag FROM transactions WHERE tag IS NOT NULL ORDER BY tag")]


def add_rule(conn, name: str, category: str) -> int:
    """Cria/atualiza regra 'sempre que aparecer este nome' e reaplica em tudo. Retorna nº de lançamentos afetados."""
    pattern = normalize(name)
    if not pattern:
        raise ValueError("nome vazio")
    conn.execute("INSERT INTO user_rules(pattern, category) VALUES (?,?) "
                 "ON CONFLICT(pattern) DO UPDATE SET category=excluded.category", (pattern, category))
    recategorize(conn)
    rows = conn.execute("SELECT description, counterparty FROM transactions WHERE manual_category IS NULL")
    return sum(f" {pattern} " in f" {normalize(f'{r[0] or ''} {r[1] or ''}')} " for r in rows)


def delete_rule(conn, pattern: str) -> None:
    conn.execute("DELETE FROM user_rules WHERE pattern=?", (pattern,))
    recategorize(conn)


def propagate_installment_tags(conn) -> int:
    """Parcela nova sem subdivisão herda a subdivisão das parcelas anteriores da mesma compra."""
    rows = conn.execute("""
        SELECT t.id, (SELECT p.tag FROM transactions p
                      WHERE p.tag IS NOT NULL AND p.account_id=t.account_id AND p.description=t.description
                        AND p.total_installments=t.total_installments AND p.installment_number<t.installment_number
                      ORDER BY p.installment_number DESC LIMIT 1) AS inherited
        FROM transactions t WHERE t.tag IS NULL AND t.total_installments IS NOT NULL""").fetchall()
    n = 0
    for r in rows:
        if r["inherited"]:
            conn.execute("UPDATE transactions SET tag=? WHERE id=?", (r["inherited"], r["id"]))
            n += 1
    return n


def store_pattern(description: str | None) -> str:
    """Sugestão de nome da loja: as 2 primeiras palavras da descrição ('amazon marketplace')."""
    return " ".join(normalize(description).split()[:2])


PRODUCT_CATEGORY = "Compra de produtos"
CANCELLED_CATEGORY = "Compra cancelada"  # compra desfeita e estornada: fica na tela Produtos, fora dos gastos


def purchase_key(tx_id: str, account_id: str | None, description: str | None, amount: float,
                 total_installments, raw: str | None) -> str:
    """Identifica a compra a que um lançamento pertence: todas as parcelas de uma compra têm a mesma chave.

    Cartão com dados da origem: conta + final do cartão + dia da compra + nº de parcelas + loja (as parcelas de
    uma compra repetem esses dados; o valor fica de fora porque a 1ª parcela às vezes difere em centavos).
    Parcelada sem esses dados: conta + loja + nº de parcelas + valor da parcela. À vista: o próprio lançamento."""
    store = store_pattern(description if isinstance(description, str) else None)
    try:
        total_installments = int(total_installments) if total_installments is not None else 0
    except (TypeError, ValueError):  # NaN vindo do pandas = sem parcelas
        total_installments = 0
    if raw is not None and not isinstance(raw, str):
        raw = None
    if total_installments > 1:
        meta = {}
        if raw:
            try:
                meta = (json.loads(raw) or {}).get("creditCardMetadata") or {}
            except (ValueError, AttributeError):
                meta = {}
        day = str(meta.get("purchaseDate") or "")[:10]
        if day:
            return f"card|{account_id}|{meta.get('cardNumber') or ''}|{day}|{int(total_installments)}|{store}"
        return f"inst|{account_id}|{store}|{int(total_installments)}|{abs(amount):.2f}"
    return f"tx|{tx_id}"


def apply_product_links(conn) -> int:
    """Marca cada lançamento com o produto vinculado e põe na categoria do vínculo.

    Vínculo de compra (purchase_key) pega todas as parcelas daquela compra, inclusive as que ainda vão chegar;
    vínculos antigos por "loja + valor" (usados pelos empréstimos) e por lançamento continuam valendo.
    Roda do zero a cada chamada, então apagar um vínculo desfaz a marca. Correção manual de categoria vence,
    menos para compra cancelada (o estorno já voltou: ela nunca conta como gasto)."""
    links = conn.execute("SELECT id, product, pattern, amount, tx_id, category, purchase_key, cancelled "
                         "FROM product_links ORDER BY (purchase_key IS NULL), id").fetchall()
    conn.execute("UPDATE transactions SET product=NULL, product_link_id=NULL, purchase_key=NULL "
                 "WHERE product IS NOT NULL OR product_link_id IS NOT NULL OR purchase_key IS NOT NULL")
    by_key = {ln["purchase_key"]: ln for ln in links if ln["purchase_key"]}
    others = [ln for ln in links if not ln["purchase_key"]]
    n = 0
    for t in conn.execute("SELECT id, account_id, description, counterparty, amount, manual_category, "
                          "total_installments, raw FROM transactions WHERE amount < 0").fetchall():
        key = purchase_key(t["id"], t["account_id"], t["description"], t["amount"], t["total_installments"], t["raw"])
        hit = by_key.get(key)
        if hit is None:
            norm = f" {normalize(f'{t['description'] or ''} {t['counterparty'] or ''}')} "
            for ln in others:  # o vínculo mais antigo vence
                if ln["tx_id"]:
                    ok = ln["tx_id"] == t["id"]
                else:
                    ok = bool(ln["pattern"]) and f" {ln['pattern']} " in norm and (
                        ln["amount"] is None or abs(abs(t["amount"]) - ln["amount"]) < 0.01)
                if ok:
                    hit = ln
                    break
        if hit is not None:
            if hit["cancelled"]:
                cat = CANCELLED_CATEGORY
            else:
                cat = t["manual_category"] or hit["category"] or PRODUCT_CATEGORY
            conn.execute("UPDATE transactions SET product=?, category=?, product_link_id=?, purchase_key=? "
                         "WHERE id=?", (hit["product"], cat, hit["id"], key, t["id"]))
            n += 1
    return n


def add_product_link(conn, product: str, *, pattern: str | None = None, amount: float | None = None,
                     tx_id: str | None = None, category: str = PRODUCT_CATEGORY) -> int:
    """Vincula produto a uma loja+valor (toda parcela igual) ou a um lançamento. Retorna nº de lançamentos marcados."""
    product = (product or "").strip()
    if not product:
        raise ValueError("nome do produto vazio")
    pattern = normalize(pattern) if pattern else None
    if not tx_id and not pattern:
        raise ValueError("informe a loja ou o lançamento")
    conn.execute("INSERT INTO product_links(product, pattern, amount, tx_id, category) VALUES (?,?,?,?,?)",
                 (product, pattern, round(abs(amount), 2) if amount is not None else None, tx_id, category))
    return apply_product_links(conn) and conn.execute("SELECT COUNT(*) FROM transactions WHERE product=?",
                                                      (product,)).fetchone()[0]


def delete_product_link(conn, link_id: int) -> None:
    conn.execute("DELETE FROM product_links WHERE id=?", (link_id,))
    recategorize(conn)
