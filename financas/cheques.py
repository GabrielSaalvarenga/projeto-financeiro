"""Cheques recebidos: guardar, repassar, depositar e acompanhar a devolução.

Só registro: nada aqui movimenta dinheiro. Opcional: `cheques_on` em Configurações só mostra ou esconde as telas; os
lançamentos e as contas são os mesmos com a opção ligada ou desligada.

- O cheque conta como entrada no dia em que é recebido (lançamento da conta "Cheques").
- Repassar é um gasto só, mesmo misturando vários cheques e dinheiro. Um cheque não se divide (endosso parcial é nulo,
  Lei 7.357/85, art. 18): se ele passa do valor da compra, a diferença é troco. A parte em dinheiro, ou o troco, fica
  em `cheque_payments.cash` (negativo = saiu da mão) e o saldo de dinheiro físico a enxerga (ver dinheiro._MOVES).
- Depositar não é entrada nova: o crédito no banco é ligado ao cheque e vira Transferência interna.
- Devolvido: a entrada é desfeita (categoria "Cheque devolvido", fora das contas) e o gasto pago com ele diminui, porque
  aquela parte deixou de estar paga. O que for pago ou recebido depois para acertar é lançamento novo.
- `cheque_events` guarda por quem o cheque passou, com o estado anterior de cada passo, para poder desfazer o último.
"""
from __future__ import annotations

import calendar
import json
import uuid
from datetime import date, timedelta

from . import categorize as cz
from . import correcoes, dinheiro, settings
from .dinheiro import Blocked, cents

ACCOUNT = cz.CHECK_ACCOUNT
HELD, PASSED, DEPOSITED, BOUNCED, CLOSED = "guardado", "repassado", "depositado", "devolvido", "encerrado"
STATUS_NAMES = {HELD: "Guardado", PASSED: "Repassado", DEPOSITED: "Depositado", BOUNCED: "Devolvido", CLOSED: "Encerrado"}
INTERNAL = "Transferência interna"
SOON_DAYS = 7
_STATE = ("status", "payment_id", "deposited", "cleared", "bank_tx_id", "returned", "reason", "return_tx_id")
_DETAILS = ("issuer_id", "bank", "number", "issued", "good_for", "same_place", "can_pass", "endorsed", "note")


def enabled(conn) -> bool:
    return settings.get(conn, "cheques_on") == "1"


def set_enabled(conn, on: bool) -> None:
    settings.set_(conn, "cheques_on", "1" if on else "0")


# ------------------------------------------------------------------ consulta
def everyone(conn) -> list[dict]:
    """Todos os cheques, com os nomes de quem deu, de quem emitiu e de quem recebeu no último repasse."""
    return [dict(r) for r in conn.execute(
        "SELECT c.*, p.name AS person, COALESCE(i.name, p.name) AS issuer, t.counterparty AS passed_to, "
        "t.date AS passed_on FROM cheques c LEFT JOIN people p ON p.id=c.person_id LEFT JOIN people i ON i.id=c.issuer_id "
        "LEFT JOIN transactions t ON t.id=c.payment_id ORDER BY c.received, c.id")]


def get(conn, cheque_id: int) -> dict:
    c = next((c for c in everyone(conn) if c["id"] == cheque_id), None)
    if c is None:
        raise Blocked("Cheque não encontrado.")
    return c


def events(conn, cheque_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT e.*, p.name AS person FROM cheque_events e LEFT JOIN people p ON p.id=e.person_id "
        "WHERE cheque_id=? ORDER BY e.id", (cheque_id,))]


def payment(conn, tx_id: str) -> dict:
    """Como um pagamento foi composto: os cheques (inclusive os que voltaram depois) e a parte em dinheiro."""
    cash = conn.execute("SELECT cash FROM cheque_payments WHERE tx_id=?", (tx_id,)).fetchone()
    ids = {r[0] for r in conn.execute("SELECT cheque_id FROM cheque_events WHERE tx_id=? AND kind=?", (tx_id, PASSED))}
    return {"cheques": [{**c, "valid": c["payment_id"] == tx_id and c["status"] == PASSED}
                        for c in everyone(conn) if c["id"] in ids], "cash": cash["cash"] if cash else 0.0}


def _plus_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, min(d.day, calendar.monthrange(d.year + y, m + 1)[1]))


