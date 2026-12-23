"""Análises: gastos, recorrências, previsão, empréstimos e carro."""
from __future__ import annotations

import re
import unicodedata
from datetime import date

import pandas as pd

from . import categorize as cz
from . import dinheiro
from . import loans as loans_mod
from .categorize import non_spending


def _norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[\d\W_]+", " ", s).strip()


def _month(d) -> str:
    return pd.Timestamp(d).strftime("%Y-%m")


def _add_months(ym: str, n: int) -> str:
    return (pd.Period(ym, "M") + n).strftime("%Y-%m")


def _tail4(v) -> str:
    """Os 4 últimos dígitos, e só eles; vazio se a origem não informou pelo menos 4."""
    digits = "".join(ch for ch in str(v or "") if ch.isdigit())
    return digits[-4:] if len(digits) >= 4 else ""


def transactions(conn) -> pd.DataFrame:
    # card_tail: só os 4 últimos dígitos do cartão usado, lidos do registro bruto da origem (nada novo é gravado)
    df = pd.read_sql("SELECT t.*, a.institution, a.type AS account_type, a.name AS account_name, a.owner, "
                     "CASE WHEN json_valid(t.raw) THEN json_extract(t.raw, '$.creditCardMetadata.cardNumber') END "
                     "AS card_tail FROM transactions t "
                     "LEFT JOIN accounts a ON a.id = t.account_id", conn, parse_dates=["date"])
    if df.empty:
        return df
    # Durante uma sincronização os lançamentos novos ficam sem categoria até as regras rodarem; sem isto, a
    # tela quebrava (NULL misturado com texto). "Outros" é o mesmo balde de quem não cai em nenhuma regra.
    df["category"] = df["category"].fillna("Outros")
    df["card_tail"] = df["card_tail"].map(_tail4)
    df["month"] = df["date"].dt.strftime("%Y-%m")
    df["is_flow"] = ~df["category"].isin(non_spending())
    df["is_income"] = df["category"].isin(cz.income_categories(conn))
    # saque: quanto ainda não teve saída (NaN = não é saque); cash_old = anterior à data de início, conta como gasto comum
    # cash_from: de onde saiu um gasto em dinheiro; ele é de quem fez o saque
    cash = dinheiro.allocate(conn)
    by_id = {w["id"]: w for w in cash["withdrawals"]}
    df["cash_left"] = df["id"].map({k: w["left"] / 100 for k, w in by_id.items()}).astype(float)
    df["cash_old"] = df["id"].isin([k for k, w in by_id.items() if w["old"]])
    df["cash_from"] = df["id"].map(cash["origin"])
    if cash["origin"]:
        owner = df.set_index("id")["owner"]
        first = {k: next((wid for wid, _ in v if wid), None) for k, v in cash["origin"].items()}
        hit = df["id"].map(first).notna()
        df.loc[hit, "owner"] = df.loc[hit, "id"].map(first).map(owner)
    return df


# Só estas categorias contam como renda. Dinheiro que entra em qualquer outra categoria de fluxo
# (ex.: amigo devolvendo a parte da viagem, cashback, estorno) é REEMBOLSO e abate o gasto daquela categoria.
INCOME_CATEGORIES = cz.INCOME_CATEGORIES


def _is_income_category(df: pd.DataFrame) -> pd.Series:
    """Inclui as categorias de entrada criadas pelo dono (coluna que `transactions` preenche)."""
    return df["is_income"] if "is_income" in df else df["category"].isin(INCOME_CATEGORIES)


def _is_refund(df: pd.DataFrame) -> pd.Series:
    return (df["amount"] > 0) & df["is_flow"] & ~_is_income_category(df)


def spending(df: pd.DataFrame) -> pd.DataFrame:
    """Gastos reais (exclui faturas, transferências internas, investimentos). value > 0 = gasto, < 0 = reembolso.
    Saque entra só pelo que ainda não tem destino, como "Saque sem destino"
    (ou "Saque antigo", se é de antes da data de início do controle)."""
    if df.empty:
        return df
    pending = df["cash_left"] > 0.004 if "cash_left" in df else pd.Series(False, index=df.index)
    out = df[((df["amount"] < 0) & df["is_flow"]) | _is_refund(df) | pending].copy()
    out["value"] = -out["amount"]
    hit = pending[out.index]
    if hit.any():  # do saque conta só o que falta explicar; o resto já conta nas partes
        out.loc[hit, "value"] = out.loc[hit, "cash_left"]
        out.loc[hit, "category"] = [cz.OLD_WITHDRAWAL if o else cz.UNASSIGNED for o in out.loc[hit, "cash_old"]]
    return out


