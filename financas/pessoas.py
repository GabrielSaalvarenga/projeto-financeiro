"""Ficha de pessoas: uma lista só (tabela `people`), usada em entradas, saídas, vendas e empréstimos.

Por enquanto a ficha tem só o nome completo (mais o nome no Pix, que os empréstimos já usavam). O cuidado aqui é não
deixar a mesma pessoa entrar duas vezes: acento, maiúscula e espaço não diferenciam ninguém, e quem digita "Fulano
Ciclano" quando já existe "Fulano" recebe a sugestão antes de criar outra ficha.
"""
from __future__ import annotations

from difflib import SequenceMatcher

from .categorize import BOUNCED_CHECK, CHECK_ACCOUNT, normalize

_LINK_WORDS = {"de", "da", "do", "das", "dos", "e"}


class Invalid(ValueError):
    """Pedido recusado (a mensagem explica ao dono)."""


def clean(name: str | None) -> str:
    return " ".join((name or "").split())


def _tokens(name: str) -> list[str]:
    return [t for t in normalize(name).split() if t not in _LINK_WORDS]


def everyone(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name, match_name FROM people ORDER BY name COLLATE NOCASE")]


def find(conn, name: str) -> dict | None:
    """A pessoa com este nome, sem ligar para acento, maiúscula e espaço."""
    key = normalize(name)
    return next((p for p in everyone(conn) if normalize(p["name"]) == key), None) if key else None


def _sound(w: str) -> str:
    """Grafias do mesmo nome: Luís/Luiz, Thiago/Tiago, Sophia/Sofia, Mª/Maria, Anna/Ana."""
    w = "maria" if w == "ma" else w
    for a, b in (("ph", "f"), ("h", ""), ("z", "s"), ("y", "i"), ("w", "v"), ("k", "c")):
        w = w.replace(a, b)
    return "".join(c for i, c in enumerate(w) if i == 0 or c != w[i - 1])


def _same_word(a: str, b: str) -> bool:
    if len(a) == 1 or len(b) == 1:  # inicial: "João S." pode ser "João Silva"
        return a[0] == b[0]
    return _sound(a) == _sound(b) or SequenceMatcher(None, a, b).ratio() >= 0.8  # erro de digitação: "Glauber" / "Glaubre"


def looks_like(a: str, b: str) -> bool:
    """Podem ser a mesma pessoa: todas as palavras do nome mais curto aparecem, na ordem, no mais longo.
    "Fulano" ~ "Fulano Ciclano"; "João Silva" e "João Souza" não."""
    short, long_ = sorted((_tokens(a), _tokens(b)), key=len)
    if not short:
        return False
    rest = iter(long_)
    return all(any(_same_word(t, u) for u in rest) for t in short)


def similar(conn, name: str) -> list[dict]:
    """Quem já existe e pode ser esta pessoa (o próprio nome exato fica de fora), do mais parecido ao menos."""
    key = normalize(name)
    hits = [p for p in everyone(conn) if normalize(p["name"]) != key and looks_like(p["name"], name)]
    return sorted(hits, key=lambda p: -SequenceMatcher(None, normalize(p["name"]), key).ratio())


def completes(new: str, old: str) -> bool:
    """O nome novo é o antigo com mais palavras ("Fulano" → "Fulano Ciclano")."""
    return len(_tokens(new)) > len(_tokens(old)) and looks_like(old, new)


def add(conn, name: str) -> int:
    """Cadastra e devolve o id; se já existe com o mesmo nome, devolve a ficha que existe."""
    name = clean(name)
    if not normalize(name):
        raise Invalid("Informe o nome da pessoa.")
    old = find(conn, name)
    if old:
        return old["id"]
    return conn.execute("INSERT INTO people(name) VALUES (?)", (name,)).lastrowid


def rename(conn, person_id: int, new: str) -> str:
    """Corrige ou completa o nome, em todo lugar onde a pessoa aparece."""
    new = clean(new)
    if not normalize(new):
        raise Invalid("Informe o nome da pessoa.")
    row = conn.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
    if row is None:
        raise Invalid("Pessoa não encontrada.")
    other = find(conn, new)
    if other and other["id"] != person_id:
        raise Invalid(f"Já existe uma ficha com o nome {other['name']}.")
    old = row["name"]
    conn.execute("UPDATE people SET name=? WHERE id=?", (new, person_id))
    conn.execute("UPDATE loans SET person=? WHERE person=?", (new, old))
    conn.execute("UPDATE transactions SET counterparty=? WHERE person_id=?", (new, person_id))
    for table in ("product_links", "transactions"):  # compra no cartão emprestada: o vínculo leva o nome da pessoa
        conn.execute(f"UPDATE {table} SET product=? WHERE product=?", (f"Empréstimo a {new}", f"Empréstimo a {old}"))
    return new


def usage(conn, person_id: int) -> dict:
    """Onde a pessoa aparece: dinheiro e cheques recebidos dela e pagos a ela, e quantos empréstimos e vendas."""
    r = conn.execute("SELECT COALESCE(SUM(MAX(amount, 0)), 0) AS got, COALESCE(SUM(MAX(-amount, 0)), 0) AS paid, "
                     "COUNT(*) AS n FROM transactions WHERE person_id=? AND account_id<>?", (person_id, CHECK_ACCOUNT)).fetchone()
    q = conn.execute("SELECT COALESCE(SUM(MAX(amount, 0)), 0) AS got, COALESCE(SUM(MAX(-amount, 0)), 0) AS paid, "
                     "COUNT(*) AS n FROM transactions WHERE person_id=? AND account_id=? AND category<>?",
                     (person_id, CHECK_ACCOUNT, BOUNCED_CHECK)).fetchone()
    cheques = conn.execute("SELECT COUNT(*) FROM cheques WHERE person_id=? OR issuer_id=?", (person_id, person_id)).fetchone()[0]
    loans = conn.execute("SELECT COUNT(*) FROM loans WHERE person=(SELECT name FROM people WHERE id=?)",
                         (person_id,)).fetchone()[0]
    return {"received": float(r["got"]), "paid": float(r["paid"]), "entries": r["n"] + q["n"] + cheques, "loans": loans,
            "check_in": float(q["got"]), "check_out": float(q["paid"]), "checks": cheques}


def delete(conn, person_id: int) -> None:
    u = usage(conn, person_id)
    if u["entries"] or u["loans"]:
        raise Invalid("Esta pessoa já aparece em lançamentos, empréstimos ou vendas. Dá para corrigir o nome, mas "
                      "não para apagar.")
    conn.execute("DELETE FROM people WHERE id=?", (person_id,))