def deadline(c: dict, today: date | None = None) -> dict:
    """Prazos pela data de emissão: 30 dias para apresentar (60 se o banco é de outra praça) e, depois, mais 6 meses até
    prescrever (Lei 7.357/85, arts. 33 e 59). Praça desconhecida usa 30 dias, o prazo mais curto.
    state: ok | soon | late (fora do prazo de apresentação) | void (prescrito)."""
    today = today or date.today()
    present = date.fromisoformat(c["issued"]) + timedelta(days=60 if c["same_place"] == 0 else 30)
    void = _plus_months(present, 6)
    state = "void" if today > void else "late" if today > present else \
        "soon" if (present - today).days <= SOON_DAYS else "ok"
    return {"present_by": present, "void_on": void, "state": state, "days": (present - today).days}


def needs_link(c: dict) -> str | None:
    """O que falta ligar ao extrato do banco: "deposito", "devolucao" ou nada."""
    if c["cleared"] or not c["deposited"] or c["status"] not in (DEPOSITED, BOUNCED):
        return None
    if not c["bank_tx_id"]:
        return "deposito"
    return "devolucao" if c["status"] == BOUNCED and not c["return_tx_id"] else None


def summary(conn) -> dict:
    rows = everyone(conn)
    held = [c for c in rows if c["status"] == HELD]
    back = [c for c in rows if c["status"] == BOUNCED]
    return {"held": sum(cents(c["amount"]) for c in held) / 100, "n_held": len(held),
            "passable": sum(cents(c["amount"]) for c in held if c["can_pass"]) / 100,
            "bounced": sum(cents(c["amount"]) for c in back) / 100, "n_bounced": len(back),
            "to_link": [c for c in rows if needs_link(c)],
            "due": [c for c in held if deadline(c)["state"] != "ok"]}


# ------------------------------------------------------------------ gravação
def _day_ok(day: date) -> None:
    if day > date.today():
        raise Blocked("A data não pode ser no futuro.")


def _event(conn, c: dict, day: date, kind: str, person_id=None, tx_id=None, note=None) -> None:
    before = json.dumps({k: c[k] for k in _STATE}) if c else None
    conn.execute("INSERT INTO cheque_events(cheque_id, date, kind, person_id, tx_id, note, before) VALUES (?,?,?,?,?,?,?)",
                 (c["id"], day.isoformat(), kind, person_id, tx_id, (note or "").strip() or None, before))


def _set(conn, cheque_id: int, **values) -> None:
    conn.execute(f"UPDATE cheques SET {', '.join(f'{k}=?' for k in values)} WHERE id=?", (*values.values(), cheque_id))


def _after_last(conn, c: dict, day: date) -> None:
    """Os passos de um cheque seguem a ordem dos dias."""
    _day_ok(day)
    last = conn.execute("SELECT MAX(date) FROM cheque_events WHERE cheque_id=?", (c["id"],)).fetchone()[0]
    if day.isoformat() < last:
        raise Blocked(f"O cheque de {c['person']} só pode ter um passo novo a partir de {date.fromisoformat(last):%d/%m/%Y}.")


def _insert(conn, day: date, amount_c: int, category: str, description: str, person_id: int, note) -> str:
    row = conn.execute("SELECT name FROM people WHERE id=?", (person_id,)).fetchone()
    if row is None:
        raise Blocked("Pessoa não encontrada.")
    conn.execute("INSERT OR IGNORE INTO accounts(id, source, institution, name, type) "
                 "VALUES (?,'manual','Cheque','Cheques','CASH')", (ACCOUNT,))
    tx_id = f"cheque:{uuid.uuid4().hex}"
    conn.execute("INSERT INTO transactions(id, account_id, source, date, description, amount, category, manual_category, "
                 "counterparty, person_id, comment) VALUES (?,?,'manual',?,?,?,?,?,?,?,?)",
                 (tx_id, ACCOUNT, day.isoformat(), description, amount_c / 100, category, category, row["name"], person_id,
                  (note or "").strip() or None))
    return tx_id


def _details(issued: date, good_for: date | None, number, bank, same_place, can_pass, endorsed, issuer_id, note) -> dict:
    if issued is None:
        raise Blocked("Informe a data de emissão escrita no cheque.")
    if good_for and good_for < issued:
        raise Blocked("O “bom para” não pode ser antes da data de emissão.")
    number = " ".join(str(number or "").split())
    if len(number) > 10:
        raise Blocked("Use só o número do cheque (até 10 dígitos), nunca o número da conta.")
    return {"issuer_id": issuer_id, "bank": " ".join((bank or "").split()) or None, "number": number or None,
            "issued": issued.isoformat(), "good_for": good_for.isoformat() if good_for else None,
            "same_place": None if same_place is None else int(same_place), "can_pass": int(can_pass),
            "endorsed": int(endorsed), "note": (note or "").strip() or None}


