"""Dinheiro físico: um saldo só, que entra por saque ou por dinheiro recebido e sai pelos gastos lançados.

Só registro: nada aqui movimenta dinheiro. Cada entrada ou gasto em dinheiro é um lançamento comum da conta
"Dinheiro" (id `dinheiro`), então aparece em Gastos e Entradas como qualquer outro.

- O dono dá saída ao total; de onde saiu cada gasto (qual saque, ou o recebido) é calculado aqui (`allocate`), sempre
  a partir dos lançamentos, e nunca gravado. Sai primeiro o dinheiro de saque, do mais antigo ao mais novo, porque ele
  já conta como gasto; depois o recebido.
- O saque (categoria "Saque") não é gasto: é dinheiro que mudou de lugar. O que ainda não teve saída aparece nos
  gastos como "Saque sem destino" (ver analytics.spending). O recebido sem saída não conta como gasto.
- Saque anterior à data de início do controle (`since`) conta como gasto comum, "Saque antigo", e não entra no saldo.
- O saldo nunca fica negativo, em dia nenhum: a saída não passa do que havia naquele dia (`room_on`, que também olha
  os dias seguintes, para não gastar duas vezes).
As contas são feitas em centavos inteiros: R$ 0,10 três vezes dá exatamente R$ 0,30.
"""
from __future__ import annotations

import uuid
from datetime import date

from . import categorias
from . import categorize as cz
from . import settings

ACCOUNT = cz.CASH_ACCOUNT
IN_CATEGORY = "Outras entradas"
# Fora dos gastos, mas são destinos de verdade para dinheiro vivo: pagar a fatura e depositar de volta na conta.
NEUTRAL = ("Pagamento de fatura", "Transferência interna")
# Tudo o que mexe no dinheiro em mãos fora os saques: os lançamentos em dinheiro e a parte em dinheiro (ou o troco) dos
# pagamentos com cheque, que são um gasto só na conta "Cheques" (cheques.py).
_MOVES = ("SELECT rowid AS seq, id, date, amount, category, description, counterparty, 1 AS own FROM transactions "
          f"WHERE account_id='{ACCOUNT}' UNION ALL SELECT t.rowid, t.id, t.date, p.cash, t.category, "
          "CASE WHEN p.cash>0 THEN 'Troco do pagamento com cheque: ' ELSE 'Parte em dinheiro do pagamento com cheque: ' END "
          "|| t.description, t.counterparty, 0 FROM cheque_payments p JOIN transactions t ON t.id=p.tx_id WHERE p.cash<>0")
_NOT_AN_EXPENSE = {"Pix enviado", cz.UNASSIGNED, cz.OLD_WITHDRAWAL}


class Blocked(ValueError):
    """Lançamento recusado por uma regra (a mensagem explica ao dono)."""


def cents(v) -> int:
    return int(round(float(v or 0) * 100))


def _money(c: int) -> str:
    return "R$ " + f"{c / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def categories(conn) -> list[str]:
    """Categorias para um gasto em dinheiro; "Pagamento a pessoa" vem primeiro, por ser a mais comum em dinheiro vivo."""
    out = [c for c in categorias.available(conn, categorias.OUT) if c not in _NOT_AN_EXPENSE]
    return sorted(out, key=lambda c: c != cz.PERSON_PAYMENT) + list(NEUTRAL)


def in_categories(conn) -> list[str]:
    """Tipos de entrada em dinheiro ("Outras entradas" primeiro; Pix e parcela de venda têm caminho próprio)."""
    out = [c for c in categorias.available(conn, categorias.IN) if c not in ("Pix recebido", "Venda recebida")]
    return sorted(out, key=lambda c: c != IN_CATEGORY)