def income(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    return df[(df["amount"] > 0) & df["is_flow"] & _is_income_category(df)].copy()


def recurring(df: pd.DataFrame, lookback: int = 4, min_hits: int = 3) -> pd.DataFrame:
    """Despesas que se repetem quase todo mês com valor parecido (Pix recorrente, assinaturas, contas)."""
    out = spending(df)
    if out.empty:
        return pd.DataFrame(columns=["key", "category", "monthly", "hits", "last"])
    out = out[out["total_installments"].isna()]
    months = sorted(out["month"].unique())[-lookback:]
    out = out[out["month"].isin(months)]
    out["key"] = (out["counterparty"].fillna("") + " " + out["description"].fillna("")).map(_norm).str[:40]
    g = out.groupby(["key", "month"]).agg(value=("value", "sum"), category=("category", "first")).reset_index()
    rows = []
    for key, grp in g.groupby("key"):
        if len(grp) < min(min_hits, len(months)):
            continue
        med = grp["value"].median()
        if med and grp["value"].std(ddof=0) / med <= 0.35:
            rows.append({"key": key, "category": grp["category"].iloc[-1], "monthly": med,
                         "hits": len(grp), "last": grp["month"].max()})
    return pd.DataFrame(rows).sort_values("monthly", ascending=False) if rows else \
        pd.DataFrame(columns=["key", "category", "monthly", "hits", "last"])


def installments_ahead(df: pd.DataFrame) -> pd.DataFrame:
    """Parcelas futuras de compras parceladas no cartão, por mês."""
    out = spending(df)
    if out.empty:
        return pd.DataFrame(columns=["month", "value"])
    out = out[out["total_installments"].notna()].copy()
    rows = []
    # a parcela mais recente de cada compra define o que ainda falta — filtrar as quitadas só DEPOIS
    # (senão a última parcela some e a penúltima "projeta" uma parcela fantasma)
    out["purchase"] = out["description"].map(_norm) + "|" + out["total_installments"].astype(int).astype(str)
    last = out.sort_values("installment_number").groupby("purchase").tail(1)
    for _, r in last[last["installment_number"] < last["total_installments"]].iterrows():
        for k in range(1, int(r["total_installments"] - r["installment_number"]) + 1):
            rows.append({"month": _add_months(r["month"], k), "value": r["value"]})
    return pd.DataFrame(rows).groupby("month", as_index=False)["value"].sum() if rows else \
        pd.DataFrame(columns=["month", "value"])


def forecast(conn, months: int = 6) -> pd.DataFrame:
    df = transactions(conn)
    cur = date.today().strftime("%Y-%m")
    future = [_add_months(cur, i) for i in range(1, months + 1)]
    result = pd.DataFrame({"month": future})

    spend, inc = spending(df), income(df)
    closed = [m for m in sorted(df["month"].unique()) if m < cur][-3:] if not df.empty else []

    salary = inc[inc["category"] == "Salário"] if not inc.empty else inc
    result["Salário"] = salary[salary["month"].isin(closed)].groupby("month")["amount"].sum().median() \
        if not salary.empty else 0.0

    rec = recurring(df)
    rec_fixed = rec[~rec["category"].isin(["Energia (Cemig)", "Água (Cesama)"])]["monthly"].sum() if not rec.empty else 0
    result["Recorrentes"] = rec_fixed

    bills = pd.read_sql("SELECT provider, ref_month, amount FROM utility_bills", conn)
    util = []
    for m in future:
        total = 0.0
        for prov, grp in bills.groupby("provider"):
            same = grp[grp["ref_month"] == _add_months(m, -12)]  # sazonalidade: mesmo mês ano passado
            total += same["amount"].iloc[0] if not same.empty else grp.sort_values("ref_month").tail(3)["amount"].mean()
        util.append(total)
    result["Cemig + Cesama"] = util

    inst = installments_ahead(df).set_index("month")["value"] if not df.empty else pd.Series(dtype=float)
    result["Parcelas cartão"] = result["month"].map(inst).fillna(0.0)

    if not spend.empty:
        rec_keys = set(rec["key"]) if not rec.empty else set()
        sp = spend.copy()
        sp["key"] = (sp["counterparty"].fillna("") + " " + sp["description"].fillna("")).map(_norm).str[:40]
        variable = sp[~sp["key"].isin(rec_keys) & sp["total_installments"].isna()
                      & ~sp["category"].isin(["Energia (Cemig)", "Água (Cesama)"])]
        result["Variáveis (média)"] = variable[variable["month"].isin(closed)].groupby("month")["value"].sum().median()
    else:
        result["Variáveis (média)"] = 0.0

    loans = loan_status(conn)
    sched = loan_schedule_open(conn)
    other = pd.read_sql("SELECT amount FROM other_income WHERE active=1", conn)
    result["Benefícios (Flash)"] = float(other["amount"].sum()) if not other.empty else 0.0

    result["A receber (empréstimos)"] = result["month"].map(
        sched.groupby("month")["remaining"].sum() if not sched.empty else {}).fillna(0.0)

    _, bank_open = bank_loan_status(conn)
    result["Empréstimo (banco)"] = result["month"].map(
        bank_open.groupby("month")["remaining"].sum() if not bank_open.empty else {}).fillna(0.0)

    result = result.fillna(0.0)
    out_cols = ["Recorrentes", "Cemig + Cesama", "Parcelas cartão", "Empréstimo (banco)", "Variáveis (média)"]
    result["Saídas previstas"] = result[out_cols].sum(axis=1)
    result["Saldo previsto"] = (result["Salário"] + result["Benefícios (Flash)"] + result["A receber (empréstimos)"]
                                - result["Saídas previstas"])
    result.attrs["loans_open"] = float(loans["remaining"].sum()) if not loans.empty else 0.0
    return result


# ---------- Empréstimos ----------

def match_sale_payments(conn) -> int:
    """Baixa parcela de venda quando entra um Pix da pessoa (nome do Pix cadastrado) com o VALOR de uma parcela em aberto.
    Pix da pessoa com outro valor não é casado sozinho (lance à mão em Lançar recebimento)."""
    n = 0
    sales = conn.execute("SELECT l.id, l.person, l.date, COALESCE(NULLIF(l.match_name,''), p.match_name) AS key "
                         "FROM loans l LEFT JOIN people p ON p.name=l.person "
                         "WHERE l.kind='venda' AND l.closed=0 ORDER BY l.date, l.id").fetchall()
    for sale in sales:
        key = _norm(sale["key"] or "")
        if not key:
            continue
        cands = conn.execute(
            """SELECT id, date, amount, description, counterparty FROM transactions
               WHERE amount > 0 AND date >= ? AND COALESCE(account_id,'') <> 'dinheiro' AND id NOT IN (SELECT transaction_id FROM loan_payments
               WHERE transaction_id IS NOT NULL) ORDER BY date""", (sale["date"],)).fetchall()
        for t in cands:
            if key not in _norm(f"{t['counterparty']} {t['description']}"):
                continue
            ls, rs = load_loans(conn)
            st = loans_mod.replay(ls, rs, _d(t["date"]))[sale["id"]]
            opened = loans_mod.open_installments(st.loan.schedule, st.paid)
            if not any(rem > loans_mod.EPS and abs(rem - t["amount"]) < 0.01 for _, _, rem in opened):
                continue
            conn.execute("INSERT INTO loan_payments(loan_id, date, amount, transaction_id, note, directed, order_mode) "
                         "VALUES (?,?,?,?,?,1,'antigas')",
                         (sale["id"], t["date"], t["amount"], t["id"], "Pix casado automaticamente (valor da parcela)"))
            conn.execute("UPDATE transactions SET category='Venda recebida', manual_category='Venda recebida' WHERE id=?",
                         (t["id"],))
            n += 1
    return n


def income_person(row) -> str:
    """Nome de quem enviou: contraparte do Pix ou, sem ela, o trecho depois de 'Pix recebido - ' na descrição."""
    cp = row["counterparty"]
    cp = cp.strip() if isinstance(cp, str) else ""
    if cp:
        return cp.title() if cp.isupper() else cp
    desc = row["description"] if isinstance(row["description"], str) else ""
    return desc.split(" - ", 1)[-1].strip()


def register_sale_from_income(conn, tx_id: str, item: str, n: int, installment: float, first_due: date,
                              person: str, pix_name: str | None = None) -> tuple[int, int]:
    """Transforma uma entrada (ex.: Pix recorrente) numa VENDA parcelada sem juros, no módulo Empréstimos e vendas.
    Cria a venda + cronograma (n parcelas a partir de `first_due`) e baixa, pelo nome do Pix e pelo valor da parcela,
    todos os Pix já recebidos (inclusive este), que passam a 'Venda recebida'. Devolve (id da venda, parcelas baixadas)."""
    if not conn.execute("SELECT 1 FROM transactions WHERE id=?", (tx_id,)).fetchone():
        raise ValueError("Lançamento não encontrado.")
    key = (pix_name or person).strip()
    conn.execute("INSERT OR IGNORE INTO people(name) VALUES (?)", (person,))
    conn.execute("UPDATE people SET match_name=? WHERE name=? AND COALESCE(match_name,'')=''", (key, person))
    sched = loans_mod.make_schedule(round(installment * n, 2), 0.0, "mes", "simples", n, first_due, start=first_due)
    cur = conn.execute("INSERT INTO loans(person, match_name, date, principal, note, rate, rate_period, compounding, kind, item) "
                       "VALUES (?,?,?,?,?,0,'mes','simples','venda',?)",
                       (person, key, first_due.isoformat(), round(installment * n, 2),
                        "Criada a partir de uma entrada recorrente", item.strip()))
    for due, amt in sched:
        conn.execute("INSERT INTO loan_schedule(loan_id, due_date, amount) VALUES (?,?,?)", (cur.lastrowid, due.isoformat(), amt))
    before = conn.execute("SELECT COUNT(*) FROM loan_payments WHERE loan_id=?", (cur.lastrowid,)).fetchone()[0]
    match_sale_payments(conn)
    after = conn.execute("SELECT COUNT(*) FROM loan_payments WHERE loan_id=?", (cur.lastrowid,)).fetchone()[0]
    return cur.lastrowid, after - before


def sales_overview(conn, today: date | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Vendas parceladas: (resumo por venda, parcelas em aberto com data). Resumo: parcelas pagas/faltam, próxima e última data."""
    today = today or date.today()
    ls, rs = load_loans(conn)
    states = loans_mod.replay(ls, rs, today)
    items = {r["id"]: r["item"] for r in conn.execute("SELECT id, item FROM loans WHERE kind='venda'")}
    summary, upcoming = [], []
    for l in ls:
        if l.kind != "venda" or l.id not in items or not l.schedule:
            continue
        rows = loans_mod.open_installments(l.schedule, states[l.id].paid)
        total = len(rows)
        left = [(i + 1, d, a, r) for i, (d, a, r) in enumerate(rows) if r > loans_mod.EPS]
        summary.append({"id": l.id, "produto": items[l.id], "comprador": l.person, "parcelas": total,
                        "recebidas": total - len(left), "faltam": len(left), "parcela": rows[0][1],
                        "total": round(sum(a for _, a, _ in rows), 2), "falta_receber": round(sum(r for *_, r in left), 2),
                        "proxima": left[0][1] if left else None, "ultima": rows[-1][0]})
        for n_, d, a, r in left:
            upcoming.append({"id": l.id, "vencimento": d, "produto": items[l.id], "comprador": l.person,
                             "parcela": f"{n_}/{total}", "valor": r, "atrasada": d < today})
    cols = ["id", "vencimento", "produto", "comprador", "parcela", "valor", "atrasada"]
    return pd.DataFrame(summary), pd.DataFrame(upcoming, columns=cols).sort_values("vencimento").reset_index(drop=True)


def match_loan_payments(conn) -> int:
    """Casa Pix recebidos com a pessoa pelo trecho de nome (opcional) e baixa os empréstimos dela.
    Pessoa sem nome de Pix cadastrado nunca é casada automaticamente. Vendas casam antes, pelo valor da parcela."""
    sold = match_sale_payments(conn)
    needles: dict[str, set[str]] = {}
    for r in conn.execute("SELECT name, match_name FROM people WHERE match_name IS NOT NULL AND match_name<>''"):
        needles.setdefault(r["name"], set()).add(_norm(r["match_name"]))
    for r in conn.execute("SELECT person, match_name FROM loans WHERE closed=0 AND kind='emprestimo' "
                          "AND match_name IS NOT NULL AND match_name<>''"):
        needles.setdefault(r["person"], set()).add(_norm(r["match_name"]))
    n = 0
    for person, keys in needles.items():
        keys.discard("")
        ref = conn.execute("SELECT id, date FROM loans WHERE person=? AND kind='emprestimo' ORDER BY date, id",
                           (person,)).fetchone()
        if not keys or ref is None:
            continue
        cands = conn.execute(
            """SELECT id, date, amount, description, counterparty FROM transactions
               WHERE amount > 0 AND date >= ? AND COALESCE(account_id,'') <> 'dinheiro' AND id NOT IN (SELECT transaction_id FROM loan_payments
               WHERE transaction_id IS NOT NULL) ORDER BY date""", (ref["date"],)).fetchall()
        for t in cands:
            if any(k in _norm(f"{t['counterparty']} {t['description']}") for k in keys):
                conn.execute("INSERT INTO loan_payments(loan_id, date, amount, transaction_id, note, directed, order_mode) "
                             "VALUES (?,?,?,?,?,0,'antigas')",
                             (ref["id"], t["date"], t["amount"], t["id"], "Pix casado automaticamente"))
                conn.execute("UPDATE transactions SET category='Empréstimo recebido', manual_category='Empréstimo recebido' WHERE id=?", (t["id"],))
                n += 1
    return n + sold


def _d(s) -> date:
    return date.fromisoformat(str(s)[:10])


def load_loans(conn) -> tuple[list[loans_mod.Loan], list[loans_mod.Receipt]]:
    sched: dict[int, list] = {}
    for r in conn.execute("SELECT loan_id, due_date, amount FROM loan_schedule ORDER BY due_date"):
        sched.setdefault(r["loan_id"], []).append((_d(r["due_date"]), r["amount"]))
    ls = [loans_mod.Loan(r["id"], r["person"], _d(r["date"]), r["principal"], r["rate"] or 0.0,
                         r["rate_period"] or "mes", r["compounding"] or "simples", sched.get(r["id"], []), bool(r["closed"]),
                         r["kind"] or "emprestimo")
          for r in conn.execute("SELECT * FROM loans ORDER BY date, id")]
    rs = [loans_mod.Receipt(r["id"], r["loan_id"], _d(r["date"]), r["amount"], bool(r["directed"]), r["order_mode"] or "antigas")
          for r in conn.execute("SELECT * FROM loan_payments ORDER BY date, id")]
    return ls, rs


def loan_status(conn, today: date | None = None) -> pd.DataFrame:
    today = today or date.today()
    df = pd.read_sql("SELECT id, person, date, principal, note, closed, rate, rate_period, compounding, kind, item "
                     "FROM loans ORDER BY date, id", conn)
    if df.empty:
        return df.assign(paid=[], remaining=[], overdue=[], next_due=[], scheduled=[], interest=[], installments=[])
    ls, rs = load_loans(conn)
    states = loans_mod.replay(ls, rs, today)
    df["paid"] = df["id"].map(lambda i: round(states[i].paid, 2))
    df["remaining"] = df["id"].map(lambda i: round(states[i].balance(), 2))
    df["scheduled"] = df["id"].map(lambda i: states[i].scheduled)
    df["installments"] = df["id"].map(lambda i: len(states[i].loan.schedule) or None)
    df["quitado"] = (df["remaining"] <= loans_mod.EPS) | (df["closed"] == 1)
    df.loc[df["closed"] == 1, "remaining"] = 0.0  # marcado quitado à mão (legado)
    df["interest"] = (df["paid"] + df["remaining"] - df["principal"]).round(2)
    nxt, late = {}, {}
    for l in ls:
        if not l.schedule or df.loc[df["id"] == l.id, "closed"].iloc[0]:
            continue
        for due, _, rem in loans_mod.open_installments(l.schedule, states[l.id].paid):
            if rem > loans_mod.EPS:
                (late if due < today else nxt).setdefault(l.id, []).append((due, rem))
    df["next_due"] = df["id"].map(lambda i: min(d for d, _ in nxt[i]).isoformat() if i in nxt else None)
    df["overdue"] = df["id"].map(lambda i: round(sum(r for _, r in late.get(i, [])), 2))
    df["closed"] = df["quitado"].astype(int)
    return df.drop(columns="quitado")


def loan_schedule_open(conn, today: date | None = None) -> pd.DataFrame:
    """Parcelas combinadas ainda em aberto (recebimentos já descontados na ordem escolhida)."""
    ls, rs = load_loans(conn)
    states = loans_mod.replay(ls, rs, today or date.today())
    rows = []
    for l in ls:
        if l.closed or not l.schedule:
            continue
        for due, amt, rem in loans_mod.open_installments(l.schedule, states[l.id].paid):
            if rem > loans_mod.EPS:
                rows.append({"loan_id": l.id, "due_date": due.isoformat(), "amount": amt, "person": l.person,
                             "remaining": rem, "month": due.isoformat()[:7]})
    cols = ["loan_id", "due_date", "amount", "person", "remaining", "month"]
    return pd.DataFrame(rows, columns=cols).sort_values(["loan_id", "due_date"]).reset_index(drop=True)


def loan_statement(conn, loan_id: int, today: date | None = None) -> pd.DataFrame:
    """Memória de cálculo do empréstimo (sem parcelas fixas): linha a linha, para conferir em calculadora."""
    ls, rs = load_loans(conn)
    st = loans_mod.replay(ls, rs, today or date.today())[loan_id]
    loan = st.loan
    rows = [{"data": loan.date, "evento": "empréstimo", "dias": 0, "períodos": 0.0, "juros": 0.0, "pago": 0.0,
             "saldo": loan.principal}] + st.trace
    return pd.DataFrame(rows)


def loan_timeline(conn, asof: date | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Foto mensal (fim de cada mês; a última é `asof`/hoje): saldo a receber por pessoa e total emprestado acumulado.
    Só empréstimos com parcelas combinadas — os sem data de retorno ficam fora do gráfico."""
    ls, rs = load_loans(conn)
    ls = [l for l in ls if l.schedule and l.kind == "emprestimo"]
    if not ls:
        return pd.DataFrame(columns=["month", "person", "saldo"]), pd.DataFrame(columns=["month", "emprestado", "recebido"])
    end = max(asof or date.today(), date.today())
    first = min(l.date for l in ls)
    snaps = []
    for per in pd.period_range(pd.Period(first, "M"), pd.Period(end, "M")):
        d = min(per.end_time.date(), end)
        if d >= first:
            snaps.append((per.strftime("%Y-%m"), d))
    by_person, totals = [], []
    for month, d in snaps:
        states = loans_mod.replay(ls, rs, d)
        acc: dict[str, float] = {}
        for l in ls:
            if l.date <= d and not l.closed:
                acc[l.person] = acc.get(l.person, 0.0) + states[l.id].balance()
        by_person += [{"month": month, "person": p, "saldo": round(v, 2)} for p, v in acc.items()]
        totals.append({"month": month, "emprestado": sum(l.principal for l in ls if l.date <= d),
                       "recebido": round(sum(states[l.id].paid for l in ls if l.date <= d), 2)})
    return pd.DataFrame(by_person), pd.DataFrame(totals)


def loan_results(conn, today: date | None = None) -> pd.DataFrame:
    """Resultado de cada empréstimo com juros a pessoas: juros recebidos x previstos e pontualidade. Só leitura.
    Juros previstos = recebido + falta − emprestado (o mesmo "juros" da tabela de empréstimos)."""
    today = today or date.today()
    ls, rs = load_loans(conn)
    states = loans_mod.replay(ls, rs, today)
    rows = []
    for l in ls:
        if l.kind != "emprestimo":
            continue
        st = states[l.id]
        remaining = 0.0 if l.closed else st.balance()
        expected = round(st.paid + remaining - l.principal, 2)
        punct = loans_mod.punctuality(l.schedule, st.allocs, today) if l.schedule else []
        due = [p for p in punct if p[0] < today]
        done = remaining <= loans_mod.EPS
        rate = loans_mod.realized_monthly_rate(l.principal, l.date, st.allocs) if done else None
        rows.append({"id": l.id, "person": l.person, "date": l.date, "principal": l.principal,
                     "paid": round(st.paid, 2), "remaining": round(remaining, 2), "scheduled": bool(l.schedule),
                     "interest_expected": expected, "interest_received": min(loans_mod.interest_received(st), max(expected, 0.0)),
                     "due_count": len(due), "on_time": sum(1 for p in due if p[2] and p[3] == 0),
                     "late_paid": sum(1 for p in due if p[2] and p[3] > 0), "late_open": sum(1 for p in due if not p[2]),
                     "late_days": sum(p[3] for p in due), "done": done, "realized_rate": rate,
                     "agreed_rate": loans_mod.monthly_rate(l.rate, l.period, l.compounding)})
    return pd.DataFrame(rows)


def _name_tokens(name: str) -> list[str]:
    """Palavras do nome cadastrado (sem o que está entre parênteses), para comparar com o nome que vem no Pix."""
    import re
    return [t for t in _norm(re.sub(r"\(.*?\)", " ", name or "")).split() if len(t) >= 3]


def loan_pix_queue(conn, today: date | None = None) -> list[dict]:
    """Pix recebidos que PODEM ser pagamento de quem me deve e não foram baixados sozinhos. Só sugere; nada é gravado.
    Entra na fila: (a) Pix com o nome de Pix cadastrado da pessoa que não casou (ex.: venda com valor diferente da
    parcela); (b) Pix cujo remetente tem todas as palavras do nome cadastrado, para quem não tem nome de Pix."""
    status = loan_status(conn, today)
    if status.empty:
        return []
    open_ = status[(status["closed"] == 0) & (status["remaining"] > loans_mod.EPS)]
    if open_.empty:
        return []
    ignored = {x for x in (conn.execute("SELECT value FROM settings WHERE key='loan_pix_ignored'").fetchone() or [""])[0]
               .split(",") if x}
    keys: dict[str, set[str]] = {}
    for r in conn.execute("SELECT name, match_name FROM people"):
        keys.setdefault(r["name"], set()).add(_norm(r["match_name"] or ""))
    for r in conn.execute("SELECT person, match_name FROM loans WHERE closed=0"):
        keys.setdefault(r["person"], set()).add(_norm(r["match_name"] or ""))
    out, seen = [], set()
    for person, mine in open_.groupby("person"):
        strong = {k for k in keys.get(person, set()) if k}
        tokens = _name_tokens(person)
        since = str(mine["date"].min())[:10]
        cands = conn.execute(
            """SELECT id, date, amount, description, counterparty FROM transactions
               WHERE amount > 0 AND date >= ? AND COALESCE(account_id,'') <> 'dinheiro' AND id NOT IN (SELECT transaction_id FROM loan_payments
               WHERE transaction_id IS NOT NULL) ORDER BY date DESC""", (since,)).fetchall()
        targets = [{"id": int(r.id), "kind": r.kind, "remaining": float(r.remaining),
                    "label": (f"Venda: {r.item or 'sem descrição'}" if r.kind == "venda" else
                              f"Empréstimo de {str(r.date)[:10]}")} for r in mine.sort_values("date").itertuples()]
        for t in cands:
            if t["id"] in ignored or t["id"] in seen:
                continue
            text = _norm(f"{t['counterparty'] or ''} {t['description'] or ''}")
            if any(k in text for k in strong):
                why = "tem o nome de Pix cadastrado, mas o valor não bateu com uma parcela"
            elif tokens and all(tok in text.split() for tok in tokens):
                why = "o nome de quem enviou parece com o cadastro"
            else:
                continue
            seen.add(t["id"])
            out.append({"tx_id": t["id"], "date": _d(t["date"]), "amount": float(t["amount"]),
                        "from": (t["counterparty"] or t["description"] or "").strip(), "person": person, "why": why,
                        "targets": targets})
    return sorted(out, key=lambda x: x["date"], reverse=True)


def confirm_loan_pix(conn, tx_id: str, loan_id: int) -> None:
    """Registra (baixa interna) um Pix já recebido como pagamento, do mesmo jeito que o casamento automático faz."""
    t = conn.execute("SELECT id, date, amount FROM transactions WHERE id=? AND amount > 0", (tx_id,)).fetchone()
    loan = conn.execute("SELECT id, kind FROM loans WHERE id=?", (loan_id,)).fetchone()
    if t is None or loan is None:
        raise ValueError("Lançamento ou empréstimo não encontrado.")
    sale = loan["kind"] == "venda"
    conn.execute("INSERT INTO loan_payments(loan_id, date, amount, transaction_id, note, directed, order_mode) "
                 "VALUES (?,?,?,?,?,?,'antigas')",
                 (loan_id, t["date"], t["amount"], t["id"], "Pix confirmado na fila de conferência", int(sale)))
    cat = "Venda recebida" if sale else "Empréstimo recebido"
    conn.execute("UPDATE transactions SET category=?, manual_category=? WHERE id=?", (cat, cat, t["id"]))


def ignore_loan_pix(conn, tx_id: str) -> None:
    """Tira um Pix da fila de conferência (guarda só o id do lançamento nas preferências)."""
    row = conn.execute("SELECT value FROM settings WHERE key='loan_pix_ignored'").fetchone()
    ids = [x for x in (row[0] if row else "").split(",") if x]
    if tx_id not in ids:
        ids.append(tx_id)
    conn.execute("INSERT INTO settings(key, value) VALUES ('loan_pix_ignored', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (",".join(ids),))


def ignored_loan_pix(conn) -> list[str]:
    row = conn.execute("SELECT value FROM settings WHERE key='loan_pix_ignored'").fetchone()
    return [x for x in (row[0] if row else "").split(",") if x]


def restore_ignored_loan_pix(conn) -> None:
    """Devolve à fila de conferência os Pix que tinham sido ignorados."""
    conn.execute("UPDATE settings SET value='' WHERE key='loan_pix_ignored'")


# ---------- Empréstimos que eu devo (banco) ----------

def bank_loan_status(conn) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(resumo por empréstimo, parcelas em aberto). Pagamentos abatem as parcelas mais antigas primeiro."""
    df = pd.read_sql("SELECT * FROM bank_loans ORDER BY date, id", conn)
    cols = ["bank_loan_id", "bank", "due_date", "amount", "remaining", "month"]
    if df.empty:
        return df.assign(paid=[], remaining=[], total=[]), pd.DataFrame(columns=cols)
    paid = {r["bank_loan_id"]: r["s"] for r in conn.execute(
        "SELECT bank_loan_id, SUM(amount) AS s FROM bank_loan_payments GROUP BY bank_loan_id")}
    rows, summary = [], []
    for r in df.itertuples():
        sch = loans_mod.make_schedule(r.principal, r.rate or 0.0, r.rate_period, r.compounding, int(r.installments),
                                      _d(r.first_due), r.installment_amount if r.installment_amount == r.installment_amount else None,
                                      start=_d(r.date))
        opened = loans_mod.open_installments(sch, paid.get(r.id, 0.0) or 0.0)
        total = sum(a for _, a in sch)
        rem = sum(x for _, _, x in opened)
        summary.append({"id": r.id, "total": round(total, 2), "paid": round(paid.get(r.id, 0.0) or 0.0, 2),
                        "remaining": round(rem, 2), "installments_left": sum(1 for *_, x in opened if x > loans_mod.EPS)})
        for due, amt, x in opened:
            if x > loans_mod.EPS:
                rows.append({"bank_loan_id": r.id, "bank": r.bank, "due_date": due.isoformat(), "amount": amt,
                             "remaining": x, "month": due.isoformat()[:7]})
    df = df.merge(pd.DataFrame(summary), on="id")
    return df, pd.DataFrame(rows, columns=cols)


# ---------- Carro ----------

def car_profile(conn) -> dict | None:
    row = conn.execute("SELECT * FROM car_profile WHERE id=1").fetchone()
    return dict(row) if row else None


def service_outlook(profile: dict | None, events: pd.DataFrame) -> dict:
    """Quanto falta para a revisão e quanto ela custa por km rodado.
    Intervalo = km da próxima revisão − km da última manutenção registrada (se houver)."""
    out: dict = {"km_to_service": None, "service_interval": None, "service_per_km": None}
    if not profile:
        return out
    now, nxt, price = profile.get("km_now"), profile.get("next_service_km"), profile.get("next_service_price")
    if now is not None and nxt:
        out["km_to_service"] = nxt - now
    last = events[(events["kind"] == "manutencao") & events["odometer"].notna()] if not events.empty else events
    if nxt and len(last):
        interval = nxt - last["odometer"].max()
        if interval > 0:
            out["service_interval"] = interval
            if price:
                out["service_per_km"] = price / interval
    return out


def car_summary(conn) -> dict:
    ev = pd.read_sql("SELECT * FROM car_events ORDER BY date, odometer", conn)
    fixed = pd.read_sql("SELECT * FROM car_fixed", conn)
    fipe = pd.read_sql("SELECT * FROM fipe_history ORDER BY ref_month", conn)
    out: dict = {"events": ev, "fixed": fixed, "fipe": fipe, "profile": car_profile(conn)}
    out.update(service_outlook(out["profile"], ev))

    fuel = ev[ev["kind"] == "combustivel"].dropna(subset=["odometer"])
    full = fuel[fuel["full_tank"] == 1]
    if len(full) >= 2:  # método do tanque cheio: litros entre dois tanques cheios / km rodados
        first, last = full.iloc[0], full.iloc[-1]
        between = fuel[(fuel["odometer"] > first["odometer"]) & (fuel["odometer"] <= last["odometer"])]
        km = last["odometer"] - first["odometer"]
        out["km_l"] = km / between["liters"].sum() if between["liters"].sum() else None
        out["fuel_per_km"] = between["amount"].sum() / km if km else None
    km_all = ev["odometer"].dropna()
    km_span = (km_all.max() - km_all.min()) if len(km_all) >= 2 else 0
    maint = ev[ev["kind"] != "combustivel"]["amount"].sum()
    out["maint_per_km"] = maint / km_span if km_span else None

    year = date.today().year
    out["fixed_month"] = fixed[fixed["year"] == year]["amount"].sum() / 12 if not fixed.empty else 0.0
    if len(fipe) >= 2:
        n = (pd.Period(fipe["ref_month"].iloc[-1], "M") - pd.Period(fipe["ref_month"].iloc[0], "M")).n or 1
        out["depr_month"] = (fipe["value"].iloc[0] - fipe["value"].iloc[-1]) / n
    out["fipe_now"] = fipe["value"].iloc[-1] if not fipe.empty else None
    return out


# ---------- Patrimônio ----------

def latest_holdings(conn) -> pd.DataFrame:
    """Posição mais recente de cada origem, sem as zeradas (título vendido ou vencido que a corretora ainda lista)."""
    return pd.read_sql(
        """SELECT h.* FROM holdings h JOIN (SELECT source, MAX(snapshot) s FROM holdings GROUP BY source) m
           ON m.source = h.source AND m.s = h.snapshot WHERE ABS(h.value_brl) >= 0.01 ORDER BY value_brl DESC""", conn)


def net_worth_history(conn) -> pd.DataFrame:
    return pd.read_sql("SELECT snapshot, source, SUM(value_brl) AS value FROM holdings GROUP BY snapshot, source "
                       "ORDER BY snapshot", conn)


# ---------- Cartão ----------

def card_summary(conn) -> list[dict]:
    """Uma entrada por cartão: limite, usado, disponível, parcelas futuras, fatura aberta estimada, faturas."""
    df = transactions(conn)
    cards = conn.execute("SELECT * FROM accounts WHERE type='CREDIT'").fetchall()
    cur = date.today().strftime("%Y-%m")
    out = []
    for c in cards:
        sub = df[df["account_id"] == c["id"]] if not df.empty else df
        ahead = installments_ahead(sub) if not sub.empty else pd.DataFrame(columns=["month", "value"])
        future = ahead[ahead["month"] > cur] if not ahead.empty else ahead
        used = (c["credit_limit"] - c["available_limit"]) if c["credit_limit"] is not None and \
            c["available_limit"] is not None else c["balance"]
        future_total = float(future["value"].sum()) if not future.empty else 0.0
        # compras parceladas ainda em aberto (última parcela vista de cada compra)
        inst = spending(sub)
        open_inst = pd.DataFrame()
        if not inst.empty:
            inst = inst[inst["total_installments"].notna()].copy()
            if not inst.empty:
                inst["purchase"] = inst["description"].map(_norm) + "|" + inst["total_installments"].astype(int).astype(str)
                last = inst.sort_values("installment_number").groupby("purchase").tail(1)
                open_inst = last[last["installment_number"] < last["total_installments"]].assign(
                    remaining=lambda x: (x["total_installments"] - x["installment_number"]).astype(int))
                open_inst = open_inst.assign(to_pay=open_inst["value"] * open_inst["remaining"])
        bills = pd.read_sql("SELECT due_date, total, minimum FROM card_bills WHERE account_id=? ORDER BY due_date",
                            conn, params=(c["id"],))
        out.append({
            "name": c["name"], "institution": c["institution"], "owner": c["owner"], "limit": c["credit_limit"],
            "available": c["available_limit"], "used": used, "future_installments": future_total,
            "open_bill_estimate": (used - future_total) if used is not None else None,
            "last_due": c["bill_due_date"], "ahead": future, "open_installments": open_inst, "bills": bills,
        })
    return out


def utility_bills(conn, provider: str) -> pd.DataFrame:
    """Contas de consumo de um fornecedor com os indicadores derivados (preço por unidade, impostos em %, variação)."""
    b = pd.read_sql("SELECT * FROM utility_bills WHERE provider=? ORDER BY ref_month", conn, params=(provider,))
    if b.empty:
        return b
    b["price_full"] = b["amount"] / b["consumption"].where(b["consumption"] > 0)
    b["energy_untaxed"] = b["tariff_untaxed"] * b["consumption"]
    b["price_taxed"] = b["energy_value"] / b["consumption"].where(b["consumption"] > 0)
    b["taxes_pct"] = 100 * b["taxes_total"] / b["amount"]
    b["lighting_pct"] = 100 * b["public_lighting"] / b["amount"]
    b["daily"] = b["consumption"] / b["days"]
    b["amount_var"] = 100 * b["amount"].pct_change()
    b["cons_var"] = 100 * b["consumption"].pct_change()
    return b


LOAN_CATEGORY = "Empréstimo concedido"
CARD_FEES_RE = r"\bIOF\b|ROTATIVO|SEGURO|ANUIDADE|JUROS|ENCARGO|MULTA|TARIFA"


def find_outflow(outs: list[dict], df: pd.DataFrame, tx_id: str) -> dict | None:
    """O item de `loan_outflows` de um lançamento. Compra parcelada vira um item só (com o id da 1ª parcela):
    qualquer parcela dela acha esse item, pela mesma loja e nº de parcelas."""
    for o in outs:
        if o["id"] == tx_id:
            return o
    row = df[df["id"] == tx_id]
    if row.empty:
        return None
    r = row.iloc[0]
    if r.get("account_type") != "CREDIT":
        return None
    desc = " ".join(str(r.get("description") or "").split()).upper()
    n = int(pd.to_numeric(r.get("total_installments"), errors="coerce") or 1)
    cands = [o for o in outs if o["kind"] == "cartao" and o["installments"] == n
             and " ".join(o["description"].split()).upper() == desc]
    if not cands:
        return None
    k = int(pd.to_numeric(r.get("installment_number"), errors="coerce") or 1)
    start = (pd.Timestamp(r["date"]) - pd.DateOffset(months=k - 1)).date() if n > 1 else pd.Timestamp(r["date"]).date()
    return min(cands, key=lambda o: abs((o["date"] - start).days))


def loan_outflows(df: pd.DataFrame, linked_ids=(), limit: int = 150) -> list[dict]:
    """Saídas que podem ser um empréstimo: Pix/TED da conta ou compra no cartão (feita para outra pessoa).
    Compra parcelada vira uma linha só (valor total, data da 1ª parcela), e a ligação pega todas as parcelas.
    Fica de fora o que já está ligado a um empréstimo e o que não é gasto (fatura, transferência entre contas…).
    Cada item: id, kind ('conta'|'cartao'), date, description, amount (total, positivo), installments, parcel."""
    if df.empty:
        return []
    linked = set(linked_ids)
    out = df[(df["amount"] < 0) & ~df["id"].isin(linked)]
    out = out[(out["is_flow"] | (out["category"] == LOAN_CATEGORY))
              & ~out["product"].fillna("").str.startswith("Empréstimo a ")]
    items: list[dict] = []
    bank = out[out["account_type"] != "CREDIT"].sort_values("date", ascending=False).head(limit)
    for r in bank.itertuples():
        items.append({"id": r.id, "kind": "conta", "date": r.date.date(), "description": r.description or "",
                      "counterparty": r.counterparty if isinstance(r.counterparty, str) else "",
                      "amount": -float(r.amount), "installments": 1, "parcel": None, "card_tail": None})
    card = out[out["account_type"] == "CREDIT"].copy()
    # encargos do próprio cartão (IOF, rotativo, seguro, anuidade, juros) nunca são compra para outra pessoa
    card = card[~card["description"].fillna("").str.upper().str.contains(CARD_FEES_RE, regex=True)]
    if not card.empty:
        tot = pd.to_numeric(card["total_installments"], errors="coerce").fillna(1).astype(int)
        num = pd.to_numeric(card["installment_number"], errors="coerce").fillna(1).astype(int)
        card = card.assign(p_tot=tot, p_num=num, p_amt=card["amount"].abs().round(2),
                           p_desc=card["description"].fillna("").str.split().str.join(" ").str.upper())
        # a mesma compra parcelada: mesma loja, mesmo nº de parcelas e a mesma data de compra (a última parcela às
        # vezes vem com centavos de diferença, então o valor não entra na chave)
        card["p_start"] = [(d - pd.DateOffset(months=int(k) - 1)).date() if t > 1 else d.date()
                           for d, k, t in zip(card["date"], card["p_num"], card["p_tot"])]
        for (_, desc, n), g in card.groupby(["account_id", "p_desc", "p_tot"], dropna=False, sort=False):
            if n <= 1:  # compra à vista: cada lançamento é uma compra
                for r in g.itertuples():
                    items.append({"id": r.id, "kind": "cartao", "date": r.p_start, "description": r.description or "",
                                  "counterparty": "", "amount": float(r.p_amt), "installments": 1,
                                  "parcel": float(r.p_amt), "parcels": [float(r.p_amt)],
                                  "card_tail": getattr(r, "card_tail", None)})
                continue
            g = g.sort_values("p_start")
            clusters: list[list] = []
            for r in g.itertuples():
                if clusters and abs((r.p_start - clusters[-1][0].p_start).days) <= 6:
                    clusters[-1].append(r)
                else:
                    clusters.append([r])
            for rows in clusters:
                rows.sort(key=lambda r: (r.p_num, r.date))
                by_num = {int(r.p_num): float(r.p_amt) for r in rows}
                amts = sorted(set(by_num.values()))
                typical = max(amts, key=list(by_num.values()).count)
                first = rows[0]
                items.append({"id": first.id, "kind": "cartao", "date": first.p_start,
                              "description": first.description or "", "counterparty": "",
                              "amount": sum(by_num.values()) + (int(n) - len(by_num)) * typical,
                              "installments": int(n), "parcel": typical, "parcels": amts,
                              "card_tail": getattr(first, "card_tail", None)})
    cards = sorted([i for i in items if i["kind"] == "cartao"], key=lambda i: i["date"], reverse=True)[:limit]
    return [i for i in items if i["kind"] == "conta"] + cards