def receive(conn, amount: float, day: date, person_id: int, issued: date, *, category: str = dinheiro.IN_CATEGORY,
            issuer_id: int | None = None, bank: str | None = None, number: str | None = None,
            good_for: date | None = None, same_place: bool | None = None, can_pass: bool = True,
            endorsed: bool = False, note: str | None = None) -> int:
    """Registra um cheque recebido. Conta como entrada neste dia."""
    dinheiro._begin(conn)
    c = cents(amount)
    if c <= 0:
        raise Blocked("Informe um valor maior que zero.")
    if person_id is None:
        raise Blocked("Diga de quem você recebeu o cheque.")
    _day_ok(day)
    if category not in dinheiro.in_categories(conn):
        raise Blocked("Tipo de entrada inválido.")
    d = _details(issued, good_for, number, bank, same_place, can_pass, endorsed,
                 None if issuer_id == person_id else issuer_id, note)
    if d["number"]:
        for o in everyone(conn):
            if (o["status"] == HELD and o["number"] == d["number"] and cents(o["amount"]) == c
                    and cz.normalize(o["bank"]) == cz.normalize(d["bank"])):
                raise Blocked(f"O cheque nº {d['number']} deste valor já está guardado.")
    label = "Cheque recebido" + (f" nº {d['number']}" if d["number"] else "")
    tx_id = _insert(conn, day, c, category, label, person_id, note)
    row = {"tx_id": tx_id, "amount": c / 100, "received": day.isoformat(), "person_id": person_id, "status": HELD, **d}
    cid = conn.execute(f"INSERT INTO cheques({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       tuple(row.values())).lastrowid
    conn.execute("INSERT INTO cheque_events(cheque_id, date, kind, person_id, tx_id) VALUES (?,?,'recebido',?,?)",
                 (cid, day.isoformat(), person_id, tx_id))
    return cid


def edit(conn, cheque_id: int, *, issued: date, issuer_id=None, bank=None, number=None, good_for=None, same_place=None,
         can_pass=True, endorsed=False, note=None) -> None:
    """Corrige os dados escritos no cheque. Valor, dia e pessoa não mudam: aí é apagar e registrar de novo."""
    dinheiro._begin(conn)
    get(conn, cheque_id)
    _set(conn, cheque_id, **_details(issued, good_for, number, bank, same_place, can_pass, endorsed, issuer_id, note))


def pay(conn, cheque_ids: list[int], total: float, day: date, category: str, person_id: int,
        what: str | None = None) -> str:
    """Passa um ou mais cheques a alguém, num gasto só de valor `total`. O que os cheques não cobrem sai do dinheiro em
    mãos; o que passam é troco, que entra nele."""
    dinheiro._begin(conn)
    t = cents(total)
    if t <= 0:
        raise Blocked("Informe um valor maior que zero.")
    if not cheque_ids or len(set(cheque_ids)) != len(cheque_ids):
        raise Blocked("Escolha pelo menos um cheque.")
    if person_id is None:
        raise Blocked("Diga para quem você passou o cheque.")
    chosen = [get(conn, i) for i in cheque_ids]
    for c in chosen:
        if c["status"] != HELD:
            raise Blocked(f"O cheque de {c['person']} não está mais guardado.")
        if not c["can_pass"]:
            raise Blocked(f"O cheque de {c['person']} está marcado como “não pode ser repassado”: só dá para depositar.")
        _after_last(conn, c, day)
    if category == INTERNAL:
        raise Blocked("Para pôr o cheque na sua conta, use Depositar.")
    known, new = dinheiro.spend_category(conn, category, person_id)
    cash = sum(cents(c["amount"]) for c in chosen) - t  # negativo: completei em dinheiro; positivo: troco
    if cash < 0:
        dinheiro.check_room(conn, -cash, day)
    if new:
        known = dinheiro.new_category(conn, known)
    tx_id = _insert(conn, day, -t, known, (what or "").strip() or f"{known} (cheque)", person_id, None)
    conn.execute("INSERT INTO cheque_payments(tx_id, cash) VALUES (?,?)", (tx_id, cash / 100))
    for c in chosen:
        _event(conn, c, day, PASSED, person_id, tx_id)
        _set(conn, c["id"], status=PASSED, payment_id=tx_id)
    return tx_id


def _refresh(conn, tx_id: str) -> None:
    """O gasto vale os cheques que não voltaram mais a parte em dinheiro."""
    good = sum(cents(r["amount"]) for r in conn.execute("SELECT amount FROM cheques WHERE payment_id=? AND status=?",
                                                        (tx_id, PASSED)))
    cash = cents(conn.execute("SELECT cash FROM cheque_payments WHERE tx_id=?", (tx_id,)).fetchone()[0])
    conn.execute("UPDATE transactions SET amount=? WHERE id=?", ((cash - good) / 100, tx_id))


def deposit(conn, cheque_ids: list[int], day: date) -> None:
    dinheiro._begin(conn)
    if not cheque_ids:
        raise Blocked("Escolha pelo menos um cheque.")
    for i in cheque_ids:
        c = get(conn, i)
        if c["status"] != HELD:
            raise Blocked(f"O cheque de {c['person']} não está mais guardado.")
        _after_last(conn, c, day)
        _event(conn, c, day, DEPOSITED)
        _set(conn, i, status=DEPOSITED, deposited=day.isoformat(), cleared=0)


# ------------------------------------------------------------------ ligação com o extrato do banco
def _free_bank_rows(conn, amount_c: int, start: date, end: date) -> list[dict]:
    """Lançamentos do banco com este valor exato e sinal, no período, que ainda não estão ligados a nada."""
    return [dict(r) for r in conn.execute(
        "SELECT t.id, t.date, t.description, t.counterparty, t.amount, t.category, a.institution FROM transactions t "
        "LEFT JOIN accounts a ON a.id=t.account_id WHERE COALESCE(t.account_id,'') NOT IN (?,?) "
        "AND COALESCE(a.type,'')<>'CREDIT' AND CAST(ROUND(t.amount*100) AS INTEGER)=? AND substr(t.date,1,10) BETWEEN ? AND ? "
        "AND t.id NOT IN (SELECT bank_tx_id FROM cheques WHERE bank_tx_id IS NOT NULL) "
        "AND t.id NOT IN (SELECT return_tx_id FROM cheques WHERE return_tx_id IS NOT NULL) "
        "AND t.id NOT IN (SELECT transaction_id FROM loan_payments WHERE transaction_id IS NOT NULL) "
        "AND t.id NOT IN (SELECT transaction_id FROM loans WHERE transaction_id IS NOT NULL) ORDER BY t.date, t.id",
        (cz.CASH_ACCOUNT, ACCOUNT, amount_c, start.isoformat(), end.isoformat()))]


def candidates(conn, cheque_id: int) -> list[dict]:
    """Lançamentos do banco que podem ser este depósito (ou a devolução). O banco pode juntar num crédito só os cheques
    depositados no mesmo dia: `cheques` diz quais cada opção cobre."""
    c = get(conn, cheque_id)
    kind = needs_link(c)
    if kind is None:
        return []
    if kind == "devolucao":
        d = date.fromisoformat(c["returned"])
        rows = _free_bank_rows(conn, -cents(c["amount"]), date.fromisoformat(c["deposited"]), d + timedelta(days=10))
        return [{**r, "cheques": [cheque_id]} for r in rows]
    d = date.fromisoformat(c["deposited"])
    span = (d - timedelta(days=1), d + timedelta(days=10))
    out = [{**r, "cheques": [cheque_id]} for r in _free_bank_rows(conn, cents(c["amount"]), *span)]
    group = [o for o in everyone(conn) if o["deposited"] == c["deposited"] and needs_link(o) == "deposito"]
    if len(group) > 1:
        out += [{**r, "cheques": [o["id"] for o in group]}
                for r in _free_bank_rows(conn, sum(cents(o["amount"]) for o in group), *span)]
    return out


def link(conn, cheque_id: int, tx_id: str) -> None:
    """Liga o lançamento do banco ao depósito (ou à devolução): ele vira Transferência interna, para o cheque não
    contar duas vezes. Entra no histórico de correções como qualquer troca de categoria."""
    dinheiro._begin(conn)
    kind = needs_link(get(conn, cheque_id))
    hit = next((x for x in candidates(conn, cheque_id) if x["id"] == tx_id), None)
    if hit is None:
        raise Blocked("Este lançamento do banco não serve mais para este cheque.")
    correcoes.set_category(conn, tx_id, INTERNAL)
    for i in hit["cheques"]:
        _set(conn, i, **{"bank_tx_id" if kind == "deposito" else "return_tx_id": tx_id})


def no_bank(conn, cheque_id: int) -> None:
    """O depósito foi numa conta que não está no app: não há o que ligar."""
    _set(conn, cheque_id, cleared=1)


def _unlink(conn, tx_id: str | None) -> None:
    """Solta o lançamento do banco (de todos os cheques daquele crédito) e devolve a categoria de antes."""
    if not tx_id:
        return
    conn.execute("UPDATE cheques SET bank_tx_id=NULL WHERE bank_tx_id=?", (tx_id,))
    conn.execute("UPDATE cheques SET return_tx_id=NULL WHERE return_tx_id=?", (tx_id,))
    if conn.execute("SELECT 1 FROM transactions WHERE id=?", (tx_id,)).fetchone() is None:
        return
    last = conn.execute("SELECT id, new_category FROM category_changes WHERE tx_id=? AND kind<>'regra' AND undone_at IS NULL "
                        "ORDER BY id DESC LIMIT 1", (tx_id,)).fetchone()
    if last and last["new_category"] == INTERNAL:
        correcoes.undo(conn, last["id"])
    else:  # o confirmado do banco trocou o id do pendente: volta à categoria automática
        correcoes.set_category(conn, tx_id, None)


def replace_bank_tx(conn, old: str, new: str | None) -> None:
    """O banco trocou um pendente pelo confirmado (ou retirou o lançamento)."""
    conn.execute("UPDATE cheques SET bank_tx_id=? WHERE bank_tx_id=?", (new, old))
    conn.execute("UPDATE cheques SET return_tx_id=? WHERE return_tx_id=?", (new, old))


# ------------------------------------------------------------------ devolução
def _income_off(conn, c: dict) -> None:
    now = conn.execute("SELECT category FROM transactions WHERE id=?", (c["tx_id"],)).fetchone()["category"]
    if now != cz.BOUNCED_CHECK:
        _set(conn, c["id"], income_category=now)
        cz.set_manual(conn, c["tx_id"], cz.BOUNCED_CHECK)


def _income_on(conn, c: dict) -> None:
    cz.set_manual(conn, c["tx_id"], c["income_category"] or dinheiro.IN_CATEGORY)


def bounce(conn, cheque_id: int, day: date, reason: str | None = None) -> None:
    """O cheque voltou, depois de depositado ou de repassado."""
    dinheiro._begin(conn)
    c = get(conn, cheque_id)
    if c["status"] not in (PASSED, DEPOSITED):
        raise Blocked("Só um cheque repassado ou depositado pode ser devolvido.")
    _after_last(conn, c, day)
    _event(conn, c, day, BOUNCED, note=reason)
    _set(conn, cheque_id, status=BOUNCED, returned=day.isoformat(), reason=(reason or "").strip() or None)
    _income_off(conn, c)
    if c["payment_id"]:
        _refresh(conn, c["payment_id"])


def retry(conn, cheque_id: int, day: date) -> None:
    """O cheque devolvido volta a ficar guardado, para depositar ou passar de novo. A entrada volta a contar."""
    dinheiro._begin(conn)
    c = get(conn, cheque_id)
    if c["status"] != BOUNCED:
        raise Blocked("Este cheque não está devolvido.")
    if needs_link(c):
        raise Blocked("Antes, ligue o depósito e a devolução ao extrato do banco (ou diga que a conta não está no app).")
    _after_last(conn, c, day)
    _event(conn, c, day, "voltou")
    _set(conn, cheque_id, status=HELD, payment_id=None, deposited=None, cleared=0, bank_tx_id=None, returned=None,
         reason=None, return_tx_id=None)
    _income_on(conn, c)


def close(conn, cheque_id: int, day: date, note: str | None = None) -> None:
    """Encerra um cheque devolvido: acertado de outro jeito ou dado como perdido. Não lança nada."""
    dinheiro._begin(conn)
    c = get(conn, cheque_id)
    if c["status"] != BOUNCED:
        raise Blocked("Só um cheque devolvido pode ser encerrado.")
    if needs_link(c):
        raise Blocked("Antes, ligue o depósito e a devolução ao extrato do banco (ou diga que a conta não está no app).")
    _after_last(conn, c, day)
    _event(conn, c, day, CLOSED, note=note)
    _set(conn, cheque_id, status=CLOSED)


# ------------------------------------------------------------------ desfazer e apagar
def undo(conn, cheque_id: int) -> str:
    """Desfaz o último passo do cheque. Um repasse volta inteiro: o gasto some e todos os cheques dele ficam guardados."""
    dinheiro._begin(conn)
    c = get(conn, cheque_id)
    last = events(conn, cheque_id)[-1]
    kind = last["kind"]
    if kind == "recebido":
        raise Blocked("O cheque só foi recebido. Para tirar do app, use Apagar.")
    if kind == PASSED:
        return _undo_payment(conn, last["tx_id"])
    if kind == DEPOSITED:
        _unlink(conn, c["bank_tx_id"])
    elif kind == BOUNCED:
        _unlink(conn, c["return_tx_id"])
    before = json.loads(last["before"])
    if kind in (BOUNCED, CLOSED):  # a ligação com o banco pode ter sido feita depois do passo: vale a de agora
        now = get(conn, cheque_id)
        before.update({k: now[k] for k in ("bank_tx_id", "return_tx_id", "cleared")})
    for k in ("bank_tx_id", "return_tx_id"):
        if before[k] and conn.execute("SELECT 1 FROM transactions WHERE id=?", (before[k],)).fetchone() is None:
            before[k] = None
    _set(conn, cheque_id, **before)
    conn.execute("DELETE FROM cheque_events WHERE id=?", (last["id"],))
    if kind == BOUNCED:
        _income_on(conn, c)
        if before["payment_id"]:
            _refresh(conn, before["payment_id"])
    elif kind == "voltou":
        _income_off(conn, c)
    return {DEPOSITED: "Depósito desfeito: o cheque voltou para os guardados.",
            BOUNCED: "Devolução desfeita.", CLOSED: "O cheque voltou para devolvidos.",
            "voltou": "O cheque voltou para devolvidos."}[kind]


def _undo_payment(conn, tx_id: str) -> str:
    rows = conn.execute("SELECT * FROM cheque_events WHERE tx_id=? AND kind=?", (tx_id, PASSED)).fetchall()
    for e in rows:
        if conn.execute("SELECT 1 FROM cheque_events WHERE cheque_id=? AND id>?", (e["cheque_id"], e["id"])).fetchone():
            other = get(conn, e["cheque_id"])
            raise Blocked(f"O cheque de {other['person']}, do mesmo pagamento, já teve outro passo depois. Desfaça antes o dele.")
    if (conn.execute("SELECT 1 FROM loans WHERE transaction_id=?", (tx_id,)).fetchone()
            or conn.execute("SELECT 1 FROM loan_payments WHERE transaction_id=?", (tx_id,)).fetchone()):
        raise Blocked("Este pagamento está ligado a um empréstimo. Desfaça o empréstimo antes.")
    if dinheiro.is_needed(conn, tx_id):
        raise Blocked("O troco deste pagamento já foi gasto. Apague antes os gastos em dinheiro que saíram dele.")
    for e in rows:
        _set(conn, e["cheque_id"], **json.loads(e["before"]))
        conn.execute("DELETE FROM cheque_events WHERE id=?", (e["id"],))
    conn.execute("DELETE FROM cheque_payments WHERE tx_id=?", (tx_id,))
    conn.execute("DELETE FROM product_links WHERE tx_id=? OR purchase_key=?", (tx_id, f"tx|{tx_id}"))
    conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
    return "Repasse desfeito: o gasto foi apagado e " + (
        "o cheque voltou para os guardados." if len(rows) == 1 else f"os {len(rows)} cheques voltaram para os guardados.")


def delete(conn, cheque_id: int) -> None:
    """Apaga um cheque registrado errado. Só se ele ainda não teve nenhum passo depois de recebido."""
    dinheiro._begin(conn)
    c = get(conn, cheque_id)
    if len(events(conn, cheque_id)) > 1:
        raise Blocked("Este cheque já teve outros passos. Desfaça-os antes de apagar.")
    if (conn.execute("SELECT 1 FROM loan_payments WHERE transaction_id=?", (c["tx_id"],)).fetchone()):
        raise Blocked("Este cheque está ligado a um empréstimo. Desfaça a baixa antes de apagar.")
    conn.execute("DELETE FROM cheque_events WHERE cheque_id=?", (cheque_id,))
    conn.execute("DELETE FROM cheques WHERE id=?", (cheque_id,))
    conn.execute("DELETE FROM transactions WHERE id=?", (c["tx_id"],))
