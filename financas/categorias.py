"""Categorias: ver, criar e desativar, com entradas e saídas em listas separadas.

- **Saída** diz para onde o dinheiro foi; **entrada**, de onde veio. **Neutra** não conta como nenhuma das duas
  (transferência entre contas suas, fatura, investimento, empréstimo, saque).
- Dinheiro que entra numa categoria de saída é reembolso e abate aquele gasto; por isso ela continua disponível numa
  entrada, com o nome "Reembolso de ...".
- Desativar vale dali para a frente: a categoria some das listas e as regras automáticas deixam de usá-la em
  lançamentos novos. O que já estava no app fica como está: `category_keep` guarda quais lançamentos existiam naquele
  momento, então nem reaplicar as regras muda o passado.
- As categorias de que o próprio app depende não podem ser desativadas (`protected`).
"""
from __future__ import annotations

from . import categorize as cz

OUT, IN, NEUTRAL = "saida", "entrada", "neutra"
KIND_NAMES = {OUT: "Saída", IN: "Entrada", NEUTRAL: "Neutra"}
_USED_BY_APP = {"Outros", "Outras entradas", "Pix enviado", "Pix recebido", "Venda recebida", "Salário",
                "Compra de produtos", "Energia (Cemig)", "Água (Cesama)"}
_WRONG_WAY = {IN: {"Pix enviado", "Empréstimo concedido", cz.WITHDRAWAL}, OUT: {"Empréstimo recebido"}}


class Invalid(ValueError):
    """Pedido recusado (a mensagem explica ao dono)."""


def kind(conn, name: str) -> str:
    if name in cz.non_spending():
        return NEUTRAL
    return IN if name in cz.income_categories(conn) else OUT


def protected(name: str) -> bool:
    return name in cz.non_spending() or name in _USED_BY_APP


def find(conn, name: str) -> str | None:
    """A categoria com este nome, sem ligar para acento e maiúscula (inclusive desativada)."""
    key = cz.normalize(name)
    return next((c for c in cz.all_categories(conn) if cz.normalize(c) == key), None) if key else None


def available(conn, direction: str) -> list[str]:
    """As categorias ativas de um tipo (saida | entrada | neutra), em ordem alfabética."""
    off = cz.disabled_categories(conn)
    return [c for c in cz.all_categories(conn) if c not in off and kind(conn, c) == direction]


def options(conn, amount: float, current: str | None = None) -> list[str]:
    """O que pode ser escolhido para um lançamento: primeiro o tipo certo para o sentido dele, depois as neutras e,
    numa entrada, as de saída (reembolso). A categoria atual fica sempre, mesmo desativada."""
    way = IN if amount > 0 else OUT
    out = available(conn, way) + available(conn, NEUTRAL) + (available(conn, OUT) if way == IN else [])
    out = [c for c in out if c not in _WRONG_WAY[way] and c != cz.BOUNCED_CHECK]
    return out if current is None or current in out else [current] + out


def label(conn, name: str, amount: float) -> str:
    text = f"Reembolso de {name}" if amount > 0 and kind(conn, name) == OUT else name
    return text + (" (desativada)" if name in cz.disabled_categories(conn) else "")


def create(conn, name: str, direction: str) -> str:
    name = " ".join((name or "").split())
    if not cz.normalize(name):
        raise Invalid("Informe o nome da categoria.")
    if len(name) > 50:
        raise Invalid("Nome muito longo: use até 50 letras.")
    if direction not in (OUT, IN):
        raise Invalid("Escolha se a categoria é de saída ou de entrada.")
    if cz.normalize(name) in {cz.normalize(x) for x in (cz.UNASSIGNED, cz.OLD_WITHDRAWAL, cz.BOUNCED_CHECK)}:
        raise Invalid(f"“{name}” é um nome reservado do app.")
    old = find(conn, name)
    if old:
        off = old in cz.disabled_categories(conn)
        raise Invalid(f"“{old}” já existe ({KIND_NAMES[kind(conn, old)].lower()})"
                      + (", mas está desativada. Reative em vez de criar outra." if off else "."))
    conn.execute("INSERT INTO categories(name, kind, custom) VALUES (?,?,1)", (name, direction))
    return name


def disable(conn, name: str) -> None:
    if protected(name):
        raise Invalid(f"“{name}” é usada pelo próprio app e não pode ser desativada.")
    if name not in cz.all_categories(conn):
        raise Invalid("Categoria não encontrada.")
    conn.execute("INSERT INTO categories(name, kind, active) VALUES (?,?,0) ON CONFLICT(name) DO UPDATE SET active=0",
                 (name, kind(conn, name)))
    conn.execute("DELETE FROM category_keep WHERE category=?", (name,))
    conn.execute("INSERT INTO category_keep(category, tx_id) SELECT ?, id FROM transactions", (name,))


def enable(conn, name: str) -> None:
    """Volta às listas e às regras. Os lançamentos que chegaram enquanto estava desativada não são tocados aqui."""
    conn.execute("UPDATE categories SET active=1 WHERE name=?", (name,))
    conn.execute("DELETE FROM category_keep WHERE category=?", (name,))


def usage(conn) -> dict[str, dict]:
    """Por categoria: quantos lançamentos, a data do último e quantas regras "sempre que aparecer" apontam para ela."""
    out = {r["category"]: {"n": r["n"], "last": r["last"], "rules": 0} for r in conn.execute(
        "SELECT category, COUNT(*) AS n, MAX(date) AS last FROM transactions WHERE category IS NOT NULL GROUP BY category")}
    for r in conn.execute("SELECT category, COUNT(*) AS n FROM user_rules GROUP BY category"):
        out.setdefault(r["category"], {"n": 0, "last": None, "rules": 0})["rules"] = r["n"]
    return out


def can_delete(conn, name: str) -> bool:
    """Só uma categoria criada pelo dono e nunca usada (nome digitado errado, por exemplo)."""
    return (conn.execute("SELECT 1 FROM categories WHERE name=? AND custom=1", (name,)).fetchone() is not None
            and not any(conn.execute(f"SELECT 1 FROM {t} WHERE {c}=? LIMIT 1", (name,)).fetchone() for t, c in (
                ("transactions", "category"), ("transactions", "manual_category"), ("user_rules", "category"),
                ("product_links", "category"), ("category_changes", "old_manual"), ("category_changes", "old_rule"))))


def delete(conn, name: str) -> None:
    if not can_delete(conn, name):
        raise Invalid("Só dá para apagar uma categoria criada por você e ainda sem uso. Desative em vez de apagar.")
    conn.execute("DELETE FROM category_keep WHERE category=?", (name,))
    conn.execute("DELETE FROM categories WHERE name=?", (name,))
