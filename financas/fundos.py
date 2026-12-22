"""Fundos: valor aplicado e rendimento a partir do extrato da conta da corretora.

A corretora não manda pela Pluggy quanto foi aplicado num fundo, só o saldo. Mas o extrato da conta tem:
- aplicação: "TED TER BCO 341 AGE … - TED APLICAÇÃO FUNDOS B"  (nome do fundo cortado: às vezes 1 letra, às vezes nada)
- resgate:   "RESGATE A1 CP High Grade FIF CIC RF CP RL"       (nome inteiro)
- IR:        "IRRF S/RESGATE FUNDOS - A1 CP High Grade FIF …"
O resgate e o IR casam pelo nome. A aplicação casa pelo pedaço de nome que sobrou; quando não sobra nada,
o usuário diz uma vez de qual fundo é aquele banco de destino (settings "fund_links") e o painel lembra.
Funções de cálculo são puras; `movements` só lê o banco.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

APPLY_RE = re.compile(r"BCO\s+(\d+).*APLICA[CÇ][AÃ]O\s+FUNDOS\s*(.*)$", re.I)
REDEEM_RE = re.compile(r"^\s*RESGATE\s+(.+)$", re.I)
IR_RE = re.compile(r"IRRF\s+S/\s*RESGATE\s+FUNDOS\s*-\s*(.+)$", re.I)


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().upper()


@dataclass
class Flow:
    when: date
    amount: float        # + aplicação, − resgate (bruto)
    ir: float = 0.0      # IR retido no resgate
    description: str = ""


@dataclass
class Pending:
    """Aplicações para um banco de destino sem nome de fundo: o usuário diz de qual fundo são."""
    key: str             # "<instituição>:<banco>"
    bank: str
    flows: list[Flow] = field(default_factory=list)
    suggestion: str | None = None

    @property
    def total(self) -> float:
        return sum(f.amount for f in self.flows)


def match_fund(hint: str, names: list[str]) -> list[str]:
    h = norm(hint)
    return [n for n in names if h and norm(n).startswith(h)]


FIT_LOW, FIT_HIGH = 0.85, 1.30   # o que o fundo devolveu (saldo + resgates) ÷ o que foi aplicado: faixa plausível


@dataclass
class AutoMatch:
    """Aplicações sem nome de fundo que o painel ligou sozinho, pelo valor e pela data."""
    bank: str
    fund: str
    flows: list[Flow]
    returned: float      # saldo de hoje + resgates (bruto) que sobram para estas aplicações
    closed: bool         # fundo já resgatado inteiro

    @property
    def total(self) -> float:
        return sum(f.amount for f in self.flows)


def classify(rows, fund_names: list[str], links: dict[str, str], institution: str,
             gross_now: dict[str, float] | None = None, auto: list | None = None):
    """rows: (date, amount, description). Devolve ({fundo: [Flow]}, [Pending]).
    Aplicações de fundos que você não tem mais (o nome bate com outro fundo, ou o resgate foi total) são ignoradas.
    gross_now ({fundo: saldo bruto de hoje}): liga sozinho as aplicações sem nome quando só UM fundo (atual ou já
    resgatado) fecha a conta "saldo + resgates − aplicações conhecidas ≈ estas aplicações"; `auto` recebe o que
    foi ligado assim. Com mais de um fundo possível, continua perguntando (sugerindo o mais provável)."""
    by_fund: dict[str, list[Flow]] = {n: [] for n in fund_names}
    pending: dict[str, Pending] = {}
    ir_by: dict[tuple, float] = {}
    redeemed_names = set()
    red_total: dict[str, float] = {}      # resgates brutos por nome (inclusive de fundos que você não tem mais)
    red_last: dict[str, date] = {}
    shown: dict[str, str] = {}            # nome como veio no extrato (para mostrar)
    closed_apps: dict[str, float] = {}    # aplicações com nome de fundo que não está mais na carteira
    current = {norm(n) for n in fund_names}
    for d, amount, desc in rows:
        m = IR_RE.search(desc or "")
        if m and amount < 0:
            ir_by[(norm(m.group(1)), d)] = ir_by.get((norm(m.group(1)), d), 0) - amount
        m = REDEEM_RE.match(desc or "")
        if m and amount > 0 and not IR_RE.search(desc or ""):
            name = norm(m.group(1))
            red_total[name] = red_total.get(name, 0.0) + amount
            shown.setdefault(name, re.sub(r"\s+", " ", m.group(1)).strip())
            red_last[name] = max(red_last.get(name, d), d)
    closed_names = sorted(n for n in red_total if n not in current)
    for d, amount, desc in rows:
        desc = desc or ""
        if IR_RE.search(desc):
            continue
        m = REDEEM_RE.match(desc)
        if m and amount > 0:
            name = norm(m.group(1))
            redeemed_names.add(name)
            for n in fund_names:
                if norm(n) == name:
                    ir = ir_by.get((name, d), 0) or next(
                        (v for (k, dd), v in ir_by.items() if k == name and abs((dd - d).days) <= 3), 0)
                    by_fund[n].append(Flow(d, -amount, ir, desc))
            continue
        m = APPLY_RE.search(desc)
        if not m or amount >= 0:
            continue
        bank, hint = m.group(1), m.group(2).strip()
        flow = Flow(d, -amount, 0.0, desc)
        if hint:
            hit = match_fund(hint, fund_names)
            if len(hit) == 1:
                by_fund[hit[0]].append(flow)
                continue
            if not hit:  # o nome é de um fundo que não está mais na carteira (ex.: resgatado todo)
                old = match_fund(hint, closed_names)
                if len(old) == 1:
                    closed_apps[old[0]] = closed_apps.get(old[0], 0.0) + flow.amount
                continue
        key = f"{norm(institution)}:{bank}"
        linked = links.get(key)
        if linked in by_fund:
            by_fund[linked].append(flow)
        elif linked is not None:  # "" = não é de nenhum fundo atual; outro nome = fundo que você já resgatou todo
            continue
        else:
            pending.setdefault(key, Pending(key, bank)).flows.append(flow)
    if gross_now is None:
        # sugestão: o fundo que tem resgate ou saldo mas nenhuma aplicação encontrada
        without = [n for n in fund_names if not any(f.amount > 0 for f in by_fund[n])]
        for p in pending.values():
            p.suggestion = without[0] if len(without) == 1 else None
    else:
        _match_by_value(pending, by_fund, fund_names, gross_now, red_total, red_last, closed_names, closed_apps,
                        auto if auto is not None else [], shown)
    for flows in by_fund.values():
        flows.sort(key=lambda f: f.when)
    return by_fund, list(pending.values())


def _match_by_value(pending: dict, by_fund: dict, fund_names: list[str], gross_now: dict[str, float],
                    red_total: dict, red_last: dict, closed_names: list[str], closed_apps: dict, auto: list,
                    shown: dict | None = None) -> None:
    """Para cada grupo sem nome: os fundos cujo dinheiro "sem origem" (saldo + resgates − aplicações conhecidas)
    cabe nessas aplicações. Fundo já resgatado só explica aplicações feitas até o último resgate dele."""
    def unexplained(name: str, is_current: bool) -> float:
        if is_current:
            apps = sum(f.amount for f in by_fund[name] if f.amount > 0)
            return float(gross_now.get(name) or 0) + red_total.get(norm(name), 0.0) - apps
        return red_total.get(name, 0.0) - closed_apps.get(name, 0.0)

    for key in sorted(pending):
        p = pending[key]
        fits = []
        for name, is_current in [(n, True) for n in fund_names] + [(n, False) for n in closed_names]:
            last = red_last.get(norm(name) if is_current else name)
            still_open = is_current and float(gross_now.get(name) or 0) > 0
            subset = [f for f in p.flows if still_open or (last and f.when <= last)]
            total = sum(f.amount for f in subset)
            u = unexplained(name, is_current)
            if total > 0 and FIT_LOW <= u / total <= FIT_HIGH:
                fits.append((name, is_current, subset, u))
        if len(fits) == 1:
            name, is_current, subset, u = fits[0]
            auto.append(AutoMatch(p.bank, name if is_current else (shown or {}).get(name, name), subset, u,
                                  not is_current))
            if is_current:
                by_fund[name].extend(subset)
            else:  # fundo que você não tem mais: some daqui, como as outras aplicações dele
                closed_apps[name] = closed_apps.get(name, 0.0) + sum(f.amount for f in subset)
            p.flows = [f for f in p.flows if f not in subset]
            if not p.flows:
                del pending[key]
            continue
        cur = [f for f in fits if f[1]]
        best = min(cur, key=lambda f: abs(f[3] / sum(x.amount for x in f[2]) - 1.05), default=None)
        p.suggestion = best[0] if best else None


def _bdays(a: date, b: date) -> int:
    from .rendafixa import bdays
    return bdays(a, b)


def open_cost(apps: list[Flow], applied: float, red_gross: float, gross_now: float, ir_now: float,
              ref: date) -> float | None:
    """Custo do que ainda está no fundo (o "valor aplicado" da corretora), descontado o que já foi resgatado.

    Sem resgate: é tudo o que foi aplicado. Com resgate, o custo do que saiu depende das cotas de cada aplicação
    (a regra é a mais antiga sai primeiro), que o extrato não traz. Mas o IR que a corretora calcula hoje é
    alíquota × (saldo − custo do que ficou): quando todas as aplicações estão na mesma faixa de IR, dá para
    voltar desse imposto ao custo. Fora disso, None (o cartão mostra só o total)."""
    if not red_gross:
        return applied
    if ir_now <= 0:
        return None
    from .rendafixa import ir_rate
    rates = {ir_rate((ref - f.when).days) for f in apps}
    if len(rates) != 1:
        return None
    cost = gross_now - ir_now / (rates.pop() / 100)
    # o custo do que ficou não pode passar do aplicado nem ser menor do que o aplicado menos o que saiu
    return cost if applied - red_gross - 0.01 <= cost <= applied + 0.01 else None


def performance(flows: list[Flow], gross_now: float, net_now: float, ref: date, idx=None,
                history_start: date | None = None, ir_now: float = 0.0) -> dict | None:
    """Aplicado, resgatado, ganho (bruto e líquido), taxa ao ano (TIR) e o que o CDI teria dado com o mesmo dinheiro.
    Separa o que continua no fundo (custo, ganho em aberto) do que já foi resgatado (custo, ganho realizado)."""
    flows = [f for f in flows if f.when <= ref]  # aplicação depois da data da cota ainda não está no saldo
    apps = [f for f in flows if f.amount > 0]
    if not apps:
        return None
    applied = sum(f.amount for f in apps)
    red_gross = -sum(f.amount for f in flows if f.amount < 0)
    ir_paid = sum(f.ir for f in flows)
    out = {"applied": applied, "n_apps": len(apps), "first": apps[0].when, "redeemed_gross": red_gross,
           "redeemed_net": red_gross - ir_paid, "ir_paid": ir_paid,
           "gain_gross": gross_now + red_gross - applied, "gain_net": net_now + red_gross - ir_paid - applied}
    out["gain_pct"] = 100 * out["gain_gross"] / applied
    cost = open_cost(apps, applied, red_gross, gross_now, ir_now, ref)
    if cost is not None:
        out["cost_open"] = cost                                    # "valor aplicado" que continua no fundo
        out["gain_open_gross"] = gross_now - cost                  # ganho do que está no fundo
        out["gain_open_net"] = net_now - cost
        out["gain_open_pct"] = 100 * (gross_now / cost - 1) if cost else 0.0
        if red_gross:
            out["cost_redeemed"] = applied - cost                  # custo do que já saiu
            out["gain_realized_gross"] = red_gross - out["cost_redeemed"]
            out["gain_realized_net"] = out["gain_realized_gross"] - ir_paid
    # extrato começou depois da primeira aplicação, ou resgatou mais do que aplicou: falta coisa
    out["incomplete"] = bool((history_start and apps[0].when - history_start < timedelta(days=20))
                             or red_gross > applied)

    def npv(r: float) -> float:
        return sum(f.amount * (1 + r) ** (_bdays(f.when, ref) / 252) for f in flows) - gross_now

    if _bdays(apps[0].when, ref) >= 21:
        lo, hi = -0.99, 10.0
        if npv(lo) < 0 < npv(hi):
            for _ in range(100):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if npv(mid) < 0 else (lo, mid)
            out["annual_pct"] = 100 * (lo + hi) / 2
    if idx is not None and getattr(idx, "ok", False) and min(idx.cdi, default=ref) <= apps[0].when:
        cdi_end = sum(f.amount * idx.cdi_factor(f.when, ref) for f in flows)  # mesmo dinheiro, mesmas datas
        out["cdi_gain"] = cdi_end + red_gross - applied
        if out["cdi_gain"] > 0:
            out["pct_of_cdi"] = 100 * out["gain_gross"] / out["cdi_gain"]
    return out


def movements(conn, institution: str, fund_names: list[str], links: dict[str, str],
              gross_now: dict[str, float] | None = None, auto: list | None = None):
    """Lê o extrato das contas da instituição (ex.: XP) e separa as movimentações por fundo."""
    rows = conn.execute(
        """SELECT t.date, t.amount, t.description FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE lower(a.institution) = lower(?) AND (t.description LIKE '%FUNDOS%' OR t.description LIKE 'RESGATE %')
           ORDER BY t.date""", (institution,)).fetchall()
    start = conn.execute(
        """SELECT MIN(t.date) FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE lower(a.institution) = lower(?)""", (institution,)).fetchone()[0]
    parsed = [(date.fromisoformat(r[0][:10]), float(r[1]), r[2]) for r in rows]
    by_fund, pending = classify(parsed, fund_names, links, institution, gross_now, auto)
    return by_fund, pending, (date.fromisoformat(start[:10]) if start else None)


def load_links(conn) -> dict[str, str]:
    from . import settings
    try:
        return json.loads(settings.get(conn, "fund_links") or "{}")
    except ValueError:
        return {}


def save_link(conn, key: str, fund: str | None) -> None:
    """Liga as aplicações para um banco a um fundo ("" = nenhum fundo atual; None = desfaz e pergunta de novo)."""
    from . import settings
    links = load_links(conn)
    if fund is None:
        links.pop(key, None)
    else:
        links[key] = fund
    settings.set_(conn, "fund_links", json.dumps(links, ensure_ascii=False))
