"""Produtos: cada compra (com todas as parcelas) ligada a um produto, com loja, tipo de local, total e parcelas.

Uma compra é identificada por `categorize.purchase_key`, e cada compra tem no máximo um produto: vincular de
novo substitui o vínculo anterior (antes era possível vincular a mesma compra duas vezes). Compra cancelada e
estornada continua listada, mas vai para a categoria "Compra cancelada", que não conta como gasto.
"""
from __future__ import annotations

import json
from datetime import date

import pandas as pd

from . import categorize as cz

CHANNELS = ["Online", "Loja física", "Particular"]
OLD_ONLINE = "Compras online"  # nome antigo da categoria (até a 0.13.3)
_MIGRATED = "produtos_v1"

# nomes de loja como o dono lê, a partir do que vem na descrição do banco
_KNOWN_STORES = [("mercadolivre", "Mercado Livre"), ("mercado livre", "Mercado Livre"), ("ebazar", "Mercado Livre"),
                 ("mercado pago", "Mercado Livre"), ("mercadopago", "Mercado Livre"), ("amazon", "Amazon"),
                 ("aliexpress", "AliExpress"), ("shopee", "Shopee"), ("magalu", "Magalu"), ("fnac", "FNAC")]


def guess_store(description: str | None, counterparty: str | None = None) -> str:
    norm = f" {cz.normalize(f'{description or ''} {counterparty or ''}')} "
    for key, name in _KNOWN_STORES:
        if key in norm:
            return name
    return cz.store_pattern(description).title()


def ready(conn) -> bool:
    """Banco já tem os campos da tela Produtos (um backup antigo aberto só para ver pode não ter)."""
    return "purchase_key" in {r[1] for r in conn.execute("PRAGMA table_info(product_links)")} and \
        "product_link_id" in {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}


def migrate(conn) -> None:
    """Uma vez só: "Compras online" vira "Compra de produtos" e os vínculos antigos de produto ("loja + valor" ou
    um lançamento) viram um vínculo por compra. Vínculos de empréstimo não mudam."""
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (_MIGRATED,)).fetchone():
        return
    have = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
    if not {"counterparty", "total_installments", "raw", "account_id"} <= have:
        return  # banco antigo demais (sem os campos da origem): não há vínculo de compra para converter
    for table, col in (("transactions", "category"), ("transactions", "manual_category"),
                       ("user_rules", "category"), ("product_links", "category")):
        conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (cz.PRODUCT_CATEGORY, OLD_ONLINE))
    cz.apply_product_links(conn)
    old = conn.execute("SELECT * FROM product_links WHERE purchase_key IS NULL AND category=? ORDER BY id",
                       (cz.PRODUCT_CATEGORY,)).fetchall()
    taken = {r[0] for r in conn.execute("SELECT purchase_key FROM product_links WHERE purchase_key IS NOT NULL")}
    for ln in old:
        txs = conn.execute("SELECT DISTINCT purchase_key, description, counterparty FROM transactions "
                           "WHERE product_link_id=?", (ln["id"],)).fetchall()
        for t in txs:
            if t["purchase_key"] in taken:  # a mesma compra vinculada duas vezes: fica só a primeira
                continue
            taken.add(t["purchase_key"])
            conn.execute("INSERT INTO product_links(product, category, purchase_key, store, channel, created_at) "
                         "VALUES (?,?,?,?,?,?)", (ln["product"], ln["category"], t["purchase_key"],
                                                  guess_store(t["description"], t["counterparty"]), "Online",
                                                  ln["created_at"]))
        conn.execute("DELETE FROM product_links WHERE id=?", (ln["id"],))
    conn.execute("INSERT INTO settings(key, value) VALUES (?, '1')", (_MIGRATED,))
    cz.recategorize(conn)


def key_of(conn, tx_id: str) -> str:
    t = conn.execute("SELECT id, account_id, description, amount, total_installments, raw FROM transactions "
                     "WHERE id=?", (tx_id,)).fetchone()
    if t is None:
        raise ValueError("lançamento não encontrado")
    return cz.purchase_key(t["id"], t["account_id"], t["description"], t["amount"], t["total_installments"], t["raw"])


