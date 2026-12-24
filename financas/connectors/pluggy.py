"""Open Finance via Pluggy — SOMENTE LEITURA.

Usa apenas endpoints GET de dados (contas, transações, faturas, investimentos).
Nenhum endpoint de pagamento/iniciação de Pix é chamado por este módulo.

Fluxo de uso pessoal: conectar Inter e XP no app "Meu Pluggy", criar uma
aplicação no dashboard da Pluggy (client id/secret) e listar em PLUGGY_ITEM_IDS
os ids dos items conectados.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import date, timedelta

import requests

from .. import categorize, cheques, config, dinheiro
from ..db import log_sync

BASE = "https://api.pluggy.ai"
LOG = logging.getLogger("financas.pluggy")

# A Pluggy às vezes devolve 502/503/504 por alguns segundos (instabilidade do lado deles): tenta de novo.
RETRY_STATUS = {500, 502, 503, 504}
RETRY_WAITS = (5, 15)  # segundos antes da 2ª e da 3ª tentativa
_ctx = threading.local()  # quem quer saber o que está acontecendo (a tela de sincronização)


def _say(msg: str, level: str = "info") -> None:
    notify: Callable[[str, str], None] | None = getattr(_ctx, "notify", None)
    if notify:
        notify(msg, level)


def _what(r_or_exc) -> str:
    if hasattr(r_or_exc, "status_code"):  # resposta com erro
        return f"erro {r_or_exc.status_code}"
    if isinstance(r_or_exc, requests.Timeout):
        return "demorou demais para responder"
    return "sem conexão"


def friendly_error(e: Exception) -> str:
    """Mensagem para a tela quando nem as novas tentativas resolveram."""
    resp = getattr(e, "response", None)
    tries = len(RETRY_WAITS) + 1
    if resp is not None and resp.status_code in RETRY_STATUS:
        return (f"a Pluggy está instável (erro {resp.status_code}) — tentei {tries} vezes. "
                "O problema é do lado da Pluggy, não no seu app; tente de novo em alguns minutos.")
    if isinstance(e, (requests.Timeout, requests.ConnectionError)):
        return (f"não consegui falar com a Pluggy ({_what(e)}) — tentei {tries} vezes. "
                "Confira a internet e tente de novo.")
    return str(e)


def _request(send: Callable[[], requests.Response]) -> requests.Response:
    """Faz a chamada; em erro passageiro da Pluggy (5xx, tempo esgotado, queda de conexão) espera e tenta de novo,
    avisando a tela do que está acontecendo."""
    for attempt, wait in enumerate((*RETRY_WAITS, None), start=1):
        try:
            r = send()
            problem = r if r.status_code in RETRY_STATUS else None
        except (requests.Timeout, requests.ConnectionError) as e:
            r, problem = None, e
        if problem is None:
            r.raise_for_status()
            if attempt > 1:
                _say(f"Pluggy voltou a responder na tentativa {attempt}. Continuando…", "ok")
            return r
        if wait is None:  # acabaram as tentativas
            if r is not None:
                r.raise_for_status()
            raise problem
        LOG.warning("Pluggy %s (tentativa %d); nova tentativa em %ds", _what(problem), attempt, wait)
        _say(f"A Pluggy está instável ({_what(problem)}). Tentando de novo em {wait} s — "
             f"tentativa {attempt + 1} de {len(RETRY_WAITS) + 1}.", "warn")
        time.sleep(wait)
    raise AssertionError("inalcançável")


class Pluggy:
    def __init__(self, client_id: str, client_secret: str):
        r = _request(lambda: requests.post(f"{BASE}/auth", json={"clientId": client_id, "clientSecret": client_secret},
                                           timeout=30))
        self.s = requests.Session()
        self.s.headers["X-API-KEY"] = r.json()["apiKey"]

    def get(self, path: str, **params) -> dict:
        return _request(lambda: self.s.get(f"{BASE}{path}", params=params, timeout=60)).json()

    def transactions(self, account_id: str, date_from: str):
        """GET /v2/transactions (o /transactions v1 foi descontinuado — 410). Paginação por cursor em 'next'."""
        params: dict = {"accountId": account_id, "dateFrom": date_from}
        url = f"{BASE}/v2/transactions"
        while True:
            r = _request(lambda: self.s.get(url, params=params, timeout=60))
            data = r.json()
            yield from data.get("results", [])
            nxt = data.get("next")
            if not nxt:
                break
            if str(nxt).startswith("http"):  # 'next' pode vir como URL completa
                url, params = nxt, None
            else:
                params = {"accountId": account_id, "dateFrom": date_from, "cursor": nxt}


def _signed_amount(tx: dict) -> float:
    """Normaliza: saída negativa, entrada positiva (independe de conta ou cartão)."""
    amount = abs(float(tx.get("amount") or 0))
    return -amount if tx.get("type") == "DEBIT" else amount


def _counterparty_ispb(tx: dict) -> str | None:
    pd = tx.get("paymentData") or {}
    side = (pd.get("payer") if tx.get("type") == "CREDIT" else pd.get("receiver")) or {}
    return side.get("routingNumberISPB")


def _counterparty(tx: dict) -> str | None:
    pd = tx.get("paymentData") or {}
    side = pd.get("payer") if tx.get("type") == "CREDIT" else pd.get("receiver")
    if side and side.get("name"):
        return side["name"]
    merchant = tx.get("merchant") or {}
    return merchant.get("name") or merchant.get("businessName")


_USER_FIELDS = ("manual_category", "tag", "product", "comment")


def _confirmed_withdrawal(conn, account_id: str, p, taken: set[str]):
    """O lançamento confirmado que substitui um saque pendente cujo dinheiro já foi gasto: mesma descrição ou também um saque, até 5
    dias de diferença, que não seja o de outro pendente (`taken`). O valor pode vir até 5% diferente (tarifa somada pelo banco): aí o saque
    fica com a diferença esperando saída, em vez de aparecer duas vezes."""
    custom = categorize.user_rules(conn)
    best = None
    for t in conn.execute(
            """SELECT id, date, amount, description, counterparty, source_category, counterparty_ispb, manual_category,
                      tag, product, comment, json_extract(raw,'$.operationType') AS operation,
                      abs(julianday(date)-julianday(?)) AS days FROM transactions
               WHERE source='pluggy' AND account_id=? AND id<>? AND amount<0
                 AND json_extract(raw,'$.status')='POSTED' AND abs(julianday(date)-julianday(?))<=5""",
            (p["date"], account_id, p["id"], p["date"])):
        if t["id"] in taken:
            continue
        diff = abs(t["amount"] - p["amount"])
        same = (t["description"] or "").strip().lower() == (p["description"] or "").strip().lower()
        if diff > 0.05 * abs(p["amount"]) + 0.005 or not (same or (t["manual_category"] or categorize.categorize(
                t["description"], t["counterparty"], t["source_category"], t["amount"], custom, t["counterparty_ispb"],
                t["operation"])) == categorize.WITHDRAWAL):
            continue
        rank = (diff > 0.005, not same, t["days"], diff)
        if best is None or rank < best[0]:
            best = (rank, t)
    return best[1] if best else None


def drop_replaced_pending(conn, account_id: str, since: str, seen: set[str] | None = None) -> int:
    """Apaga lançamentos PENDENTES que foram substituídos pela versão confirmada.

    Quando a fatura fecha (ou o Pix compensa), o banco manda o mesmo gasto de novo como POSTED,
    com OUTRO id, e a Pluggy deixa de devolver o pendente. Como o dedupe é por id, o pendente
    ficava gravado e o gasto aparecia duas vezes.

    - `seen` = ids que a Pluggy devolveu agora: pendente da janela que não veio mais é apagado.
    - Sem `seen` ou vazio (limpeza de dados antigos): apaga só o pendente que tem gêmeo confirmado
      (mesma conta, valor e descrição, data até 5 dias de diferença).
    O que a pessoa editou no pendente (categoria, tag, produto, comentário) passa para o gêmeo.
    """
    pend = conn.execute(
        """SELECT id, date, amount, description, category, manual_category, tag, product, comment FROM transactions
           WHERE source='pluggy' AND account_id=? AND date>=? AND json_extract(raw,'$.status')='PENDING'""",
        (account_id, since),
    ).fetchall()
    removed, taken = 0, set()
    for p in pend:
        if seen is not None and p["id"] in seen:
            continue
        twin = conn.execute(
            """SELECT id, manual_category, tag, product, comment FROM transactions
               WHERE source='pluggy' AND account_id=? AND id<>? AND amount=?
                 AND lower(trim(description))=lower(trim(?))
                 AND json_extract(raw,'$.status')='POSTED'
                 AND abs(julianday(date)-julianday(?))<=5
               ORDER BY abs(julianday(date)-julianday(?)) LIMIT 1""",
            (account_id, p["id"], p["amount"], p["description"] or "", p["date"], p["date"]),
        ).fetchone()
        spent = p["category"] == categorize.WITHDRAWAL and dinheiro.is_needed(conn, p["id"])
        if spent:  # saque cujo dinheiro já foi gasto: o confirmado pode vir com outra descrição
            twin = _confirmed_withdrawal(conn, account_id, p, taken)
            if twin is None:  # sem o confirmado, apagar deixaria os gastos sem dinheiro: tenta na próxima vez
                continue
        if twin is None and not seen:  # sem gêmeo e a Pluggy não devolveu nada: na dúvida, mantém
            continue
        if twin is not None:
            for f in _USER_FIELDS:
                if p[f] and not twin[f]:
                    conn.execute(f"UPDATE transactions SET {f}=? WHERE id=?", (p[f], twin["id"]))
            if spent:
                taken.add(twin["id"])
                conn.execute("UPDATE transactions SET category=? WHERE id=?", (categorize.WITHDRAWAL, twin["id"]))
            # se o pendente já estava no app quando uma categoria foi desativada, o confirmado é o mesmo lançamento
            conn.execute("INSERT OR IGNORE INTO category_keep(category, tx_id) SELECT category, ? FROM category_keep "
                         "WHERE tx_id=?", (twin["id"], p["id"]))
        cheques.replace_bank_tx(conn, p["id"], twin["id"] if twin is not None else None)
        conn.execute("DELETE FROM transactions WHERE id=?", (p["id"],))
        removed += 1
    return removed


def sync_all(conn, days: int = 365, notify: Callable[[str, str], None] | None = None) -> list[tuple[str, bool, str]]:
    """Coleta cada conta Pluggy configurada; uma falhar não impede as outras. Devolve (nome, ok, mensagem).
    `notify(mensagem, nível)` recebe o andamento, inclusive as novas tentativas quando a Pluggy fica instável."""
    accounts = config.PLUGGY_ACCOUNTS
    if not accounts:
        raise RuntimeError("Pluggy não configurado (.env: PLUGGY_CLIENT_ID, PLUGGY_CLIENT_SECRET, PLUGGY_ITEM_IDS)")
    report = []
    _ctx.notify = notify
    try:
        for acc in accounts:
            name = "pluggy" if acc["slot"] == 1 and len(accounts) == 1 else f"pluggy ({acc['label'] or acc['slot']})"
            _say(f"Pluggy{' (' + acc['label'] + ')' if acc['label'] else ''}: buscando contas, transações "
                 "e investimentos…")
            try:
                report.append((name, True, sync(conn, days, acc)))
            except Exception as e:  # noqa: BLE001
                LOG.exception("Falha ao sincronizar %s", name)
                msg = friendly_error(e)
                log_sync(conn, "pluggy", False, f"{name}: {msg}")
                report.append((name, False, msg))
            conn.commit()
    finally:
        _ctx.notify = None
    return report


def bridge_institution(accounts: list[dict], fallback: str) -> str:
    """Nome da instituição numa conexão MeuPluggy (a ponte não diz o banco): vem do nome da conta corrente.
    Não usar a primeira conta que vier: a ordem muda, e o cartão (ex.: "GOLD" no Inter) virava a instituição,
    criando uma origem nova nos investimentos que era somada junto com a certa."""
    bank = next((a for a in accounts if a.get("type") == "BANK" and a.get("name")), None)
    acc = bank or next((a for a in accounts if a.get("type") != "CREDIT" and a.get("name")), None)
    if acc is None:
        return fallback
    n = acc["name"].upper().replace("BANCO ", "").strip()
    return n if len(n) <= 3 else n.title()


def sync(conn, days: int = 365, cfg: dict | None = None) -> str:
    """Coleta uma conta Pluggy (`cfg` = um item de config.PLUGGY_ACCOUNTS; sem ele, a primeira configurada)."""
    if cfg is None:
        if not config.PLUGGY_ACCOUNTS:
            raise RuntimeError("Pluggy não configurado (.env: PLUGGY_CLIENT_ID, PLUGGY_CLIENT_SECRET, PLUGGY_ITEM_IDS)")
        cfg = config.PLUGGY_ACCOUNTS[0]
    # só vagas extras (2, 3…) ganham o nome como dono; a vaga 1 fica como sempre foi, a menos que tenha nome
    owner = cfg["label"] or None
    api = Pluggy(cfg["client_id"], cfg["client_secret"])
    since = (date.today() - timedelta(days=days)).isoformat()
    n_tx = n_inv = 0
    today = date.today().isoformat()

    for item_id in cfg['item_ids']:
        item = api.get(f"/items/{item_id}")
        institution = (item.get("connector") or {}).get("name", item_id)
        accounts = api.get("/accounts", itemId=item_id).get("results", [])
        if institution.lower() == "meupluggy" and accounts:  # a ponte não é a instituição: usa o nome da conta
            institution = bridge_institution(accounts, institution)
        _say(f"Pluggy: lendo {institution} ({len(accounts)} conta(s))…")

        for acc in accounts:
            conn.execute(
                """INSERT INTO accounts(id, source, institution, name, type, balance, balance_date,
                   credit_limit, available_limit, bill_due_date, owner)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET balance=excluded.balance, balance_date=excluded.balance_date,
                   name=excluded.name, institution=excluded.institution, owner=excluded.owner,
                   credit_limit=excluded.credit_limit, available_limit=excluded.available_limit,
                   bill_due_date=excluded.bill_due_date, updated_at=CURRENT_TIMESTAMP""",
                (acc["id"], "pluggy", institution, acc.get("name"), acc.get("type"), acc.get("balance"), today,
                 (acc.get("creditData") or {}).get("creditLimit"),
                 (acc.get("creditData") or {}).get("availableCreditLimit"),
                 ((acc.get("creditData") or {}).get("balanceDueDate") or "")[:10] or None, owner),
            )
            seen: set[str] = set()
            for tx in api.transactions(acc["id"], since):
                cc =tx.get("creditCardMetadata") or {}
                conn.execute(
                    """INSERT INTO transactions(id, account_id, source, date, description, amount, source_category,
                       counterparty, payment_method, installment_number, total_installments, raw, counterparty_ispb)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET amount=excluded.amount, description=excluded.description,
                       source_category=excluded.source_category, raw=excluded.raw,
                       counterparty_ispb=excluded.counterparty_ispb""",
                    (
                        tx["id"], acc["id"], "pluggy", tx["date"][:10], tx.get("description"), _signed_amount(tx),
                        tx.get("category"), _counterparty(tx), (tx.get("paymentData") or {}).get("paymentMethod"),
                        cc.get("installmentNumber"), cc.get("totalInstallments"), json.dumps(tx, ensure_ascii=False),
                        _counterparty_ispb(tx),
                    ),
                )
                n_tx += 1
                seen.add(tx["id"])
            drop_replaced_pending(conn, acc["id"], since, seen)
            if acc.get("type") == "CREDIT":
                for bill in api.get("/bills", accountId=acc["id"]).get("results", []):
                    conn.execute(
                        "INSERT OR REPLACE INTO card_bills(id, account_id, due_date, total, minimum, raw) VALUES (?,?,?,?,?,?)",
                        (bill["id"], acc["id"], (bill.get("dueDate") or "")[:10], bill.get("totalAmount"),
                         bill.get("minimumPaymentAmount"), json.dumps(bill, ensure_ascii=False)),
                    )

        # duas pessoas na mesma corretora não podem se sobrepor: o nome vira parte da origem (só vaga 2 em diante)
        holdings_source = f"{institution.lower()} ({owner})" if cfg["slot"] > 1 else institution.lower()
        used: dict[str, int] = {}
        for inv in api.get("/investments", itemId=item_id).get("results", []):
            # vários títulos têm o mesmo nome (ex.: 4 CDBs do mesmo banco): diferencia pelo vencimento
            label = inv.get("name") or inv.get("code") or inv["id"]
            if inv.get("dueDate"):
                label += f" (venc. {inv['dueDate'][:10]})"
            used[label] = used.get(label, 0) + 1
            if used[label] > 1:
                label += f" #{used[label]}"
            conn.execute(
                """INSERT OR REPLACE INTO holdings(snapshot, source, asset, asset_type, quantity, price_usd, value_brl,
                   raw) VALUES (?,?,?,?,?,?,?,?)""",
                (today, holdings_source, label, inv.get("type"),
                 inv.get("quantity"), None, inv.get("balance") or 0,
                 # taxa, valor aplicado, impostos: para a renda fixa. Sem número de conta nem titular.
                 json.dumps({k: v for k, v in inv.items() if k not in ("number", "owner", "itemId")},
                            ensure_ascii=False)),
            )
            n_inv += 1

    msg = f"{n_tx} transações, {n_inv} investimentos"
    log_sync(conn, "pluggy", True, msg)
    return msg