def _begin(conn) -> None:
    """Conferir quanto falta e gravar têm de ser um passo só (duas janelas abertas ao mesmo tempo)."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def since(conn) -> date | None:
    """Data de início do controle (None = todos os saques pedem destino)."""
    v = settings.get(conn, "cash_since")
    return date.fromisoformat(v) if v else None


def set_since(conn, day: date) -> None:
    if day > date.today():
        raise Blocked("A data de início não pode ser no futuro.")
    settings.set_(conn, "cash_since", day.isoformat())


def allocate(conn) -> dict:
    """De onde saiu cada gasto em dinheiro. Devolve (valores em centavos):
    withdrawals = saques, do mais antigo ao mais novo, com amount/used/left e `old` (anterior à data de início);
    received = o que sobrou do dinheiro recebido; origin = {id do gasto: [(id do saque ou None, valor)]};
    short = gasto que não tem de onde ter saído (só se o banco mudar ou sumir com um saque já gasto)."""
    start = (since(conn) or date.min).isoformat()
    saques = [{"id": r["id"], "date": str(r["date"])[:10], "description": r["description"] or "Saque",
               "amount": -cents(r["amount"]), "left": -cents(r["amount"]), "old": str(r["date"])[:10] < start}
              for r in conn.execute("SELECT id, date, description, amount FROM transactions WHERE category=? AND amount<0 "
                                    "AND COALESCE(account_id,'')<>? ORDER BY date, id", (cz.WITHDRAWAL, ACCOUNT))]
    rows = conn.execute(f"SELECT * FROM ({_MOVES}) ORDER BY date, seq").fetchall()
    got = [{"id": None, "date": str(r["date"])[:10], "left": cents(r["amount"])} for r in rows if r["amount"] > 0]
    new, old = [w for w in saques if not w["old"]], [w for w in reversed(saques) if w["old"]]
    origin: dict[str, list] = {}

    def take(tx_id: str, need: int, sources) -> int:
        for src in sources:
            n = min(need, src["left"])
            if n > 0:
                src["left"] -= n
                need -= n
                origin.setdefault(tx_id, []).append((src["id"], n))
        return need

    unmet = []
    for r in rows:
        if r["amount"] < 0:
            d = str(r["date"])[:10]
            # saque antigo só cobre gasto que já dependia dele quando a data de início mudou
            need = take(r["id"], -cents(r["amount"]), [x for pool in (new, got, old) for x in pool if x["date"] <= d])
            if need:
                unmet.append((r["id"], need))
    # o banco pode confirmar o saque com data depois do gasto: vale o que houver, em qualquer dia
    short = sum(take(tx_id, need, new + got + old) for tx_id, need in unmet)
    for w in saques:
        w["used"] = w["amount"] - w["left"]
    return {"withdrawals": saques, "received": sum(x["left"] for x in got), "origin": origin, "short": short}


def withdrawals(conn) -> list[dict]:
    """Todos os saques, em reais: valor, quanto já teve saída e quanto falta."""
    return [{**w, **{k: w[k] / 100 for k in ("amount", "used", "left")}} for w in allocate(conn)["withdrawals"]]


def balance(conn) -> dict:
    """Dinheiro que ainda espera saída: o total e quanto dele veio de saque e de dinheiro recebido."""
    a = allocate(conn)
    out = sum(w["left"] for w in a["withdrawals"] if not w["old"])
    return {"withdrawn": out / 100, "received": a["received"] / 100, "total": (out + a["received"]) / 100,
            "short": a["short"] / 100}


def statement(conn) -> list[dict]:
    """Extrato do dinheiro físico, do mais antigo ao mais novo, com o saldo em mãos depois de cada linha.
    `seq` = ordem em que foi lançado. Do saque antigo entra só a parte que cobriu algum gasto."""
    rows = []
    for w in withdrawals(conn):
        value = w["used"] if w["old"] else w["amount"]
        if cents(value):
            rows.append({"id": w["id"], "date": w["date"], "amount": value, "category": cz.WITHDRAWAL,
                         "description": w["description"], "counterparty": None, "mine": False, "seq": 0})
    for r in conn.execute(_MOVES):
        rows.append({**dict(r), "date": str(r["date"])[:10], "mine": True})
    rows.sort(key=lambda r: (r["date"], r["amount"] < 0, r["seq"]))  # no mesmo dia, entra antes de sair
    total = 0
    for r in rows:
        total += cents(r["amount"])
        r["balance"] = total / 100
    return rows


def room_on(conn, day: date, rows: list[dict] | None = None) -> float:
    """Quanto dá para gastar em `day` sem faltar dinheiro nesse dia nem em nenhum dia seguinte."""
    ends: dict[str, int] = {}
    for r in statement(conn) if rows is None else rows:
        ends[r["date"]] = cents(r["balance"])  # o saldo do fim de cada dia
    before = [v for d, v in ends.items() if d <= day.isoformat()]
    after = [v for d, v in ends.items() if d > day.isoformat()]
    return max(0, min([before[-1] if before else 0] + after)) / 100


def first_day_for(conn, amount: float) -> date | None:
    """O primeiro dia em que uma saída deste valor cabe (None = ainda não cabe)."""
    rows = statement(conn)
    days = [date.fromisoformat(d) for d in dict.fromkeys(r["date"] for r in rows)]
    return next((d for d in days if cents(room_on(conn, d, rows)) >= cents(amount)), None)


def is_needed(conn, tx_id: str) -> bool:
    """True se tirar esta entrada (saque ou dinheiro recebido) deixaria algum gasto já lançado sem dinheiro."""
    r = next((r for r in statement(conn) if r["id"] == tx_id and r["amount"] > 0), None)
    return r is not None and cents(r["amount"]) > cents(room_on(conn, date.fromisoformat(r["date"])))


def _day(d) -> str:
    return f"{date.fromisoformat(str(d)[:10]):%d/%m/%Y}"


def _insert(conn, day: date, amount_c: int, category: str, description: str, person_id: int | None,
            note: str | None) -> str:
    if amount_c == 0:
        raise Blocked("Informe um valor maior que zero.")
    if day > date.today():
        raise Blocked("A data não pode ser no futuro.")
    name = None
    if person_id is not None:
        row = conn.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
        if row is None:
            raise Blocked("Pessoa não encontrada.")
        name = row["name"]
    conn.execute("INSERT OR IGNORE INTO accounts(id, source, institution, name, type) "
                 "VALUES (?,'manual','Dinheiro','Dinheiro físico','CASH')", (ACCOUNT,))
    tx_id = f"dinheiro:{uuid.uuid4().hex}"
    conn.execute("INSERT INTO transactions(id, account_id, source, date, description, amount, category, manual_category, "
                 "counterparty, person_id, comment) VALUES (?,?,'manual',?,?,?,?,?,?,?,?)",
                 (tx_id, ACCOUNT, day.isoformat(), description, amount_c / 100, category, category, name, person_id,
                  (note or "").strip() or None))
    return tx_id


def spend_category(conn, category: str, person_id: int | None) -> tuple[str, bool]:
    """Confere a categoria de um gasto em dinheiro ou cheque. Devolve (nome, é nova: falta criar)."""
    category = " ".join((category or "").split())
    if not category:
        raise Blocked("Escolha a categoria do gasto.")
    found = categorias.find(conn, category)
    known = found or category
    if known in cz.disabled_categories(conn):
        raise Blocked(f"“{known}” está desativada. Escolha outra ou reative em Configurações → Categorias.")
    if known in cz.income_categories(conn) or known in _NOT_AN_EXPENSE or (known in cz.non_spending() and known not in NEUTRAL):
        raise Blocked(f"“{known}” não serve para um gasto em dinheiro. Escolha para onde o dinheiro foi.")
    if known == cz.PERSON_PAYMENT and person_id is None:
        raise Blocked("Diga para quem você pagou.")
    return known, found is None


def new_category(conn, name: str) -> str:
    """Categoria digitada na hora: entra na lista de saídas."""
    try:
        return categorias.create(conn, name, categorias.OUT)
    except categorias.Invalid as e:
        raise Blocked(str(e)) from e


def check_room(conn, c: int, day: date) -> None:
    """Recusa uma saída de `c` centavos que o dinheiro em mãos não cobre, no total ou naquele dia."""
    total, room = cents(balance(conn)["total"]), cents(room_on(conn, day))
    if c > total:
        raise Blocked(f"Você tem {_money(total)} em dinheiro e lançou {_money(c)}. Registre antes a entrada do que falta.")
    if c > room:
        fits = first_day_for(conn, c / 100)
        raise Blocked(f"Em {_day(day)} dava para gastar até {_money(room)}, e você lançou {_money(c)}."
                      + (f" Este valor cabe a partir de {_day(fits)}." if fits else ""))


def spend(conn, amount: float, day: date, category: str, what: str | None = None,
          person_id: int | None = None) -> str:
    """Dá saída a parte do dinheiro em mãos. De onde ele veio é o `allocate` que diz."""
    _begin(conn)
    c = cents(amount)
    if c <= 0:
        raise Blocked("Informe um valor maior que zero.")
    known, new = spend_category(conn, category, person_id)
    check_room(conn, c, day)
    if new:
        known = new_category(conn, known)
    return _insert(conn, day, -c, known, (what or "").strip() or f"{known} (dinheiro)", person_id, None)


def receive(conn, amount: float, day: date, person_id: int, category: str = IN_CATEGORY,
            note: str | None = None) -> str:
    """Registra dinheiro recebido em mãos, sempre com o nome de quem deu."""
    _begin(conn)
    c = cents(amount)
    if c <= 0:
        raise Blocked("Informe um valor maior que zero.")
    if person_id is None:
        raise Blocked("Diga de quem você recebeu.")
    if category not in in_categories(conn):
        raise Blocked("Tipo de entrada inválido.")
    return _insert(conn, day, c, category, "Recebido em dinheiro", person_id, note)


def delete(conn, tx_id: str) -> None:
    """Apaga um lançamento feito aqui (nunca um do banco). Apagar um gasto devolve o valor ao que espera saída."""
    _begin(conn)
    r = conn.execute("SELECT amount FROM transactions WHERE id=? AND account_id=?", (tx_id, ACCOUNT)).fetchone()
    if r is None:
        raise Blocked("Só dá para apagar lançamentos em dinheiro feitos por você.")
    if (conn.execute("SELECT 1 FROM loans WHERE transaction_id=?", (tx_id,)).fetchone()
            or conn.execute("SELECT 1 FROM loan_payments WHERE transaction_id=?", (tx_id,)).fetchone()):
        raise Blocked("Este lançamento está ligado a um empréstimo. Desfaça o empréstimo antes de apagar.")
    if r["amount"] > 0 and is_needed(conn, tx_id):
        raise Blocked("Parte deste dinheiro já foi gasta. Apague antes os gastos que saíram dele.")
    conn.execute("DELETE FROM product_links WHERE tx_id=? OR purchase_key=?", (tx_id, f"tx|{tx_id}"))
    conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