def current(conn, tx_id: str):
    """O vínculo de compra que já vale para este lançamento (None se ainda não tem)."""
    return conn.execute("SELECT * FROM product_links WHERE purchase_key=?", (key_of(conn, tx_id),)).fetchone()


def link(conn, tx_id: str, product: str, store: str, channel: str, *, category: str = cz.PRODUCT_CATEGORY,
         cancelled: bool = False) -> tuple[int, list[dict]]:
    """Liga a compra deste lançamento (todas as parcelas) a um produto. Substitui o vínculo que a compra já tinha,
    inclusive vínculo antigo por "loja + valor" ou por lançamento que pegava as parcelas dela.
    Retorna (id do vínculo novo, vínculos substituídos — para o Desfazer)."""
    product = " ".join((product or "").split())
    if not product:
        raise ValueError("nome do produto vazio")
    if channel not in CHANNELS:
        raise ValueError("tipo de local inválido")
    key = key_of(conn, tx_id)
    # vínculos que hoje marcam alguma parcela desta compra (o de compra e os antigos de produto)
    ids = {r[0] for r in conn.execute("SELECT id FROM product_links WHERE purchase_key=?", (key,))}
    ids |= {r[0] for r in conn.execute(
        "SELECT DISTINCT t.product_link_id FROM transactions t JOIN product_links l ON l.id=t.product_link_id "
        "WHERE t.purchase_key=? AND l.category<>'Empréstimo concedido'", (key,))}
    replaced = [dict(r) for r in conn.execute(
        f"SELECT * FROM product_links WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))] if ids else []
    for r in replaced:
        conn.execute("DELETE FROM product_links WHERE id=?", (r["id"],))
    cur = conn.execute("INSERT INTO product_links(product, category, purchase_key, store, channel, cancelled) "
                       "VALUES (?,?,?,?,?,?)", (product, category, key, " ".join((store or "").split()) or None,
                                                channel, int(bool(cancelled))))
    cz.recategorize(conn)
    return cur.lastrowid, replaced


def unlink(conn, link_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM product_links WHERE id=?", (link_id,)).fetchone()
    if r is None:
        return None
    conn.execute("DELETE FROM product_links WHERE id=?", (link_id,))
    cz.recategorize(conn)
    return dict(r)


def restore(conn, rows: list[dict]) -> None:
    """Põe de volta vínculos apagados (Desfazer), com o mesmo id."""
    for r in rows:
        cols = [c for c in r if c in {"id", "product", "pattern", "amount", "tx_id", "category", "created_at",
                                       "purchase_key", "store", "channel", "cancelled"}]
        conn.execute(f"INSERT OR REPLACE INTO product_links({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                     tuple(r[c] for c in cols))


# ------------------------------------------------------------------ a tabela da tela Produtos

def _no_purchases(cols: list[str]) -> pd.DataFrame:
    """Tabela vazia com os tipos certos: sem isto, a tela Produtos quebrava para quem ainda não vinculou nenhuma compra
    (coluna vazia sem tipo de data não aceita `.dt`)."""
    num = dict.fromkeys(("total", "paid_value", "remaining", "parcel"), "float64")
    return pd.DataFrame(columns=cols).astype({"bought": "datetime64[ns]", "cancelled": bool, **num})


def purchases(conn, today: date | None = None) -> pd.DataFrame:
    """Uma linha por compra vinculada, com total, parcelas pagas e o que falta.

    Total = parcelas conhecidas + parcelas que o banco ainda não mandou (pelo valor da última). Pagas = a maior
    parcela com data até hoje (as anteriores ao histórico do app contam como pagas)."""
    today = today or date.today()
    cols = ["link_id", "product", "store", "channel", "cancelled", "bought", "total", "installments", "paid_n",
            "paid_value", "remaining", "parcel", "first_tx", "rows"]
    if not ready(conn):
        return _no_purchases(cols)
    tx = pd.read_sql(
        "SELECT l.id AS link_id, l.product, l.store, l.channel, l.cancelled, t.id, t.date, t.amount, t.description, "
        "t.counterparty, t.payment_method, t.installment_number, t.total_installments, t.category, "
        "a.institution, a.type AS account_type, a.name AS account_name, "
        "CASE WHEN json_valid(t.raw) THEN json_extract(t.raw, '$.creditCardMetadata.cardNumber') END AS card_tail, "
        "CASE WHEN json_valid(t.raw) THEN json_extract(t.raw, '$.creditCardMetadata.purchaseDate') END AS bought "
        "FROM product_links l JOIN transactions t ON t.product_link_id = l.id "
        "LEFT JOIN accounts a ON a.id = t.account_id WHERE l.purchase_key IS NOT NULL", conn, parse_dates=["date"])
    if tx.empty:
        return _no_purchases(cols)
    tx["value"] = -tx["amount"]
    tx["card_tail"] = tx["card_tail"].map(lambda v: "".join(ch for ch in str(v or "") if ch.isdigit())[-4:])
    ts_today = pd.Timestamp(today)
    out = []
    for lid, g in tx.groupby("link_id"):
        g = g.sort_values(["installment_number", "date"], na_position="first")
        n = int(g["total_installments"].max()) if g["total_installments"].notna().any() else 1
        bought = pd.to_datetime(g["bought"].dropna().min()[:10]) if g["bought"].notna().any() else g["date"].min()
        if n > 1:
            nums = g.dropna(subset=["installment_number"]).drop_duplicates("installment_number")
            parcel = float(nums["value"].iloc[-1])
            missing = n - len(nums)
            total = float(nums["value"].sum()) + missing * parcel
            past = nums[nums["date"] <= ts_today]
            paid_n = int(past["installment_number"].max()) if not past.empty else 0
            future_known = float(nums.loc[nums["date"] > ts_today, "value"].sum())
            remaining = future_known + (n - int(nums["installment_number"].max())) * parcel
        else:
            parcel = total = float(g["value"].sum())
            paid_n = int((g["date"] <= ts_today).any())
            remaining = 0.0 if paid_n else total
        out.append({"link_id": int(lid), "product": g["product"].iloc[0], "store": g["store"].iloc[0],
                    "channel": g["channel"].iloc[0], "cancelled": bool(g["cancelled"].iloc[0]),
                    "bought": bought.normalize(), "total": round(total, 2), "installments": n, "paid_n": paid_n,
                    "paid_value": round(total - remaining, 2), "remaining": round(remaining, 2), "parcel": parcel,
                    "first_tx": g.iloc[0], "rows": g})
    return pd.DataFrame(out, columns=cols).sort_values("bought", ascending=False).reset_index(drop=True)


def paid_in_year(p: pd.DataFrame, year: int, today: date | None = None) -> float:
    """Quanto saiu no ano com as compras (parcelas com data no ano, até hoje), sem as canceladas."""
    today = pd.Timestamp(today or date.today())
    tot = 0.0
    for r in p[~p["cancelled"]].itertuples():
        g = r.rows
        tot += float(g.loc[(g["date"].dt.year == year) & (g["date"] <= today), "value"].sum())
    return tot


def installment_text(r) -> str:
    if r.installments <= 1:
        return "à vista"
    if r.cancelled:
        return f"{r.installments}x"
    if r.paid_n >= r.installments:
        return f"{r.installments}x · quitada"
    return f"{r.paid_n} de {r.installments} pagas"


def card_names(conn) -> dict[str, str]:
    try:
        raw = conn.execute("SELECT value FROM settings WHERE key='card_names'").fetchone()
        return {str(k): str(v) for k, v in json.loads(raw[0] if raw else "{}").items() if str(v).strip()}
    except (ValueError, TypeError):
        return {}


def set_card_name(conn, tail: str, name: str) -> None:
    names = card_names(conn)
    tail = "".join(ch for ch in str(tail) if ch.isdigit())[-4:]
    if not tail:
        raise ValueError("final do cartão inválido")
    if (name or "").strip():
        names[tail] = " ".join(name.split())
    else:
        names.pop(tail, None)
    conn.execute("INSERT INTO settings(key, value) VALUES ('card_names', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(names, ensure_ascii=False),))
