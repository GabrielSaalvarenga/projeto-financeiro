"""O painel financeiro (as telas). Quem o executa é financas/ui/app.py, com a proteção contra erros.

Somente consulta e registro manual de fatos (empréstimos, carro, contas).
Não existe nenhuma ação de pagamento ou movimentação de dinheiro.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from financas import __version__, analytics, backup, config, logs, periodo, settings  # noqa: E402
from financas import categorias, cheques, correcoes, dinheiro, pessoas, produtos  # noqa: E402
from financas import sync as syncjob  # noqa: E402
from financas.categorize import (CASH_ACCOUNT, CHECK_ACCOUNT, OWN_ACCOUNTS, OLD_WITHDRAWAL, PERSON_PAYMENT, UNASSIGNED, WITHDRAWAL, add_product_link, add_rule, all_categories, all_tags, delete_product_link,  # noqa: E402
                                 delete_rule, non_spending, normalize, recategorize, set_comment, set_tag,
                                 purchase_key, store_pattern)
from financas.db import local_time  # noqa: E402
from financas.db import session as db_session  # noqa: E402

from financas.ui import theme as visual  # noqa: E402

logs.setup()  # erros das telas vão para <pasta de dados>/erros.log

SERIES = visual.series()  # paleta categórica em ordem fixa (por tema) — nunca ciclada
OTHER = visual.palette()["other"]
C_IN, C_OUT = visual.palette()["in"], visual.palette()["out"]  # entrada / saída: mesma cor em todas as telas
TOP_N = 7

ENV_NAME = os.getenv("FIN_ENV_NAME", "")
st.set_page_config(page_title="[DEV] Painel Financeiro" if ENV_NAME == "dev" else "Painel Financeiro",
                   page_icon=":material/account_balance_wallet:", layout="wide")
visual.inject_css()
if ENV_NAME in ("dev", "prod", "demo"):  # faixa fixa no topo: impossível confundir os ambientes
    bg, label = {"dev": ("#B54708", "Desenvolvimento · dados de teste (clone de prod). Nada aqui afeta produção."),
                 "demo": ("#1F65BD", "Demonstração · todos os dados são fictícios"),
                 "prod": ("#1E6B34", "Produção · dados reais")}[ENV_NAME]
    st.markdown(f"""<style>
      .env-banner {{position:fixed;top:0;left:0;right:0;z-index:999999;background:{bg};color:#fff;text-align:center;
                   font-weight:600;padding:{'1px' if ENV_NAME == 'prod' else '4px'} 12px;
                   font-size:{'11px' if ENV_NAME == 'prod' else '12.5px'};letter-spacing:.2px}}
      .stApp {{padding-top:{'16px' if ENV_NAME == 'prod' else '26px'}}}
    </style><div class="env-banner">{label}</div>""", unsafe_allow_html=True)


MES_ABR = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
MESES = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto", "Setembro", "Outubro",
         "Novembro", "Dezembro"]


def month_name(ym: str) -> str:
    """'2026-03' -> 'Março 2026'."""
    y, m = ym.split("-")
    return f"{MESES[int(m) - 1]} {y}"


def brl(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _read_date(bill: dict, key: str = "read_curr") -> date | None:
    """Data de leitura da Cemig ("dd/mm" no PDF) com o ano do mês de referência."""
    if not bill.get(key):
        return None
    d, m = map(int, bill[key].split("/"))
    y, ref_m = map(int, bill["ref_month"].split("-"))
    return date(y + (1 if m < ref_m - 6 else 0), m, d)


def fold_categories(df: pd.DataFrame, col: str, value: str) -> tuple[pd.DataFrame, dict]:
    """Top N categorias por valor + 'Outros'; cor presa à categoria, não ao ranking do mês."""
    order = df.groupby(col)[value].sum().sort_values(ascending=False).index.tolist()
    keep = order[:TOP_N]
    df = df.assign(**{col: df[col].where(df[col].isin(keep), "Outros")})
    cmap = {c: SERIES[i] for i, c in enumerate(keep)}
    cmap["Outros"] = OTHER
    return df, cmap


PERIODS = periodo.CAL_PRESETS  # Gastos, Entradas e Visão geral: meses de calendário (Investimentos conta para trás)
PERIOD_HELP = ("Meses de calendário. Mês atual: do dia 1 até hoje. Mês passado: o mês anterior inteiro. "
               "3m, 6m e 1 ano: este mês e os anteriores inteiros (3m em dezembro = outubro, novembro e dezembro). "
               "YTD: desde 1º de janeiro. Personalizado: as datas que você escolher.")


def period_bar(key: str, options: list[str] = PERIODS, label: str = "Período") -> str:
    """Os botões de período. Um valor antigo guardado na sessão volta para o primeiro (Mês atual)."""
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    return st.segmented_control(label, options, key=key, label_visibility="collapsed", help=PERIOD_HELP) or options[0]


def _period_words(per: str, lo: date, hi: date, today: date) -> str:
    """'em dezembro, do dia 1 ao dia 6' · 'em novembro (mês fechado)' · 'de outubro a dezembro' · 'desde o início'."""
    def nm(d: date) -> str:
        return MESES[d.month - 1].lower() + ("" if d.year == today.year else f" de {d.year}")
    a, b = nm(lo), nm(hi)
    if per == "Desde o início":
        return "desde o início"
    if per == "YTD":
        return f"em {lo.year}"
    if lo.strftime("%Y-%m") == hi.strftime("%Y-%m"):
        if lo.day == 1 and hi == periodo.month_end(hi):
            return f"em {a} (mês fechado)"
        if lo.day == 1 and hi == today:
            return f"em {a}, do dia 1 ao dia {hi.day}"
        return "no período"
    if lo.day == 1 and per != "Personalizado":
        return f"de {a} a {b}"
    return "no período"


def custom_dates(key: str, first: date, today: date) -> tuple[date, date]:
    """Datas do Personalizado (de / até). Enquanto só o início foi escolhido, vale aquele dia."""
    if not isinstance(st.session_state.get(key), (tuple, list)):
        st.session_state[key] = (max(first, periodo.months_back(today, 6)), today)
    picked = st.date_input("De / até", min_value=first, max_value=today, format="DD/MM/YYYY", key=key)
    picked = tuple(picked) if isinstance(picked, (tuple, list)) else (picked,)
    return picked if len(picked) == 2 else (picked[0], picked[0])


def spend_window(sp: pd.DataFrame, per: str, today: date, custom: tuple | None = None, col: str = "value",
                 noun: str = "Gasto", more_is_good: bool = False):
    """Recorte dos gastos (ou das entradas) de um período -> (lançamentos, total, rótulo, nota em HTML, meses, meses-equivalentes).

    Meses de calendário (`periodo.calendar_range`): uma definição só para a Visão geral, Gastos e Entradas, e o
    mesmo período dá o mesmo número nas telas. Em Mês atual, Mês passado e 3m o total é comparado com a média dos mesmos
    recortes antes (Mês atual em 6/12: dias 1 a 6 de novembro, outubro e setembro). Em Entradas (`more_is_good`), ficar
    acima da média aparece em verde.
    """
    first = sp["date"].min().date() if not sp.empty else today
    lo, hi = periodo.calendar_range(per, today, first, custom)
    day = sp["date"].dt.date
    win = sp[(day >= lo) & (day <= hi)]
    total = float(win[col].sum())
    sel = [m.strftime("%Y-%m") for m in pd.period_range(lo, hi, freq="M")]
    n_months = max(1.0, ((hi - lo).days + 1) / 30.4375)
    label = f"{noun} {_period_words(per, lo, hi, today)}"
    dates = f"de {lo:%d/%m/%Y} a {hi:%d/%m/%Y}"
    step = {periodo.CUR_MONTH: 1, periodo.LAST_MONTH: 1, "3m": 3}.get(per)
    if step:
        prev = []
        for k in range(1, 4):  # até 3 recortes iguais antes deste (mesmos dias do mês), só os que os dados cobrem
            a_, b_ = periodo.previous_blocks(lo, hi, step, k)
            if a_ >= first.replace(day=1):
                prev.append(float(sp.loc[(day >= a_) & (day <= b_), col].sum()))
        avg = sum(prev) / len(prev) if prev else 0
        if avg > 0:
            diff = 100 * (total - avg) / avg
            word, cls, ico = ("acima da", "up", "arrow_upward") if diff > 0 else ("abaixo da", "down", "arrow_downward")
            if more_is_good:
                cls = "down" if cls == "up" else "up"  # verde quando entrou mais
            what = ("mês" if len(prev) == 1 else "meses") if step == 1 else ("trimestre" if len(prev) == 1 else "trimestres")
            n_txt = "" if len(prev) == 1 else f"{len(prev)} "
            same = f" (dia 1 ao dia {hi.day})" if hi != periodo.month_end(hi) and step == 1 else \
                (" (até o mesmo dia)" if hi != periodo.month_end(hi) else "")
            return win, total, label, (f'<span class="pf-delta {cls}">{visual.icon(ico)} {abs(diff):.0f}% {word} média</span> '
                                       f'· {dates} · média {"do" if len(prev) == 1 else "dos"} {n_txt}{what} '
                                       f'anterior{"es" if len(prev) > 1 else ""}{same}: {brl(avg)}'), sel, n_months
        return win, total, label, f"{dates} · ainda sem período anterior para comparar.", sel, n_months
    note = dates + (f" · média de {brl(total / n_months)} por mês" if n_months > 1.5 else "")
    return win, total, label, note, sel, n_months


def style(fig, height=340, month_axis=True, money=True):
    fig.update_layout(height=height, margin=dict(l=8, r=28 if month_axis else 8, t=24, b=8), legend_title_text="",
                      bargap=0.45, hovermode="x unified" if fig.data and fig.data[0].type == "scatter" else "closest")
    fig.update_yaxes(gridcolor="rgba(128,128,128,0.15)", zeroline=False, tickprefix="R$ " if money else "", separatethousands=True)
    fig.update_xaxes(showgrid=False, type="category" if month_axis else None,
                     **({"tickangle": 0, "dtick": 1} if month_axis else {}))
    if month_axis:
        months = sorted({str(x) for t in fig.data for x in (t.x if t.x is not None else [])})
        if months and all(re.fullmatch(r"\d{4}-\d{2}", m) for m in months):
            fig.update_xaxes(categoryorder="array", categoryarray=months, tickmode="array", tickvals=months,
                             ticktext=[f"{MES_ABR[int(m[5:]) - 1]}/{m[2:4]}" if len(months) <= 6 else
                                       MES_ABR[int(m[5:]) - 1] + (f"<br>’{m[2:4]}" if i == 0 or m[5:] == "01" else "")
                                       for i, m in enumerate(months)])
    else:
        fig.update_xaxes(tickformat="%m/%Y")
    visual.style_figure(fig)
    return fig


# ------------------------------------------------------------------ tema, backup automático, ver backup
THEME_FILE = Path.cwd() / ".streamlit" / "config.toml"  # o Streamlit lê o tema daqui (pasta onde o painel roda)
THEME_MARK = "# gerado pelo painel (aba Configurações) — pode apagar para voltar ao padrão"


def apply_theme(theme: str) -> bool | None:
    """Grava o tema na configuração do Streamlit. True = mudou (recarregar a página); None = arquivo próprio."""
    text = THEME_MARK + "\n" + visual.config_text(theme)
    current = THEME_FILE.read_text(encoding="utf-8") if THEME_FILE.exists() else None
    if current is not None and THEME_MARK not in current:
        return None  # configuração escrita à mão: não mexer
    if current == text:
        return False
    THEME_FILE.parent.mkdir(exist_ok=True)
    THEME_FILE.write_text(text, encoding="utf-8")
    return True


def reload_page() -> None:
    """O tema só vale para a página carregada depois da mudança: recarrega (após o Streamlit reler o arquivo)."""
    import streamlit.components.v1 as components
    components.html("<script>setTimeout(() => window.parent.location.reload(), 1500)</script>", height=0)


ENERGY_PROVIDERS = ("cemig", "edp")  # distribuidoras de energia com leitor de PDF
PROVIDER_NAMES = {"cemig": "Cemig", "edp": "EDP", "cesama": "Cesama"}


def backup_label(b: dict) -> str:
    return f"{b['created']:%d/%m/%Y %H:%M}" + {"manual": " · manual",
                                                backup.SAFETY_KIND: " · antes de restaurar"}.get(b["kind"], "")


if "booted" not in st.session_state:  # uma vez por visita: tema salvo e backup automático
    st.session_state.booted = True
    with db_session() as conn:
        saved_theme = settings.get(conn, "theme")
    if apply_theme(saved_theme):
        st.info("Aplicando o tema salvo…")
        reload_page()
        st.stop()
    try:
        made = backup.auto()
        if made:
            st.toast(f"Backup automático feito ({made.name})")
    except Exception as e:  # noqa: BLE001 — backup nunca derruba o painel
        st.toast(f"Backup automático falhou: {e}")

views = {"Dados atuais": None} | {f"Backup de {backup_label(b)}": b["path"] for b in backup.list_backups()}
if st.session_state.pop("_view_reset", False) or st.session_state.get("view") not in views:
    st.session_state["view"] = "Dados atuais"
VIEW = views[st.sidebar.selectbox("Ver dados de", list(views), key="view")]
DB = backup.open_for_view(VIEW) if VIEW else config.DB_PATH


@contextmanager
def session():
    """Banco do painel: o atual, ou o backup escolhido em "Ver dados de" (somente leitura)."""
    try:
        with db_session(DB, readonly=VIEW is not None) as conn:
            yield conn
    except sqlite3.OperationalError as e:
        if VIEW is not None and "readonly" in str(e):
            st.error("Você está vendo um backup: nada é gravado. Volte para **Dados atuais** em \"Ver dados de\" "
                     "para fazer alterações.")
            st.stop()
        raise


@st.dialog("Restaurar este backup")
def restore_dialog(path: Path, label: str) -> None:
    st.markdown(f"Os dados do app voltam a ser os do **{label.lower()}**. Tudo o que mudou depois disso "
                "(sincronizações, correções, empréstimos, regras) deixa de existir nos dados atuais.")
    st.markdown("**Dá para desfazer:** antes de restaurar, o app guarda os dados de agora num backup "
                "“antes de restaurar”, que aparece em **Ver dados de**.")
    _job = syncjob.current()
    if _job is not None and _job.running:
        st.warning("Há uma sincronização em andamento. Espere ela terminar para restaurar.")
        return
    ok = st.checkbox("Entendi: quero trocar os dados atuais pelos deste backup")
    if st.button("Restaurar", type="primary", icon=":material/restore:", disabled=not ok):
        with st.spinner("Restaurando…"):
            safety = backup.restore(path)
        st.session_state["_view_reset"] = True  # o seletor já foi desenhado: troca na próxima rodada
        st.session_state["restore_msg"] = (f"Dados restaurados para o **{label.lower()}**. Os dados de antes ficaram "
                                           f"no backup de {safety.stem.removeprefix('backup-')[:10]} · antes de "
                                           "restaurar, em **Ver dados de**.")
        st.rerun()


if VIEW:
    st.warning(f"Você está vendo os dados do **{st.session_state['view'].lower()}** — somente leitura.")
    if st.sidebar.button("Restaurar este backup", icon=":material/restore:", use_container_width=True,
                         help="Volta os dados do app para os deste backup. Os dados atuais ficam guardados antes."):
        restore_dialog(VIEW, st.session_state["view"])
if msg := st.session_state.pop("restore_msg", None):
    st.success(msg, icon=":material/check_circle:")

OWNER_DEFAULT = "Conta principal"  # contas sem nome de dono, quando há mais de uma conta Pluggy
with session() as conn:
    df = analytics.transactions(conn)
    _owners = sorted({r[0] or OWNER_DEFAULT for r in conn.execute("SELECT owner FROM accounts WHERE source='pluggy'")})
    CARD_NAMES = produtos.card_names(conn)  # apelidos dos cartões pelo final ("1234" → "físico")
OWNER = None  # filtro "Pessoa": só aparece quando há mais de uma conta Pluggy com dados
if len(_owners) > 1:
    _pick = st.sidebar.selectbox("Pessoa / conta", ["Todas"] + _owners, key="owner")
    OWNER = None if _pick == "Todas" else _pick
    if OWNER and not df.empty:
        df = df[df["owner"].fillna(OWNER_DEFAULT) == OWNER]

# ---------------- navegação: menu agrupado e um endereço por tela (?tela=gastos)
NAV_ICONS = {"Começar": "flag", "Visão geral": "space_dashboard", "Gastos": "receipt_long", "Produtos": "shopping_bag",
             "Entradas": "savings", "Cheques": "money_bag", "Pessoas": "groups",
             "Cartão": "credit_card", "Previsão": "event_upcoming", "Contas de consumo": "bolt",
             "Empréstimos e vendas": "handshake", "Carro": "directions_car", "Investimentos": "trending_up",
             "Sincronizar": "sync", "Configurações": "settings"}
NAV_GROUPS = [("", ["Visão geral"]),
              ("Dia a dia", ["Gastos", "Produtos", "Entradas", "Cheques", "Cartão", "Contas de consumo", "Pessoas"]),
              ("Compromissos", ["Empréstimos e vendas", "Previsão"]),
              ("Patrimônio", ["Investimentos", "Carro"]),
              ("Painel", ["Sincronizar", "Configurações", "Começar"])]
SLUGS = {"Começar": "comecar", "Visão geral": "visao-geral", "Gastos": "gastos", "Produtos": "produtos",
         "Entradas": "entradas", "Cheques": "cheques", "Pessoas": "pessoas",
         "Cartão": "cartao", "Previsão": "previsao", "Contas de consumo": "contas", "Empréstimos e vendas": "emprestimos",
         "Carro": "carro", "Investimentos": "investimentos", "Sincronizar": "sincronizar", "Configurações": "configuracoes"}
BY_SLUG = {v: k for k, v in SLUGS.items()}

_q = st.query_params.get("tela")
if _q in BY_SLUG and _q != st.session_state.get("_tela_seen"):
    st.session_state["page"] = BY_SLUG[_q]  # veio do endereço: link, recarregar a página ou "voltar" do navegador
elif st.session_state.get("page") not in NAV_ICONS:  # instalação nova (sem conexões nem dados): abre no passo a passo
    from financas import connections
    fresh = df.empty and not any(connections.is_configured(s) for s in connections.SOURCES)
    st.session_state["page"] = "Começar" if fresh else "Visão geral"
with session() as conn:
    CHECKS_ON = cheques.enabled(conn)  # opcional (Configurações → Cheques): desligado, some do menu e dos avisos
if st.session_state["page"] == "Cheques" and not CHECKS_ON:
    st.session_state["page"] = "Visão geral"
page = st.session_state["page"]
st.session_state["_tela_seen"] = SLUGS[page]
if st.query_params.get("tela") != SLUGS[page]:
    st.query_params["tela"] = SLUGS[page]


def _nav(name: str) -> None:
    st.session_state["page"] = name


def goto_cash() -> None:
    """Abre Gastos no bloco Dinheiro físico, já com a saída aberta."""
    st.session_state["page"] = "Gastos"
    st.session_state["din_open"] = True


def cash_sources(bal: dict) -> str:
    """De onde veio o dinheiro que espera saída: "R$ 300,00 de saques · R$ 500,00 de dinheiro recebido"."""
    return " · ".join(f"{brl(v)} {name}" for v, name in ((bal["withdrawn"], "de saques"),
                                                         (bal["received"], "de dinheiro recebido")) if v)


with session() as conn:
    CASH = dinheiro.balance(conn)  # dinheiro que espera saída: o aviso fica à vista em todas as telas
if CASH["total"] or CASH["short"]:
    st.sidebar.button("Dinheiro a conferir" if CASH["short"] else f"Falta dar saída: {brl(CASH['total'])}", key="nav_saque",
                      icon=":material/local_atm:", on_click=goto_cash, type="primary", use_container_width=True,
                      help=(f"{cash_sources(CASH)}. " if CASH["total"] else "").replace("$", "\\$")
                           + "O aviso some quando todo o dinheiro tiver saída.")

for _group, _names in NAV_GROUPS:
    if _group:
        st.sidebar.html(f'<p class="pf-navgroup">{_group}</p>')
    for _n in _names:
        if _n == "Cheques" and not CHECKS_ON:
            continue
        st.sidebar.button(_n, key=f"nav_{SLUGS[_n]}", icon=f":material/{NAV_ICONS[_n]}:", on_click=_nav, args=(_n,),
                          type="secondary" if _n == page else "tertiary", use_container_width=True)


# ------------------------------------------------------------------ sincronização em segundo plano
# Roda fora da tela (financas.sync.start): dá para trocar de aba enquanto ela trabalha. Toda tela mostra
# um aviso com o que está acontecendo agora, inclusive quando a Pluggy fica instável e o app tenta de novo.
_SYNC_ICON = {"info": ":material/sync:", "warn": ":material/warning:", "ok": ":material/check_circle:"}


def _ago(t: datetime) -> str:
    s = int((datetime.now() - t).total_seconds())
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60:02d} s"


@st.fragment(run_every=2)
def _sync_live(detailed: bool = False) -> None:
    job = syncjob.current()
    if job is None:
        return
    if not job.running:
        if st.session_state.get("_sync_reloaded") != job.id:  # acabou: recarrega tudo com os dados novos
            st.session_state["_sync_reloaded"] = job.id
            st.rerun()
        return
    _, level, msg = job.last
    head = f"**Sincronizando há {_ago(job.started)}.** {msg}"
    if level == "warn":
        st.warning(f"{head}  \nPode continuar usando o painel; aviso aqui quando terminar.", icon=":material/warning:")
    else:
        st.info(f"{head}  \nPode continuar usando o painel enquanto isso.", icon=":material/sync:")
    if detailed:
        _sync_events(job)


def _sync_events(job) -> None:
    for t, level, msg in job.events:
        st.markdown(f"{_SYNC_ICON.get(level, '')} `{t:%H:%M:%S}` {msg}")


_sjob = syncjob.current()
if _sjob is not None and _sjob.running and page != "Sincronizar":
    _sync_live()
elif (_sjob is not None and not _sjob.running and st.session_state.get("_sync_toast") != _sjob.id
      and (datetime.now() - _sjob.finished).total_seconds() < 120):
    st.session_state["_sync_toast"] = _sjob.id
    st.session_state["_sync_reloaded"] = _sjob.id
    _fails = [r for r in _sjob.report if not r[1]]
    if _fails:
        st.toast("Sincronização concluída com avisos: " + "; ".join(f"{n}: {m}" for n, m in
                 ((r[0], r[2]) for r in _fails))[:300] + " — detalhes em Sincronizar.", icon=":material/warning:")
    else:
        st.toast("Sincronização concluída. Dados atualizados.", icon=":material/check_circle:")


UNSORTED = ["Outros", "Pix enviado"]  # categorias de quem não caiu em nenhuma regra

_METHODS = {"PIX": "Pix", "TED": "TED", "DOC": "DOC", "BOLETO": "Boleto", "CARD": "Cartão", "DEBIT": "Débito"}


def paid_with(r) -> str:
    """Como foi pago: crédito, débito ou Pix, e de qual banco; no cartão, os 4 últimos dígitos e o apelido.

    O nome da conta ("GOLD") não aparece: o que importa é o meio e o banco (pedido do dono em 20/12/2026).
    Do cartão aparecem só os 4 últimos dígitos (pedido de 14/11/2026); nunca o número inteiro."""
    def txt(v):
        return "" if v is None or pd.isna(v) else str(v).strip()
    name = re.sub(r"[\s*·.-]*\d{4,}[\d\s*.-]*", " ", txt(getattr(r, "account_name", None))).strip()
    inst = visual.institution_name(getattr(r, "institution", None)) if txt(getattr(r, "institution", None)) else ""
    method = _METHODS.get(txt(getattr(r, "payment_method", None)).upper(), "")
    if txt(getattr(r, "account_type", None)) == "CREDIT":
        tail = txt(getattr(r, "card_tail", None))
        nick = CARD_NAMES.get(tail, "") if tail else ""
        return (" ".join(x for x in ("Crédito", inst or name) if x) + (f" · final {tail}" if tail else "")
                + (f" ({nick})" if nick else ""))
    where = inst or name or "Conta"
    if not method and inst.lower() == "wise":  # o Wise só tem o cartão de débito da viagem
        method = "Débito"
    return f"{method} · {where}" if method else where


def entry_item(r, value: float, value_class: str = "") -> dict:
    """Um lançamento como linha de extrato: quem/o quê em cima; categoria, produto, subdivisão, parcela e banco embaixo."""
    def has(v):
        return v is not None and not pd.isna(v) and str(v).strip() != ""
    cp, desc = str(r.counterparty or "").strip(), str(r.description or "").strip()
    cat = r.category + (f" › {r.product}" if has(getattr(r, "product", None)) else "")
    parts = [desc if cp and desc and desc != cp else "", cat,
             str(r.tag) if has(getattr(r, "tag", None)) else ""]
    n, tot = getattr(r, "installment_number", None), getattr(r, "total_installments", None)
    if has(n) and has(tot):
        parts.append(f"parcela {int(n)} de {int(tot)}")
    parts.append(paid_with(r))
    note = getattr(r, "comment", None)
    if has(note):  # o comentário do dono aparece por último, entre aspas
        note = " ".join(str(note).split())
        parts.append(f"“{note[:80]}…”" if len(note) > 80 else f"“{note}”")
    return {"date": r.date.date() if hasattr(r.date, "date") else r.date, "title": cp or desc or "Sem descrição",
            "sub": " · ".join(x for x in parts if x), "category": r.category, "value": float(value),
            "value_class": value_class}

def rule_name(r) -> str:
    """Nome sugerido para "sempre que aparecer este nome": quem recebeu; na compra no cartão, só a loja (as duas
    primeiras palavras), porque a cidade e o código que o banco põe depois mudam de uma compra para outra."""
    def txt(v) -> str:
        return "" if v is None or pd.isna(v) else str(v).strip()
    if txt(r.counterparty):
        return txt(r.counterparty)
    if txt(getattr(r, "account_type", None)) == "CREDIT":
        return store_pattern(txt(r.description))
    return txt(r.description)


def goto_product(tx_id: str) -> None:
    """Abre Produtos com esta compra já escolhida no cadastro."""
    st.session_state["pr_tx"] = tx_id
    st.session_state["page"] = "Produtos"


def goto(name: str) -> None:
    """Leva a outra seção (usar em on_click): o valor clicado cai no detalhe que o explica."""
    st.session_state["page"] = name


def goto_unsorted() -> None:
    """Abre Gastos nos últimos 3 meses, filtrado nos lançamentos que não caíram em nenhuma regra."""
    st.session_state["gs_periodo"] = "3m"
    st.session_state["gs_cats"] = list(UNSORTED)
    st.session_state["page"] = "Gastos"


def _more_rows(key: str) -> None:
    st.session_state[f"{key}_n"] = st.session_state.get(f"{key}_n", 30) + 30


def ledger_rows(ordered: pd.DataFrame, value_col: str, key: str, refund_green: bool = False) -> None:
    """Extrato por dia em que cada linha abre o detalhe do lançamento. Mostra 30 por vez."""
    if ordered.empty:
        st.html('<div class="ft-empty">Nada para mostrar ainda.</div>')
        return
    n = st.session_state.get(f"{key}_n", 30)
    totals = ordered.groupby(ordered["date"].dt.date)[value_col].sum()
    last = None
    with st.container(key=f"lg_{key}"):
        for i, r in enumerate(ordered.head(n).itertuples()):
            v = float(getattr(r, value_col))
            it = entry_item(r, v, "in" if refund_green and v < 0 else "")
            st.html(visual.day_html(it["date"], brl(totals[it["date"]])) if it["date"] != last
                    else '<hr class="pf-sep">')
            last = it["date"]
            a_, b_ = st.columns([12, 1], vertical_alignment="center")
            a_.html(visual.row_html(visual.mark(it["category"], "category"), it["title"], it["sub"], brl(v),
                                    value_class=it["value_class"]))
            if b_.button("", icon=":material/chevron_right:", key=f"lgo_{key}_{i}", type="tertiary",
                         help="Ver o detalhe e corrigir"):
                tx_dialog(r.id)
    if len(ordered) > n:
        visual.scope(f"Aparecem os {n} lançamentos mais recentes de {len(ordered)}.")
        st.button("Mostrar mais 30", key=f"{key}_more", icon=":material/expand_more:", on_click=_more_rows, args=(key,))


def loan_redirect(row, by_rule: bool) -> None:
    """Escolheram "Empréstimo concedido" ao corrigir uma saída: NADA é gravado aqui. Abre o Novo empréstimo com essa
    saída já escolhida, para preencher pessoa, juros e devolução; só o "Registrar empréstimo" grava (e aí a saída
    vira Empréstimo concedido). Antes, só a categoria mudava: a saída sumia dos gastos sem virar empréstimo."""
    ss = st.session_state
    for k in [k for k in ss if k.startswith("ln_")]:
        del ss[k]
    note = getattr(row, "comment", None)
    ss.update(page="Empréstimos e vendas", ln_open=True, ln_pre_tx=row.id,
              ln_src="Compra no cartão" if getattr(row, "account_type", None) == "CREDIT" else "Pix ou TED da conta")
    if isinstance(note, str) and note.strip():
        ss["ln_note"] = note.strip()
    ss["emp_info"] = ("**Nada foi gravado ainda.** Para marcar uma saída como empréstimo, complete os dados abaixo "
                      "(pessoa, juros e devolução) e clique em **Registrar empréstimo**. Se fechar, a saída fica como "
                      "estava." + (" Empréstimo não vira regra “sempre que aparecer este nome”: cada um é registrado "
                                   "aqui, um a um." if by_rule else ""))


def fix_request(row, new_cat: str | None, scope_: str, name: str, tag: str | None) -> dict:
    """Pedido de correção ainda NÃO gravado: vai para a tela de confirmação."""
    def txt(v) -> str:
        return "" if v is None or pd.isna(v) else str(v).strip()
    amount = float(getattr(row, "amount", None) if pd.notna(getattr(row, "amount", None)) else -row.value)
    return {"tx_id": row.id, "label": " · ".join(x for x in (f"{row.date:%d/%m/%Y}", txt(row.counterparty) or
                                                               txt(row.description), brl(abs(amount))) if x),
            "amount": amount, "date": row.date.date(), "old": row.category, "new": new_cat, "rule": scope_ != "Só este lançamento",
            "name": name, "tag": tag, "old_tag": txt(getattr(row, "tag", None)) or None}


def fix_confirm_body(p: dict, in_dialog: bool) -> None:
    """Confirmação antes de gravar qualquer troca de categoria: mostra de onde para onde e o efeito nos gastos."""
    ns = non_spending()
    new = p["new"] or "categoria automática (pelas regras)"
    st.markdown("**Confira antes de salvar**")
    lines = [visual.row_html("", "Lançamento", "", p["label"]),
             visual.row_html("", "Categoria hoje", "", p["old"] or "—"),
             visual.row_html("", "Vai ficar", "", new)]
    if p["rule"]:
        with session() as conn:
            pat = normalize(p["name"])
            rows = conn.execute("SELECT description, counterparty FROM transactions WHERE manual_category IS NULL")
            n = sum(f" {pat} " in f" {normalize(f'{r[0] or ''} {r[1] or ''}')} " for r in rows)
        lines.append(visual.row_html("", "Vale para", "", f"todo lançamento com “{p['name']}” ({n} hoje e os futuros)"))
    else:
        lines.append(visual.row_html("", "Vale para", "", "só este lançamento"))
    if p["tag"] != p["old_tag"]:
        lines.append(visual.row_html("", "Subdivisão", "", p["tag"] or "nenhuma"))
    visual.rows(lines)
    if p["new"] and p["amount"] < 0:
        if p["new"] == WITHDRAWAL and p["old"] != WITHDRAWAL:
            with session() as conn:
                start = dinheiro.since(conn)
            st.info(f"Vira um saque de **{brl(abs(p['amount']))}**: continua nos gastos como "
                    + (f"**{OLD_WITHDRAWAL}**, sem pedir saída, porque é de antes de {start:%d/%m/%Y}, a data de início "
                       "do controle." if start and p["date"] < start else
                       f"**{UNASSIGNED}** até você dizer para onde o dinheiro foi."), icon=":material/local_atm:")
        elif p["new"] in ns and p["old"] not in ns:
            st.warning(f"Esta saída de **{brl(abs(p['amount']))}** vai **sair dos gastos** (como {p['new']}).",
                       icon=":material/warning:")
        elif p["new"] not in ns and p["old"] in ns:
            st.info(f"Esta saída passa a **contar como gasto** ({p['new']}).", icon=":material/info:")
    if p["new"] == p["old"] and p["tag"] == p["old_tag"]:
        st.info("Nada muda: a categoria escolhida é a mesma de hoje.")
    c1, c2 = st.columns(2)
    if c1.button("Confirmar e salvar", type="primary", key=f"fixok_{p['tx_id']}", use_container_width=True,
                 icon=":material/check:", disabled=VIEW is not None):
        try:
            with session() as conn:
                if p["tag"] != p["old_tag"]:
                    set_tag(conn, p["tx_id"], p["tag"])
                if p["rule"]:
                    n, _ = correcoes.set_rule(conn, p["name"], p["new"], tx_id=p["tx_id"])
                    msg = f"Regra criada: **{p['name']}** → **{p['new']}** ({n} lançamento(s) com esse nome)."
                elif p["new"] != p["old"] or p["new"] is None:
                    correcoes.set_category(conn, p["tx_id"], p["new"])
                    msg = f"Lançamento corrigido para **{new}**."
                else:
                    msg = "Subdivisão salva."
        except correcoes.Blocked as e:
            st.session_state.pop("fix_pending", None)
            st.session_state["fix_msg"] = str(e)
            st.rerun()
        st.session_state.pop("fix_pending", None)
        st.session_state["fix_msg"] = msg + " Errou? Use **Histórico de correções → Desfazer**, em Gastos."
        st.rerun()
    if c2.button("Voltar e corrigir", key=f"fixback_{p['tx_id']}", use_container_width=True,
                 icon=":material/arrow_back:"):
        st.session_state.pop("fix_pending", None)
        st.rerun(scope="fragment") if in_dialog else st.rerun()


@st.dialog("Confirmar correção")
def fix_confirm_dialog(p: dict) -> None:
    fix_confirm_body(p, in_dialog=False)


@st.dialog("Desfazer correção")
def undo_dialog(c: dict) -> None:
    st.markdown(f"**{c['label']}**")
    st.markdown(correcoes.describe(c))
    visual.scope("A categoria volta a ser a de antes desta correção."
                 + (" O empréstimo registrado é apagado." if c["kind"] == "emprestimo" else ""))
    c1, c2 = st.columns(2)
    if c1.button("Desfazer", type="primary", use_container_width=True, icon=":material/undo:",
                 disabled=VIEW is not None):
        try:
            with session() as conn:
                st.session_state["fix_msg"] = correcoes.undo(conn, c["id"])
        except correcoes.Blocked as e:
            st.session_state["fix_msg"] = str(e)
        st.rerun()
    if c2.button("Cancelar", use_container_width=True):
        st.rerun()


def corrections_history() -> None:
    """Últimas correções de categoria, cada uma com Desfazer (sem precisar voltar um backup)."""
    with session() as conn:
        hist = correcoes.history(conn, 40)
    with st.expander(f"Histórico de correções ({len(hist)})", icon=":material/history:"):
        if not hist:
            st.info("Nenhuma correção feita ainda (o histórico começa nesta versão).")
            return
        visual.scope("Toda troca de categoria fica aqui. “Desfazer” devolve o lançamento (ou a regra) ao que era antes.")
        for c in hist:
            a, b = st.columns([3.6, 1.4], vertical_alignment="center")
            when = f"{t:%d/%m %H:%M}" if (t := local_time(c["at"])) else ""
            a.markdown(f"**{' '.join(c['label'].split())}**  \n{correcoes.describe(c)} · <span style='opacity:.7'>{when}</span>"
                       + (" · *desfeita*" if c["undone_at"] else ""), unsafe_allow_html=True)
            if not c["undone_at"] and b.button("Desfazer", key=f"undo_{c['id']}", icon=":material/undo:",
                                               use_container_width=True, disabled=VIEW is not None):
                undo_dialog(c)


def cash_origin(t: pd.DataFrame, r) -> str:
    """De onde saiu um gasto em dinheiro: de quais saques e quanto do recebido ("" se não é gasto em dinheiro)."""
    if not isinstance(getattr(r, "cash_from", None), list):
        return ""
    days = t.set_index("id")["date"]
    return " · ".join(f"{brl(c / 100)} " + (f"do saque de {days[wid]:%d/%m/%Y}" if wid else "de dinheiro recebido")
                      for wid, c in r.cash_from)


def check_origin(r) -> str:
    """Como um pagamento com cheque foi composto ("" se não é um)."""
    if r.account_id != CHECK_ACCOUNT:
        return ""
    with session() as conn:
        p = cheques.payment(conn, r.id)
    parts = [f"{brl(c['amount'])} do cheque de {c['person']}" + ("" if c["valid"] else " (voltou: não conta)") for c in p["cheques"]]
    if p["cash"]:
        parts.append(f"{brl(-p['cash'])} em dinheiro" if p["cash"] < 0 else f"troco de {brl(p['cash'])}")
    return " · ".join(parts)


def cash_actions(r) -> None:
    """No detalhe de um lançamento: dar saída a um saque, marcar uma saída como saque ou apagar o que é em dinheiro."""
    if r.category == WITHDRAWAL and r.amount < 0:
        if r.cash_old:
            visual.scope("Saque de antes da data de início do controle: conta como gasto comum e não pede saída. Para "
                         "incluir, mude a data em Gastos → Dinheiro físico.")
        elif r.cash_left > 0.004:
            st.warning(f"**{brl(r.cash_left)}** deste saque ainda não tiveram saída.".replace("$", "\\$"),
                       icon=":material/local_atm:")
            if st.button("Dar saída ao dinheiro", key=f"tx_cash_{r.id}", icon=":material/call_split:", type="primary"):
                goto_cash()
                st.rerun()
        else:
            visual.scope("Todo o dinheiro deste saque já teve saída.")
    elif r.account_id == CHECK_ACCOUNT:
        if not CHECKS_ON:
            visual.scope("Lançamento de cheque. Para mexer nele, ative o controle de cheques em Configurações.")
        elif st.button("Abrir em Cheques", key=f"tx_chq_{r.id}", icon=":material/money_bag:"):
            goto_checks()
            st.rerun()
    elif r.account_id == CASH_ACCOUNT:
        with st.popover("Apagar este lançamento", icon=":material/delete:"):
            st.markdown("O valor volta para **Falta dar saída**." if r.amount < 0 else
                        "O lançamento some dos totais e do dinheiro em mãos.")
            st.caption("Errou o valor ou a data? Apague e lance de novo.")
            if st.button("Apagar de vez", key=f"tx_cash_del_{r.id}", type="primary"):
                try:
                    with session() as conn:
                        dinheiro.delete(conn, r.id)
                    cash_message("Lançamento em dinheiro apagado.")
                except dinheiro.Blocked as e:
                    cash_message(str(e), ok=False)
                st.rerun()
    elif r.amount < 0:
        if st.button("Isto foi um saque em dinheiro", key=f"tx_mark_{r.id}", icon=":material/local_atm:",
                     help="Use quando o app não reconheceu o saque. Depois você diz para onde o dinheiro foi. Para "
                          "ensinar o app a reconhecer os próximos, escolha a categoria Saque acima e “Sempre que "
                          "aparecer este nome”."):
            st.session_state["fix_pending"] = fix_request(r, WITHDRAWAL, "Só este lançamento", "",
                                                          r.tag if isinstance(r.tag, str) else None)
            st.rerun(scope="fragment")


def cash_message(text: str, ok: bool = True) -> None:
    st.session_state["din_msg"] = (text, ok)


def show_cash_message() -> None:
    if msg := st.session_state.pop("din_msg", None):
        (st.success if msg[1] else st.error)(msg[0].replace("$", "\\$"))
        # o bloco pode estar fora da vista quando a página recarrega: o aviso flutuante aparece sempre
        st.toast(msg[0].replace("$", "\\$"), icon=":material/check_circle:" if msg[1] else ":material/error:")


# ------------------------------------------------------------------ ficha de pessoas: o mesmo campo em todas as telas
def person_picker(label: str, key: str) -> dict | None:
    """Campo "pessoa" ligado à ficha única. Dá para escolher quem existe ou digitar um nome novo; se o nome novo parece
    com alguém já cadastrado, pergunta antes de criar outra ficha. Nada é gravado aqui: quem salva chama save_person.
    Devolve {"name", "id", "rename"} ou None (vazio, ou falta responder se é a mesma pessoa)."""
    with session() as conn:
        everyone = pessoas.everyone(conn)
    typed = st.selectbox(label, [p["name"] for p in everyone], index=None, key=key,
                         accept_new_options=True, placeholder="Digite o nome completo",
                         help="Escolha quem já está na ficha ou digite um nome novo e aperte Enter.")
    typed = pessoas.clean(typed)
    if not typed:
        return None
    with session() as conn:
        same, near = pessoas.find(conn, typed), pessoas.similar(conn, typed)
    if same:
        return {"name": same["name"], "id": same["id"], "rename": None}
    if not near:
        visual.scope(f"Pessoa nova: “{typed}” entra na ficha quando você salvar.")
        return {"name": typed, "id": None, "rename": None}
    options: dict[str, dict] = {}
    for p in near[:4]:
        if pessoas.completes(typed, p["name"]):
            options[f"É {p['name']}: completar o nome para {typed}"] = {"name": typed, "id": p["id"], "rename": typed}
        options[f"É {p['name']}: usar a ficha como está"] = {"name": p["name"], "id": p["id"], "rename": None}
    options[f"É outra pessoa: cadastrar {typed}"] = {"name": typed, "id": None, "rename": None}
    pick = st.radio("Já existe alguém com nome parecido. É a mesma pessoa?", list(options), index=None,
                    key=f"{key}_same_{normalize(typed)}")
    return options[pick] if pick else None


def save_person(conn, who: dict | None) -> tuple[int | None, str]:
    """Grava a escolha do person_picker: cadastra, completa o nome ou só usa a ficha. Devolve (id, nome)."""
    if not who:
        return None, ""
    if who["id"] is None:
        pid = pessoas.add(conn, who["name"])
    else:
        pid = who["id"]
        if who["rename"]:
            pessoas.rename(conn, pid, who["rename"])
    return pid, conn.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()[0]


# ------------------------------------------------------------------ dinheiro físico
def _cash_toggle() -> None:
    st.session_state["din_open"] = not st.session_state.get("din_open")


def cash_spend_form(total: float) -> None:
    """Lançar um gasto em dinheiro. O dono só diz o valor: de onde saiu (saque ou recebido) o app calcula."""
    ss = st.session_state
    k = f"din_s_{ss.get('din_n', 0)}"
    today = date.today()
    a, b = st.columns(2)
    amount = a.number_input("Valor (R$)", min_value=0.0, step=10.0, format="%.2f", key=f"{k}_v")
    with session() as conn:
        cats = dinheiro.categories(conn)
    cat = b.selectbox("Para onde foi", cats, index=None, key=f"{k}_c", accept_new_options=True,
                      placeholder="Escolha ou digite a categoria",
                      help="Pagou alguém por algo sem categoria própria? Use Pagamento a pessoa. Depositou de volta na sua "
                           "conta? Use Transferência interna. Pagou a fatura do cartão? Use Pagamento de fatura. Esses "
                           "dois últimos dão saída ao dinheiro sem contar como gasto novo.")
    a, b = st.columns(2)
    day = a.date_input("Dia do gasto", value=today, max_value=today, format="DD/MM/YYYY", key=f"{k}_d",
                       min_value=date(2000, 1, 1), help="O valor não pode passar do dinheiro que havia nesse dia.")
    room, fits = total, None
    if day:
        with session() as conn:
            room = dinheiro.room_on(conn, day)
            fits = dinheiro.first_day_for(conn, amount) if amount > 0 else None
    what = b.text_input("O que foi (opcional)", key=f"{k}_o", placeholder="ex.: feira, aluguel de dezembro")
    asked = st.session_state.get(f"{k}_p")
    who = person_picker("Para quem você pagou " + ("(obrigatório)" if cat == PERSON_PAYMENT else "(opcional)"), f"{k}_p")
    over = dinheiro.cents(amount) > dinheiro.cents(room)
    if dinheiro.cents(amount) > dinheiro.cents(total):
        st.error(f"Você tem {brl(total)} em dinheiro. Registre antes a entrada do que falta.".replace("$", "\\$"))
    elif over:  # cabe hoje, mas não cabia naquele dia
        st.error((f"Em {day:%d/%m/%Y} dava para gastar até {brl(room)}."
                  + (f" Este valor cabe a partir de {fits:%d/%m/%Y}." if fits else "")).replace("$", "\\$"))
    elif amount > 0:
        rest = total - amount
        visual.scope(f"Depois deste lançamento falta dar saída a {brl(rest)}." if rest > 0.004 else
                     "Com este lançamento, todo o dinheiro tem saída.")
    elif day:
        visual.scope(f"Em {day:%d/%m/%Y} dá para gastar até {brl(room)}.")
    undecided = bool(asked) and who is None
    if undecided:
        visual.scope("Para lançar, diga se é a mesma pessoa.")
    no_name = cat == PERSON_PAYMENT and who is None and not undecided
    if no_name:
        st.warning("Falta dizer para quem você pagou.", icon=":material/person:")
    if st.button("Lançar saída", type="primary", key=f"{k}_ok", icon=":material/check:",
                 disabled=VIEW is not None or over or amount <= 0 or not cat or not day or undecided or no_name):
        try:
            with session() as conn:
                pid, _ = save_person(conn, who)
                dinheiro.spend(conn, amount, day, cat, what, pid)
        except (dinheiro.Blocked, pessoas.Invalid) as e:
            cash_message(str(e), ok=False)
            st.rerun()
        ss["din_n"] = ss.get("din_n", 0) + 1
        done = dinheiro.cents(amount) == dinheiro.cents(total)
        if done:
            ss["din_open"] = False
        cash_message(f"{brl(amount)} em {cat} lançado em {day:%d/%m/%Y}. " + (
            "Todo o dinheiro tem saída." if done else f"Ainda falta dar saída a {brl(total - amount)}."))
        st.rerun()


def cash_panel() -> None:
    """Gastos → Dinheiro físico: um total só a dar saída, com a descrição de quanto veio de saque e de entrada."""
    with session() as conn:
        everything, start = dinheiro.withdrawals(conn), dinheiro.since(conn)
    opened = bool(st.session_state.get("din_open")) and CASH["total"] > 0
    with st.container(border=True, key="din_box"):
        st.html('<p class="pf-eyebrow">Dinheiro físico</p>')
        show_cash_message()
        if CASH["short"]:
            st.error(f"Há {brl(CASH['short'])} em gastos sem dinheiro para cobrir: o banco mudou ou retirou um saque. "
                     "Apague ou refaça um dos gastos abaixo.".replace("$", "\\$"))
        if CASH["total"]:
            a_, b_ = st.columns([5, 1.6], vertical_alignment="center")
            with a_:
                visual.hero("Falta dar saída", brl(CASH["total"]), cash_sources(CASH))
            b_.button("Fechar" if opened else "Dar saída", key="din_go", on_click=_cash_toggle,
                      type="secondary" if opened else "primary", use_container_width=True, disabled=VIEW is not None)
            if opened:
                cash_spend_form(CASH["total"])
            if CASH["withdrawn"]:
                visual.scope(f"O dinheiro de saque sai primeiro. Enquanto não tem saída, conta nos gastos como "
                             f"“{UNASSIGNED}”; o recebido só conta quando você gasta.")
        elif not CASH["short"]:
            visual.scope("Nenhum dinheiro esperando saída.")
        st.button("Registrar dinheiro recebido", key="din_to_in", icon=":material/arrow_forward:",
                  on_click=goto_cash_in, use_container_width=True, disabled=VIEW is not None)
        if CHECKS_ON:
            st.button("Pagar com cheque (e completar em dinheiro)", key="din_to_chq", icon=":material/money_bag:",
                      on_click=goto_checks, args=("pay",), use_container_width=True, disabled=VIEW is not None)
        cash_statement()
        cash_since_form(everything, start)


def _cash_quiet_toggle() -> None:
    st.session_state["din_quiet"] = not st.session_state.get("din_quiet")


def cash_quiet() -> None:
    """Sem dinheiro esperando saída, o quadro sai do topo de Gastos e vira uma linha fechada no fim da tela."""
    opened = bool(st.session_state.get("din_quiet"))
    st.button("Dinheiro físico: fechar" if opened else "Dinheiro físico: extrato, entradas e data de início",
              key="din_quiet_go", icon=f":material/{'expand_less' if opened else 'expand_more'}:",
              on_click=_cash_quiet_toggle, use_container_width=True)
    if opened:
        cash_panel()


def cash_statement() -> None:
    """Onde ficam os lançamentos em dinheiro: os últimos lançados e o extrato por dia, com o saldo em mãos."""
    with session() as conn:
        rows = dinheiro.statement(conn)
    last = sorted((r for r in rows if r["mine"]), key=lambda r: -r["seq"])[:5]
    if not last:
        return
    st.html('<hr class="pf-sep">')
    st.html('<p class="pf-eyebrow">Últimos lançamentos em dinheiro</p>')
    visual.scope("Na ordem em que você lançou. A seta abre o detalhe, onde dá para apagar. As saídas também estão em "
                 "Lançamentos, nesta tela, no dia do gasto.")
    for i, r in enumerate(last):
        a_, b_ = st.columns([12, 1], vertical_alignment="center")
        a_.html(visual.row_html(visual.mark(r["category"], "category", small=True), r["category"],
                                " · ".join(x for x in (f"{date.fromisoformat(r['date']):%d/%m/%Y}", r["description"],
                                                       r["counterparty"]) if x),
                                ("+ " if r["amount"] > 0 else "− ") + brl(abs(r["amount"]))))
        if b_.button("", icon=":material/chevron_right:", key=f"din_last_{i}", type="tertiary", help="Ver o detalhe"):
            tx_dialog(r["id"])
    with st.expander("Extrato do dinheiro físico, com o saldo de cada dia", icon=":material/receipt_long:"):
        visual.table(pd.DataFrame({
            "Dia": [f"{date.fromisoformat(r['date']):%d/%m/%Y}" for r in reversed(rows)],
            "Valor": [("+ " if r["amount"] > 0 else "− ") + brl(abs(r["amount"])) for r in reversed(rows)],
            "Em mãos": [brl(r["balance"]) for r in reversed(rows)],
            "O que foi": [r["description"] + (f" · {r['counterparty']}" if r["counterparty"] else "") for r in reversed(rows)]}), use_container_width=True, hide_index=True)


def cash_since_form(everything: list[dict], start: date | None) -> None:
    """Data de início do controle: antes dela, o saque conta como gasto comum e não pede destino."""
    with st.expander(f"Controle de saques desde {start:%d/%m/%Y}" if start else "Controle de saques: todos",
                     icon=":material/event:"):
        visual.scope(f"Saque anterior a esta data conta nos gastos como “{OLD_WITHDRAWAL}” e não pede saída.")
        first = min((date.fromisoformat(w["date"]) for w in everything), default=date.today())
        new = st.date_input("Data de início", value=start or first, max_value=date.today(), format="DD/MM/YYYY",
                            min_value=min(first, start or first, date(2000, 1, 1)), key=f"din_since_{start}")
        if not new:
            return
        unexplained = [w for w in everything if w["left"] > 0]
        ask = [w for w in unexplained if w["date"] >= new.isoformat()]
        old = [w for w in unexplained if w["date"] < new.isoformat()]
        visual.scope(f"Com {new:%d/%m/%Y}: {_plural(len(ask), 'saque pede', 'saques pedem')} saída "
                     f"({brl(sum(w['left'] for w in ask))}) e {_plural(len(old), 'conta', 'contam')} como gasto comum "
                     f"({brl(sum(w['left'] for w in old))}). O total dos gastos não muda.")
        if st.button("Salvar data de início", key="din_since_ok", icon=":material/check:",
                     disabled=new == start or VIEW is not None):
            with session() as conn:
                dinheiro.set_since(conn, new)
            cash_message(f"Controle de saques a partir de {new:%d/%m/%Y}.")
            st.rerun()


# ------------------------------------------------------------------ cheques (opcional: Configurações → Cheques)
CHECK_BADGES = {cheques.HELD: "info", cheques.PASSED: "ok", cheques.DEPOSITED: "ok", cheques.BOUNCED: "late", cheques.CLOSED: "info"}
PLACES = {"Não sei": None, "Mesma praça do banco": True, "Outra praça": False}


def _br(iso) -> str:
    return f"{date.fromisoformat(str(iso)[:10]):%d/%m/%Y}"


def check_message(text: str, ok: bool = True) -> None:
    st.session_state["chq_msg"] = (text, ok)


def goto_checks(form: str | None = None) -> None:
    st.session_state["page"] = "Cheques"
    st.session_state["chq_form"] = form


def _check_form(name: str) -> None:
    st.session_state["chq_form"] = None if st.session_state.get("chq_form") == name else name


def check_deadline(c: dict) -> tuple[str, str]:
    """(texto do prazo, cor do aviso) de um cheque guardado."""
    d = cheques.deadline(c)
    if d["state"] == "void":
        return f"prescrito em {d['void_on']:%d/%m/%Y}", "late"
    if d["state"] == "late":
        return f"prazo de apresentação passou em {d['present_by']:%d/%m/%Y}", "late"
    return f"apresentar até {d['present_by']:%d/%m/%Y}", "soon" if d["state"] == "soon" else ""


def check_label(c: dict) -> str:
    return f"{c['person']} · {brl(c['amount'])}" + (f" · nº {c['number']}" if c["number"] else "") + f" · {_br(c['received'])}"


def check_row(c: dict, key: str) -> None:
    due, tone = check_deadline(c)
    bits = [f"emitido por {c['issuer']}" if c["issuer"] != c["person"] else "", c["bank"] or "",
            f"nº {c['number']}" if c["number"] else ""]
    badge = visual.badge(cheques.STATUS_NAMES[c["status"]], CHECK_BADGES[c["status"]])
    if c["status"] == cheques.HELD:
        bits += [f"bom para {_br(c['good_for'])}" if c["good_for"] else "", due, "" if c["can_pass"] else "só para depositar"]
        badge = visual.badge("Prazo perto" if tone == "soon" else "Fora do prazo", tone) if tone else ""
    elif c["status"] == cheques.PASSED:
        bits.append(f"passado a {c['passed_to']} em {_br(c['passed_on'])}")
    elif c["status"] == cheques.DEPOSITED:
        bits.append(f"depositado em {_br(c['deposited'])}")
    elif c["returned"]:
        bits.append(f"devolvido em {_br(c['returned'])}")
    a_, b_ = st.columns([12, 1], vertical_alignment="center")
    a_.html(visual.row_html(visual.mark("money_bag", "icon"), c["person"], " · ".join(b for b in bits if b), brl(c["amount"]),
                            badge_html=badge))
    if b_.button("", icon=":material/chevron_right:", key=f"{key}_{c['id']}", type="tertiary", help="Abrir o cheque"):
        check_dialog(c["id"])


def check_details_fields(k: str, c: dict | None = None) -> dict:
    """Os dados escritos no cheque: os mesmos campos ao registrar e ao corrigir."""
    c = c or {}
    def day(v):
        return date.fromisoformat(v) if v else None
    a, b, d = st.columns(3)
    issued = a.date_input("Data de emissão", value=day(c.get("issued")) or date.today(), format="DD/MM/YYYY", key=f"{k}_e",
                          help="A data escrita no cheque. É dela que o prazo conta, mesmo num pré-datado.")
    good = b.date_input("Bom para (opcional)", value=day(c.get("good_for")), format="DD/MM/YYYY", key=f"{k}_g",
                        help="A data combinada para depositar, se houver. Ela não aumenta o prazo do cheque.")
    names = {v: n for n, v in PLACES.items()}
    now = c.get("same_place")
    place = d.selectbox("Cidade de emissão", list(PLACES), index=list(PLACES).index(names[None if now is None else bool(now)]),
                        key=f"{k}_l", help="Mesma praça da agência do cheque: 30 dias para apresentar. Outra praça: 60 dias. "
                                           "Na dúvida, o app usa 30.")
    a, b = st.columns(2)
    bank = a.text_input("Banco (opcional)", c.get("bank") or "", key=f"{k}_b", max_chars=40)
    number = b.text_input("Número do cheque (opcional)", c.get("number") or "", key=f"{k}_n", max_chars=10,
                          help="Só o número do cheque. Não escreva o número da conta.")
    can = st.checkbox("Pode ser repassado a outra pessoa", bool(c.get("can_pass", 1)), key=f"{k}_r",
                      help="Desmarque se estiver escrito “não à ordem” no cheque, ou se combinaram que ele só pode ser "
                           "depositado. Cheque cruzado pode ser repassado, mas só é pago por depósito.")
    signed = st.checkbox("Já está assinado no verso", bool(c.get("endorsed", 0)), key=f"{k}_s",
                         help="Se o cheque está no nome de outra pessoa, ela precisa assinar no verso para você poder usar.")
    return {"issued": issued, "good_for": good, "same_place": PLACES[place], "bank": bank, "number": number,
            "can_pass": can, "endorsed": signed}


def _asked(key: str, who) -> bool:
    """Digitou um nome e ainda não disse se é a mesma pessoa."""
    return bool(st.session_state.get(key)) and who is None


def check_in_form() -> None:
    ss = st.session_state
    k = f"chq_i_{ss.get('chq_n', 0)}"
    a, b = st.columns(2)
    amount = a.number_input("Valor do cheque (R$)", min_value=0.0, step=50.0, format="%.2f", key=f"{k}_v")
    with b:
        who = person_picker("De quem você recebeu", f"{k}_p")
    a, b = st.columns(2)
    day = a.date_input("Dia em que recebeu", value=date.today(), max_value=date.today(), format="DD/MM/YYYY", key=f"{k}_d")
    with session() as conn:
        kind = b.selectbox("Tipo de entrada", dinheiro.in_categories(conn), key=f"{k}_c")
    third = st.checkbox("O cheque é de outra pessoa (quem emitiu não é quem me deu)", key=f"{k}_t")
    issuer = person_picker("Quem emitiu o cheque", f"{k}_q") if third else None
    if third and who:
        visual.scope("Confira se o verso tem a assinatura de quem está no cheque: sem ela, você pode não conseguir usar.")
    d = check_details_fields(k)
    note = st.text_input("Observação (opcional)", key=f"{k}_o", placeholder="ex.: venda da bicicleta")
    missing = ([] if amount > 0 else ["informar o valor"]) + ([] if who else ["dizer de quem foi"]) \
        + ([] if issuer or not third else ["dizer quem emitiu"]) + ([] if day and d["issued"] else ["preencher as datas"])
    if missing:
        visual.scope("Para registrar, falta: " + ", ".join(missing) + ".")
    if st.button("Registrar cheque", type="primary", key=f"{k}_ok", icon=":material/check:",
                 disabled=bool(missing) or VIEW is not None):
        try:
            with session() as conn:
                pid, name = save_person(conn, who)
                iid = save_person(conn, issuer)[0]
                cheques.receive(conn, amount, day, pid, category=kind, issuer_id=iid, note=note, **d)
        except (dinheiro.Blocked, pessoas.Invalid) as e:
            check_message(str(e), ok=False)
            st.rerun()
        ss["chq_n"], ss["chq_form"] = ss.get("chq_n", 0) + 1, None
        check_message(f"Cheque de {brl(amount)}, de {name}, guardado. Ele conta como entrada de {day:%d/%m/%Y}.")
        st.rerun()


def check_pay_form(held: list[dict]) -> None:
    """Passar cheques a alguém, completando em dinheiro ou recebendo troco: um gasto só."""
    ss = st.session_state
    k = f"chq_p_{ss.get('chq_n', 0)}"
    usable = {c["id"]: c for c in held if c["can_pass"]}
    if not usable:
        st.info("Nenhum cheque guardado pode ser repassado.")
        return
    if len(usable) < len(held):
        visual.scope(f"{_plural(len(held) - len(usable), 'cheque não aparece', 'cheques não aparecem')} aqui: só para depositar.")
    ids = st.multiselect("Quais cheques", list(usable), format_func=lambda i: check_label(usable[i]), key=f"{k}_ids",
                         placeholder="Escolha um ou mais")
    chosen = [usable[i] for i in ids]
    in_checks = sum(dinheiro.cents(c["amount"]) for c in chosen) / 100
    a, b = st.columns(2)
    same = a.checkbox("O valor é exatamente o dos cheques", True, key=f"{k}_x",
                      help="Desmarque para completar em dinheiro ou receber troco.")
    total = in_checks if same else a.number_input("Valor total pago (R$)", min_value=0.0, step=50.0, format="%.2f", key=f"{k}_v")
    day = b.date_input("Dia", value=date.today(), max_value=date.today(), format="DD/MM/YYYY", key=f"{k}_d")
    a, b = st.columns(2)
    with a:
        who = person_picker("Para quem você passou", f"{k}_p")
    with session() as conn:
        cats = [c for c in dinheiro.categories(conn) if c != cheques.INTERNAL]
        room = dinheiro.room_on(conn, day) if day else 0.0
    cat = b.selectbox("Para onde foi", cats, index=0, key=f"{k}_c", accept_new_options=True)
    what = st.text_input("O que foi (opcional)", key=f"{k}_o", placeholder="ex.: máquina de lavar usada")
    cash = (dinheiro.cents(total) - dinheiro.cents(in_checks)) / 100 if ids and total > 0 else 0.0
    if ids and total > 0:
        rows = [visual.row_html("", f"Cheque de {c['person']}", "", brl(c["amount"])) for c in chosen]
        if cash:
            rows.append(visual.row_html("", "Em dinheiro" if cash > 0 else "Troco que você recebe em dinheiro", "", brl(abs(cash))))
        visual.rows(rows + [visual.row_html("", "Total pago", "", brl(total))])
    short = cash > 0 and dinheiro.cents(cash) > dinheiro.cents(room)
    if short:
        st.error(f"Faltam {brl(cash)} em dinheiro, e em {day:%d/%m/%Y} dava para usar até {brl(room)}. Registre antes a "
                 "entrada desse dinheiro ou escolha outro cheque.".replace("$", "\\$"))
    if cash < 0:
        visual.scope("O troco entra em Falta dar saída, no Dinheiro físico.")
    for c in chosen:
        due, tone = check_deadline(c)
        if tone == "late":
            st.warning(f"Cheque de {c['person']}: {due}.", icon=":material/event_busy:")
        if day and c["good_for"] and c["good_for"] > day.isoformat():
            visual.scope(f"O cheque de {c['person']} é bom para {_br(c['good_for'])}: avise quem vai receber.")
    if ids:
        visual.scope("Assine no verso antes de entregar, se o cheque estiver no seu nome. Quem assina responde se ele voltar.")
    missing = ([] if ids else ["escolher o cheque"]) + ([] if total > 0 or not ids else ["informar o valor"]) \
        + ([] if who else ["dizer se é a mesma pessoa" if _asked(f"{k}_p", who) else "dizer para quem"]) \
        + ([] if cat else ["escolher a categoria"]) + ([] if day else ["informar o dia"])
    if missing:
        visual.scope("Para lançar, falta: " + ", ".join(missing) + ".")
    if st.button("Lançar pagamento", type="primary", key=f"{k}_ok", icon=":material/check:",
                 disabled=bool(missing) or short or VIEW is not None):
        try:
            with session() as conn:
                pid, name = save_person(conn, who)
                cheques.pay(conn, ids, total, day, cat, pid, what)
        except (dinheiro.Blocked, pessoas.Invalid) as e:
            check_message(str(e), ok=False)
            st.rerun()
        ss["chq_n"], ss["chq_form"] = ss.get("chq_n", 0) + 1, None
        check_message(f"{brl(total)} pagos a {name} em {cat}, com {_plural(len(ids), 'cheque', 'cheques')}"
                      + (f" e {brl(cash)} em dinheiro" if cash > 0 else f" e troco de {brl(-cash)}" if cash < 0 else "") + ".")
        st.rerun()


def check_deposit_form(held: list[dict]) -> None:
    ss = st.session_state
    k = f"chq_d_{ss.get('chq_n', 0)}"
    by_id = {c["id"]: c for c in held}
    ids = st.multiselect("Quais cheques", list(by_id), format_func=lambda i: check_label(by_id[i]), key=f"{k}_ids",
                         placeholder="Escolha um ou mais")
    day = st.date_input("Dia do depósito", value=date.today(), max_value=date.today(), format="DD/MM/YYYY", key=f"{k}_d")
    for i in ids:
        c = by_id[i]
        due, tone = check_deadline(c)
        if tone == "late":
            st.warning(f"Cheque de {c['person']}: {due}.", icon=":material/event_busy:")
        if day and c["good_for"] and c["good_for"] > day.isoformat():
            st.warning(f"O cheque de {c['person']} é bom para {_br(c['good_for'])}. Depositar antes do combinado pode gerar "
                       "indenização.", icon=":material/event:")
        if c["issuer"] != c["person"]:
            visual.scope(f"O cheque de {c['issuer']} é de terceiro: alguns bancos recusam, principalmente pelo aplicativo.")
    visual.scope("Aqui você só registra. Quando o crédito aparecer no extrato, o app pede para ligar os dois, para o valor "
                 "não contar duas vezes.")
    if st.button("Registrar depósito", type="primary", key=f"{k}_ok", icon=":material/check:",
                 disabled=not ids or not day or VIEW is not None):
        try:
            with session() as conn:
                cheques.deposit(conn, ids, day)
            check_message(f"Depósito de {brl(sum(by_id[i]['amount'] for i in ids))} registrado.")
            ss["chq_n"], ss["chq_form"] = ss.get("chq_n", 0) + 1, None
        except dinheiro.Blocked as e:
            check_message(str(e), ok=False)
        st.rerun()


CHECK_STEPS = {"recebido": "Recebido de", cheques.PASSED: "Passado a", cheques.DEPOSITED: "Depositado",
               cheques.BOUNCED: "Devolvido", "voltou": "Voltou para os guardados", cheques.CLOSED: "Encerrado"}


def _check_do(fn, text: str | None = None) -> None:
    """Executa uma ação do cheque e recarrega a tela com a mensagem."""
    try:
        with session() as conn:
            out = fn(conn)
        check_message(text or out)
    except dinheiro.Blocked as e:
        check_message(str(e), ok=False)
    st.rerun()


def check_link_box(c: dict) -> None:
    """Ligar o depósito (ou a devolução) ao lançamento do banco."""
    kind = cheques.needs_link(c)
    if not kind:
        return
    with session() as conn:
        found = cheques.candidates(conn, c["id"])
    what = "O depósito" if kind == "deposito" else "A devolução"
    st.warning(f"{what} ainda não foi ligad{'o' if kind == 'deposito' else 'a'} ao extrato do banco.", icon=":material/link:")
    if found:
        opts = {x["id"]: x for x in found}
        pick = st.radio("Qual é o lançamento do banco?", list(opts), key=f"chq_l_{c['id']}_{kind}", index=0,
                        format_func=lambda i: " · ".join(y for y in (
                            _br(opts[i]["date"]), " ".join((opts[i]["counterparty"] or opts[i]["description"] or "").split()),
                            brl(abs(opts[i]["amount"])).replace("$", "\\$"),
                            f"{len(opts[i]['cheques'])} cheques juntos" if len(opts[i]["cheques"]) > 1 else "") if y))
        visual.scope("Ele passa a Transferência interna: o cheque já contou como entrada quando você recebeu.")
        if st.button("Ligar ao cheque", type="primary", key=f"chq_l_ok_{c['id']}", icon=":material/link:", disabled=VIEW is not None):
            _check_do(lambda conn: cheques.link(conn, c["id"], pick), f"{what} foi ligad{'o' if kind == 'deposito' else 'a'} ao extrato.")
    else:
        visual.scope("Nenhum lançamento com este valor no extrato ainda. Sincronize depois que o banco processar.")
    if st.button("Esta conta não está no app", key=f"chq_l_no_{c['id']}", disabled=VIEW is not None,
                 help="Use quando você depositou numa conta que não aparece aqui."):
        _check_do(lambda conn: cheques.no_bank(conn, c["id"]), "Certo: não há o que ligar neste cheque.")


@st.dialog("Cheque", width="large")
def check_dialog(cheque_id: int) -> None:
    """Um cheque: dados, por quem passou, e o que dá para fazer agora."""
    try:
        with session() as conn:
            c, steps = cheques.get(conn, cheque_id), cheques.events(conn, cheque_id)
    except dinheiro.Blocked as e:
        st.info(str(e))
        return
    visual.hero(f"Cheque de {c['person']}", brl(c["amount"]), cheques.STATUS_NAMES[c["status"]])
    d = cheques.deadline(c)
    facts = [("Quem emitiu", c["issuer"]), ("Banco", c["bank"]), ("Número", c["number"]), ("Emissão", _br(c["issued"])),
             ("Bom para", _br(c["good_for"]) if c["good_for"] else ""),
             ("Apresentar ao banco até", f"{d['present_by']:%d/%m/%Y}" + (" (praça não informada)" if c["same_place"] is None else "")),
             ("Prescreve em", f"{d['void_on']:%d/%m/%Y}"), ("Pode ser repassado", "sim" if c["can_pass"] else "não, só depositar"),
             ("Assinado no verso", "sim" if c["endorsed"] else "não"), ("Observação", c["note"])]
    visual.rows([visual.row_html("", n, "", v) for n, v in facts if v])
    st.markdown("**Por onde passou**")
    visual.rows([visual.row_html("", _br(e["date"]), e["note"] or "",
                                 CHECK_STEPS[e["kind"]] + (f" {e['person']}" if e["person"] else "")) for e in steps])
    if c["status"] == cheques.BOUNCED:
        who = [c["person"]] + ([c["issuer"]] if c["issuer"] != c["person"] else [])
        st.error(f"Cobre de {' ou de '.join(who)}."
                 + (f" {c['passed_to']} pode cobrar de você: esta parte do pagamento deixou de contar como paga."
                    if c["payment_id"] else "") + " A entrada deste cheque foi desfeita.", icon=":material/undo:")
    check_link_box(c)
    if VIEW is not None:
        return
    k = f"chq_a_{cheque_id}"
    if c["status"] == cheques.HELD:
        a, b = st.columns(2)
        if a.button("Pagar com cheque", key=f"{k}_pay", icon=":material/move_up:", use_container_width=True, disabled=not c["can_pass"]):
            goto_checks("pay")
            st.rerun()
        if b.button("Depositar", key=f"{k}_dep", icon=":material/account_balance:", use_container_width=True):
            goto_checks("dep")
            st.rerun()
    if c["status"] in (cheques.PASSED, cheques.DEPOSITED):
        with st.popover("O cheque voltou", icon=":material/undo:"):
            day = st.date_input("Dia da devolução", value=date.today(), max_value=date.today(), format="DD/MM/YYYY", key=f"{k}_bd")
            why = st.text_input("Motivo (opcional)", key=f"{k}_bw", placeholder="ex.: 11, sem fundos")
            visual.scope("A entrada deste cheque é desfeita" + (" e o gasto pago com ele diminui." if c["payment_id"] else "."))
            if st.button("Registrar devolução", type="primary", key=f"{k}_bo", disabled=not day):
                _check_do(lambda conn: cheques.bounce(conn, cheque_id, day, why), "Devolução registrada.")
    if c["status"] == cheques.BOUNCED:
        a, b = st.columns(2)
        with a.popover("Guardar de novo", icon=":material/replay:", use_container_width=True):
            visual.scope("Para depositar ou passar outra vez. A entrada volta a contar.")
            if st.button("Guardar de novo", type="primary", key=f"{k}_re"):
                _check_do(lambda conn: cheques.retry(conn, cheque_id, date.today()), "O cheque está guardado de novo.")
        with b.popover("Encerrar", icon=":material/task_alt:", use_container_width=True):
            visual.scope("Foi acertado de outro jeito ou não será pago. Se receber em dinheiro, registre em Entradas; por Pix, "
                         "ele chega sozinho.")
            note = st.text_input("Como terminou (opcional)", key=f"{k}_cn")
            if st.button("Encerrar cheque", type="primary", key=f"{k}_co"):
                _check_do(lambda conn: cheques.close(conn, cheque_id, date.today(), note), "Cheque encerrado.")
    with st.expander("Corrigir os dados do cheque", icon=":material/edit:"):
        new = check_details_fields(f"{k}_e", c)
        note = st.text_input("Observação", c["note"] or "", key=f"{k}_e_o")
        if st.button("Salvar dados", key=f"{k}_e_ok", icon=":material/check:", disabled=not new["issued"]):
            _check_do(lambda conn: cheques.edit(conn, cheque_id, issuer_id=c["issuer_id"], note=note, **new), "Dados do cheque salvos.")
        visual.scope("Errou o valor, o dia ou a pessoa? Apague o cheque e registre de novo.")
    if len(steps) == 1:
        with st.popover("Apagar este cheque", icon=":material/delete:"):
            st.markdown("O cheque e a entrada dele somem do app.")
            if st.button("Apagar de vez", type="primary", key=f"{k}_del"):
                _check_do(lambda conn: cheques.delete(conn, cheque_id), "Cheque apagado.")
    else:
        with st.popover("Desfazer o último passo", icon=":material/undo:"):
            last = steps[-1]
            st.markdown(f"Desfaz: **{CHECK_STEPS[last['kind']]}{' ' + last['person'] if last['person'] else ''}**, em {_br(last['date'])}.")
            if last["kind"] == cheques.PASSED:
                visual.scope("O gasto é apagado, e todos os cheques desse pagamento voltam para os guardados.")
            if st.button("Desfazer", type="primary", key=f"{k}_un"):
                _check_do(lambda conn: cheques.undo(conn, cheque_id))


def checks_page() -> None:
    ss = st.session_state
    st.title("Cheques")
    visual.scope("De quem você recebeu, para quem passou e o que ainda está guardado. O painel só registra: não deposita nem paga.")
    if msg := ss.pop("chq_msg", None):
        (st.success if msg[1] else st.error)(msg[0].replace("$", "\\$"))
        st.toast(msg[0].replace("$", "\\$"), icon=":material/check_circle:" if msg[1] else ":material/error:")
    with session() as conn:
        rows, s = cheques.everyone(conn), cheques.summary(conn)
    held = sorted((c for c in rows if c["status"] == cheques.HELD), key=lambda c: cheques.deadline(c)["present_by"])
    with st.container(border=True, key="chq_box"):
        visual.hero("Guardado em cheque", brl(s["held"]),
                    f"{_plural(s['n_held'], 'cheque', 'cheques')} sem uso · {brl(s['passable'])} podem ser repassados" if held
                    else "Nenhum cheque guardado")
        form = ss.get("chq_form")
        for col, (name, text, icon) in zip(st.columns(3), (("in", "Registrar cheque", "add_circle"), ("pay", "Pagar com cheque", "move_up"),
                                                           ("dep", "Depositar", "account_balance"))):
            col.button("Fechar" if form == name else text, key=f"chq_b_{name}", icon=f":material/{'close' if form == name else icon}:",
                       on_click=_check_form, args=(name,), use_container_width=True,
                       type="primary" if name == "in" and form is None else "secondary",
                       disabled=VIEW is not None or (name != "in" and not held))
        if form == "in":
            check_in_form()
        elif form == "pay" and held:
            check_pay_form(held)
        elif form == "dep" and held:
            check_deposit_form(held)
    attention = {c["id"]: c for c in [c for c in rows if c["status"] == cheques.BOUNCED] + s["to_link"]}
    rest = [c for c in reversed(rows) if c["status"] != cheques.HELD and c["id"] not in attention]
    for title, part, key in ((f"Precisam de atenção ({len(attention)})", list(attention.values()), "chq_at"),
                             (f"Guardados ({len(held)})", held, "chq_gu"), (f"Já usados ({len(rest)})", rest, "chq_us")):
        if not part:
            continue
        st.subheader(title)
        if key == "chq_at":
            visual.scope("Cheques devolvidos em aberto e depósitos ainda sem ligação com o extrato do banco.")
        with st.container(border=True, key=key):
            n = ss.get(f"{key}_n", 30)
            for i, c in enumerate(part[:n]):
                if i:
                    st.html('<hr class="pf-sep">')
                check_row(c, key)
            if len(part) > n:
                st.button(f"Mostrar mais ({len(part) - n})", key=f"{key}_more", on_click=_more_rows, args=(key,))
    if not rows:
        st.info("Nenhum cheque registrado. Comece por **Registrar cheque**.")


def checks_setting() -> None:
    """Configurações → Cheques: ligar ou desligar o controle, sem apagar nada."""
    st.subheader("Cheques")
    with db_session() as conn:
        on, s = cheques.enabled(conn), cheques.summary(conn)
    new = st.toggle("Usar o controle de cheques", value=on, key=f"cfg_chq_{on}")
    st.caption("Mostra a tela **Cheques** no menu: cheques recebidos, repassados, depositados e devolvidos. Desligar só esconde: "
               "nada é apagado, e os totais de entradas e gastos não mudam.")
    if not on and s["n_held"]:
        visual.scope(f"Há {_plural(s['n_held'], 'cheque guardado', 'cheques guardados')} ({brl(s['held'])}). Com a opção desligada, "
                     "o app não avisa sobre prazos.")
    if new != on:
        with db_session() as conn:
            cheques.set_enabled(conn, new)
        st.rerun()


def goto_cash_in() -> None:
    st.session_state["page"] = "Entradas"
    st.session_state["din_in"] = True


def cash_in_panel() -> None:
    """Entradas → dinheiro recebido em mãos, sempre com o nome de quem deu."""
    ss = st.session_state
    with st.container(border=True, key="din_in_box"):
        a_, b_ = st.columns([3, 1.6], vertical_alignment="center")
        a_.html('<p class="pf-eyebrow">Dinheiro físico recebido</p>')
        opened = bool(ss.get("din_in"))
        if b_.button("Fechar" if opened else "Registrar dinheiro recebido", key="din_in_btn", use_container_width=True,
                     icon=":material/close:" if opened else ":material/add_circle:", disabled=VIEW is not None):
            ss["din_in"] = not opened
            st.rerun()
        show_cash_message()
        if not opened:
            visual.scope("Recebeu em dinheiro vivo? Registre aqui o valor e de quem foi.")
            return
        visual.scope("Se depois você depositar esse dinheiro na conta, lance a saída como Transferência interna e corrija "
                     "o depósito para Transferência interna também: senão ele conta como entrada duas vezes.")
        k = f"din_in_{ss.get('din_n', 0)}"
        a, b = st.columns(2)
        amount = a.number_input("Valor recebido (R$)", min_value=0.0, step=50.0, format="%.2f", key=f"{k}_v")
        with b:
            who = person_picker("De quem você recebeu", f"{k}_p")
        a, b, c = st.columns(3)
        day = a.date_input("Dia", value=date.today(), max_value=date.today(), format="DD/MM/YYYY", key=f"{k}_d")
        with session() as conn:
            kinds = dinheiro.in_categories(conn)
        kind = b.selectbox("Tipo de entrada", kinds, key=f"{k}_c")
        note = c.text_input("Observação (opcional)", key=f"{k}_o", placeholder="ex.: aluguel da sala")
        missing = ([] if amount > 0 else ["informar o valor"]) + ([] if who else ["dizer de quem foi"])
        if missing:
            visual.scope("Para registrar, falta: " + ", ".join(missing) + ".")
        if st.button("Registrar entrada", type="primary", key=f"{k}_ok", icon=":material/check:",
                     disabled=bool(missing) or not day or VIEW is not None):
            try:
                with session() as conn:
                    pid, name = save_person(conn, who)
                    dinheiro.receive(conn, amount, day, pid, kind, note)
            except (dinheiro.Blocked, pessoas.Invalid) as e:
                cash_message(str(e), ok=False)
                st.rerun()
            ss["din_n"] = ss.get("din_n", 0) + 1
            ss["din_in"] = False
            cash_message(f"{brl(amount)} recebidos de {name} em dinheiro. O valor entrou em Falta dar saída.")
            st.rerun()


@st.dialog("Desativar categoria")
def category_off_dialog(name: str, n: int, rules: int) -> None:
    st.markdown(f"**{name}** sai das listas a partir de agora.")
    visual.notes(None, [
        f"{_plural(n, 'lançamento que já está nela continua', 'lançamentos que já estão nela continuam')} como {name}." if n
        else "Nenhum lançamento usa esta categoria.",
        "Para mudar um deles, abra o lançamento e corrija à mão.",
        "Lançamento novo que as regras poriam nela passa a cair em Outros (ou Pix enviado, Outras entradas…)."
        + (f" Isso vale também para {_plural(rules, 'regra sua', 'regras suas')} “sempre que aparecer este nome”."
           if rules else ""),
        "Dá para reativar quando quiser."])
    a, b = st.columns(2)
    if a.button("Desativar", type="primary", use_container_width=True, key="cat_off_ok"):
        try:
            with session() as conn:
                categorias.disable(conn, name)
            st.session_state["cat_msg"] = (f"{name} desativada. O que já estava nela não mudou.", True)
        except categorias.Invalid as e:
            st.session_state["cat_msg"] = (str(e), False)
        st.rerun()
    if b.button("Cancelar", use_container_width=True):
        st.rerun()


def categories_panel() -> None:
    """Configurações → Categorias: ver as que existem, criar e desativar."""
    ss = st.session_state
    st.subheader("Categorias")
    if msg := ss.pop("cat_msg", None):
        (st.success if msg[1] else st.error)(msg[0])
    with st.container(border=True, key="cat_box"):
        names = {"Saídas": categorias.OUT, "Entradas": categorias.IN, "Neutras": categorias.NEUTRAL}
        tab = st.segmented_control("Tipo", list(names), default="Saídas", key="cat_tab", label_visibility="collapsed") \
            or "Saídas"
        way = names[tab]
        visual.scope({"Saídas": "Para onde o dinheiro foi. Numa entrada, aparecem como “Reembolso de…” e abatem o gasto.",
                      "Entradas": "De onde o dinheiro veio. Só aparecem em lançamentos de entrada e contam como renda.",
                      "Neutras": "Não contam como gasto nem como entrada. O app depende delas, então ficam sempre ativas."}[tab])
        if way != categorias.NEUTRAL:
            a, b = st.columns([3, 1.4], vertical_alignment="bottom")
            k = f"cat_new_{way}_{ss.get('cat_n', 0)}"
            new = a.text_input(f"Nova categoria de {'saída' if way == categorias.OUT else 'entrada'}", key=k, max_chars=50,
                               placeholder="ex.: Pets" if way == categorias.OUT else "ex.: Aluguel recebido")
            if b.button("Criar categoria", type="primary", key="cat_new_ok", icon=":material/add:",
                        use_container_width=True, disabled=VIEW is not None):
                try:
                    with session() as conn:
                        ss["cat_msg"] = (f"Categoria {categorias.create(conn, new, way)} criada.", True)
                    ss["cat_n"] = ss.get("cat_n", 0) + 1
                except categorias.Invalid as e:
                    ss["cat_msg"] = (str(e), False)
                st.rerun()
        with session() as conn:
            off, used = categorias.cz.disabled_categories(conn), categorias.usage(conn)
            mine = [c for c in all_categories(conn) if categorias.kind(conn, c) == way]
            erasable = {c for c in mine if categorias.can_delete(conn, c)}
        for i, c in enumerate(sorted(mine, key=lambda c: c in off)):  # desativadas no fim, em ordem alfabética
            if i:
                st.html('<hr class="pf-sep">')
            u = used.get(c, {"n": 0, "last": None, "rules": 0})
            info = " · ".join(x for x in (
                _plural(u["n"], "lançamento", "lançamentos") if u["n"] else "sem lançamentos",
                f"último em {date.fromisoformat(u['last'][:10]):%d/%m/%Y}" if u["last"] else "",
                _plural(u["rules"], "regra sua", "regras suas") if u["rules"] else "") if x)
            a, b = st.columns([5, 1.5], vertical_alignment="center")
            a.html(visual.row_html(visual.mark(c, "category"), c, info,
                                   badge_html=visual.badge("Desativada", "info") if c in off else ""))
            if c in off:
                if b.button("Reativar", key=f"cat_on_{c}", use_container_width=True, disabled=VIEW is not None):
                    with session() as conn:
                        categorias.enable(conn, c)
                    ss["cat_msg"] = (f"{c} está disponível de novo.", True)
                    st.rerun()
            elif c in erasable:
                if b.button("Apagar", key=f"cat_del_{c}", use_container_width=True, disabled=VIEW is not None,
                            help="Criada por você e ainda sem uso."):
                    with session() as conn:
                        categorias.delete(conn, c)
                    ss["cat_msg"] = (f"{c} apagada.", True)
                    st.rerun()
            elif categorias.protected(c):
                if way != categorias.NEUTRAL:
                    b.caption("Usada pelo app")
            elif b.button("Desativar", key=f"cat_off_{c}", use_container_width=True, disabled=VIEW is not None):
                category_off_dialog(c, u["n"], u["rules"])


@st.dialog("Ficha", width="large")
def person_sheet(person_id: int) -> None:
    """Ficha simples: o nome completo e onde a pessoa aparece."""
    with session() as conn:
        p = conn.execute("SELECT id, name FROM people WHERE id=?", (person_id,)).fetchone()
        if p is None:
            st.info("Pessoa não encontrada.")
            return
        u = pessoas.usage(conn, person_id)
        rows = conn.execute("SELECT date, category, description, comment, amount FROM transactions WHERE person_id=? "
                            "ORDER BY date DESC LIMIT 100", (person_id,)).fetchall()
    visual.hero("Ficha", p["name"])
    st.html(visual.facts_html([("Recebi em dinheiro", brl(u["received"])), ("Paguei em dinheiro", brl(u["paid"])),
                               *([("Recebi em cheque", brl(u["check_in"])), ("Paguei com cheque", brl(u["check_out"]))]
                                 if u["checks"] or u["check_out"] else []),
                               ("Empréstimos e vendas", str(u["loans"]))]))
    with st.form(f"ps_{person_id}", border=False):
        new = st.text_input("Nome completo", p["name"])
        if st.form_submit_button("Salvar nome", icon=":material/check:", disabled=VIEW is not None):
            try:
                with session() as conn:
                    st.session_state["ps_msg"] = (f"Nome salvo: {pessoas.rename(conn, person_id, new)}.", True)
                st.rerun()
            except pessoas.Invalid as e:
                st.error(str(e))
    if rows:
        st.markdown("**Lançamentos em dinheiro e cheque**" if u["checks"] or u["check_out"] else "**Lançamentos em dinheiro**")
        visual.rows([visual.row_html(visual.mark(r["category"], "category", small=True), r["category"],
                                     " · ".join(x for x in (f"{date.fromisoformat(r['date'][:10]):%d/%m/%Y}",
                                                            r["description"], r["comment"]) if x),
                                     brl(abs(r["amount"])), "recebi" if r["amount"] > 0 else "paguei",
                                     value_class="in" if r["amount"] > 0 else "") for r in rows])
    if u["loans"]:
        visual.scope("O detalhe dos empréstimos e vendas fica em Empréstimos e vendas → Ficha por pessoa.")
    if not u["entries"] and not u["loans"]:
        if st.button("Apagar ficha", key=f"ps_del_{person_id}", icon=":material/delete:", disabled=VIEW is not None,
                     help="Só aparece para quem ainda não está em nenhum lançamento, empréstimo ou venda."):
            with session() as conn:
                pessoas.delete(conn, person_id)
            st.session_state["ps_msg"] = (f"Ficha de {p['name']} apagada.", True)
            st.rerun()


def category_names(conn, tx_id: str, cats: list[str]) -> dict[str, str]:
    """Como cada categoria aparece na lista deste lançamento ("Reembolso de Viagem" quando o dinheiro entrou)."""
    t = conn.execute("SELECT amount FROM transactions WHERE id=?", (tx_id,)).fetchone()
    return {c: categorias.label(conn, c, t["amount"] if t else -1) for c in cats}


@st.dialog("Lançamento", width="large")
def tx_dialog(tx_id: str) -> None:
    """Tudo sobre um lançamento e a correção no próprio lugar (categoria, regra e subdivisão)."""
    def txt(v) -> str:
        return "" if v is None or pd.isna(v) else str(v).strip()

    with session() as conn:
        t = analytics.transactions(conn)
        cats, tags = correcoes.allowed_categories(conn, tx_id, all_categories(conn)), all_tags(conn)
        cat_names = category_names(conn, tx_id, cats)
    hit = t[t["id"] == tx_id]
    if hit.empty:
        st.info("Lançamento não encontrado.")
        return
    r = next(hit.itertuples())
    title = txt(r.counterparty) or txt(r.description) or "Sem descrição"
    visual.hero(title, brl(abs(r.amount)), f"{r.date:%d/%m/%Y} · " + ("entrada" if r.amount > 0 else "saída"))
    n, tot = txt(r.installment_number), txt(r.total_installments)
    fields = [("Categoria", r.category + (" · escolhida por você" if r.account_id in OWN_ACCOUNTS else " · corrigida por você" if txt(r.manual_category) else " · pelas regras")),
              ("Categoria que veio do banco", txt(r.source_category)),
              ("Descrição", txt(r.description)), ("Quem recebeu ou enviou", txt(r.counterparty)),
              ("Por onde passou", paid_with(r)),
              ("De onde saiu", check_origin(r) or cash_origin(t, r)),
              ("Parcela", f"{int(float(n))} de {int(float(tot))}" if n and tot else ""),
              ("Produto", txt(r.product)), ("Subdivisão", txt(r.tag))]
    visual.rows([visual.row_html("", k, "", v) for k, v in fields if v])
    st.markdown("**Comentário**")
    with st.form(f"tx_note_{tx_id}", border=False):
        note = st.text_area("Comentário", txt(r.comment), key=f"tx_note_txt_{tx_id}", max_chars=1000,
                            label_visibility="collapsed",
                            placeholder="Escreva uma observação sua sobre este lançamento (ex.: presente de aniversário "
                                        "da Ana; dividido com o João).")
        if st.form_submit_button("Salvar comentário", icon=":material/chat:", disabled=VIEW is not None):
            with session() as conn:
                set_comment(conn, tx_id, note)
            st.session_state["fix_msg"] = "Comentário salvo." if note.strip() else "Comentário apagado."
            st.rerun()
    st.markdown("**Corrigir**")
    pend = st.session_state.get("fix_pending")
    if pend and pend["tx_id"] == tx_id:
        fix_confirm_body(pend, in_dialog=True)
        return
    with st.form(f"tx_fix_{tx_id}", border=False):
        new_cat = st.selectbox("Categoria certa", cats, index=cats.index(r.category) if r.category in cats else 0,
                               format_func=cat_names.get)
        scope_ = st.radio("Aplicar em", ["Só este lançamento", "Sempre que aparecer este nome"], horizontal=True)
        name = st.text_input("Nome que identifica (para “sempre”)", rule_name(r),
                             help="Pode encurtar: 'MARIA SILVA' pega todo Pix com esse nome. Acentos e maiúsculas "
                                  "não importam.")
        t1, t2 = st.columns(2)
        cur_tag = txt(r.tag)
        tag_pick = t1.selectbox("Subdivisão (opcional)", ["— nenhuma —"] + tags,
                                index=(tags.index(cur_tag) + 1) if cur_tag in tags else 0)
        tag_new = t2.text_input("…ou criar nova subdivisão", placeholder="ex.: Viagem Rio 2027")
        if st.form_submit_button("Salvar correção", type="primary", disabled=VIEW is not None):
            tag = tag_new.strip() or (None if tag_pick == "— nenhuma —" else tag_pick)
            if new_cat == analytics.LOAN_CATEGORY and new_cat != r.category and r.amount < 0:
                loan_redirect(r, scope_ != "Só este lançamento")
                st.rerun()
            st.session_state["fix_pending"] = fix_request(r, new_cat, scope_, name, tag)
            st.rerun(scope="fragment")
    if txt(r.manual_category) and r.account_id not in OWN_ACCOUNTS and st.button("Voltar à categoria automática", key=f"tx_auto_{tx_id}",
                                            icon=":material/undo:", disabled=VIEW is not None,
                                            help="Apaga a sua correção deste lançamento: vale de novo o que as regras "
                                                 "dizem. Pede confirmação."):
        st.session_state["fix_pending"] = fix_request(r, None, "Só este lançamento", "", txt(r.tag) or None)
        st.rerun(scope="fragment")
    if VIEW is None:
        cash_actions(r)
    if r.amount < 0 and VIEW is None and r.category != WITHDRAWAL:
        if st.button("Dizer qual produto foi esta compra" if not txt(r.product)
                     else f"Editar o produto ({txt(r.product)})", key=f"tx_prod_{tx_id}",
                     icon=":material/shopping_bag:",
                     help="Abre Produtos com esta compra escolhida: nome, loja, tipo de local e se foi cancelada."):
            goto_product(tx_id)  # dentro do diálogo só o diálogo roda de novo: precisa recarregar a tela toda
            st.rerun()
    visual.scope("Suas correções sempre vencem as regras padrão.")


CHANNEL_ICONS = {"Online": "language", "Loja física": "storefront", "Particular": "person"}


def purchase_sub(r) -> str:
    """Linha de baixo de uma compra: local, data, pagamento, parcelas e o que falta."""
    bits = [" · ".join(x for x in (r.store or "", r.channel or "") if x), f"comprado em {r.bought:%d/%m/%Y}",
            paid_with(r.first_tx), produtos.installment_text(r)]
    if r.cancelled:
        bits.append("cancelada e estornada")
    elif r.remaining > 0.005:
        bits.append(f"faltam {brl(r.remaining)}")
    return " · ".join(b for b in bits if b)


@st.dialog("Compra", width="large")
def purchase_dialog(link_id: int) -> None:
    """Uma compra: as parcelas que já chegaram, as que faltam, e editar ou desvincular o produto."""
    with session() as conn:
        allp = produtos.purchases(conn)
    hit = allp[allp["link_id"] == link_id]
    if hit.empty:
        st.info("Compra não encontrada.")
        return
    r = next(hit.itertuples())
    visual.hero(r.product, brl(r.total), purchase_sub(r))
    if r.cancelled:
        st.info("Compra **cancelada**: o valor voltou como crédito no cartão. As parcelas continuam aparecendo na "
                "fatura, mas não contam como gasto.", icon=":material/remove_shopping_cart:")
    g = r.rows.sort_values(["installment_number", "date"], na_position="first")
    now = pd.Timestamp(date.today())
    items = []
    for t in g.itertuples():
        n = (f"parcela {int(t.installment_number)} de {int(t.total_installments)}"
             if pd.notna(t.installment_number) and pd.notna(t.total_installments) else "à vista")
        desc = " ".join(next((str(v) for v in (t.counterparty, t.description) if isinstance(v, str) and v.strip()),
                             "").split())
        items.append(visual.row_html("", f"{t.date:%d/%m/%Y}", f"{n} · {desc}", brl(t.value),
                                     badge_html=visual.badge("Paga", "ok") if t.date <= now
                                     else visual.badge("A pagar", "info")))
    visual.rows(items)
    if r.installments > 1:
        nums = g["installment_number"].dropna().astype(int)
        before, after = int(nums.min()) - 1, r.installments - int(nums.max())
        notes = []
        if before > 0:
            notes.append(f"as parcelas 1 a {before} são de antes do histórico do app e contam como pagas")
        if after > 0:
            notes.append(f"o banco ainda não mandou {after} parcela{'s' if after > 1 else ''}; o total conta "
                         f"{after} × {brl(r.parcel)}")
        if notes:
            visual.scope("Total de " + brl(r.total) + ": " + "; ".join(notes) + ".")
    if VIEW is not None:
        return
    first_id = str(g.iloc[-1]["id"])
    c1, c2 = st.columns(2)
    if c1.button("Editar", icon=":material/edit:", key=f"pr_edit_{link_id}", use_container_width=True):
        goto_product(first_id)
        st.rerun()
    if st.session_state.get("pr_unlink") == link_id:
        st.warning(f"Tirar o produto **{r.product}** desta compra? As parcelas voltam para a categoria das regras. "
                   "Dá para desfazer no Histórico de correções, em Gastos.")
        if st.button("Confirmar e desvincular", type="primary", key=f"pr_unlink_ok_{link_id}"):
            with session() as conn:
                old = conn.execute("SELECT category FROM transactions WHERE id=?", (first_id,)).fetchone()
                row = produtos.unlink(conn, link_id)
                correcoes.log_product(conn, first_id, old[0] if old else None, None, [row] if row else [])
            st.session_state.pop("pr_unlink", None)
            st.session_state["pr_msg"] = f"Produto **{r.product}** desvinculado da compra."
            st.rerun()
    elif c2.button("Desvincular", icon=":material/link_off:", key=f"pr_unlink_{link_id}", use_container_width=True):
        st.session_state["pr_unlink"] = link_id
        st.rerun(scope="fragment")


def product_form(out: pd.DataFrame) -> None:
    """Cadastro: escolher a compra, dar nome, loja, tipo de local, e se foi cancelada. Confirma antes de gravar."""
    ss = st.session_state

    def txt(v) -> str:
        return "" if v is None or pd.isna(v) else str(v).strip()

    pend = ss.get("pr_pending")
    if pend:
        st.markdown("**Confira antes de salvar**")
        lines = [("Compra", pend["label"]), ("Produto", pend["product"]),
                 ("Local", " · ".join(x for x in (pend["store"], pend["channel"]) if x)),
                 ("Categoria", produtos.cz.CANCELLED_CATEGORY + " (não conta como gasto)" if pend["cancelled"]
                  else pend["category"]),
                 ("Vale para", pend["scope"])]
        if pend["replaces"]:
            lines.append(("Substitui", pend["replaces"]))
        visual.rows([visual.row_html("", k, "", v) for k, v in lines if v])
        a, b = st.columns(2)
        if a.button("Confirmar e salvar", type="primary", icon=":material/check:", key="pr_ok",
                    use_container_width=True):
            with session() as conn:
                old = conn.execute("SELECT category FROM transactions WHERE id=?", (pend["tx_id"],)).fetchone()
                new_id, replaced = produtos.link(conn, pend["tx_id"], pend["product"], pend["store"], pend["channel"],
                                                 category=pend["category"], cancelled=pend["cancelled"])
                correcoes.log_product(conn, pend["tx_id"], old[0] if old else None, new_id, replaced)
                n = conn.execute("SELECT COUNT(*) FROM transactions WHERE product_link_id=?", (new_id,)).fetchone()[0]
            ss.pop("pr_pending", None)
            ss.pop("pr_tx", None)
            ss["pr_msg"] = (f"**{pend['product']}** salvo em {n} lançamento{'s' if n != 1 else ''} desta compra"
                            + (" e marcado como cancelado (fora dos gastos)." if pend["cancelled"] else "."))
            st.rerun()
        if b.button("Voltar", icon=":material/arrow_back:", key="pr_back", use_container_width=True):
            ss.pop("pr_pending", None)
            st.rerun()
        return

    if out.empty:
        st.info("Nenhuma saída para escolher.")
        return
    q = st.text_input("Buscar a compra", key="pr_busca", placeholder="loja, valor ou nome de quem recebeu")
    show = out
    if q:
        hay = (out["description"].fillna("") + " " + out["counterparty"].fillna("") + " " + out["product"].fillna("")
               + " " + out["value"].map(brl))
        show = out[hay.str.contains(q, case=False, regex=False)]
    pre = ss.get("pr_tx")
    if pre and pre in set(out["id"]) and pre not in set(show["id"]):
        show = pd.concat([out[out["id"] == pre], show])
    show = show.head(400)
    if show.empty:
        st.info("Nada encontrado com essa busca.")
        return

    def label(r) -> str:
        parc = f"{int(r.total_installments)}x de {brl(r.value)}" if pd.notna(r.total_installments) and \
            r.total_installments > 1 else brl(r.value)
        who = " ".join((txt(r.counterparty) or txt(r.description)).split())
        return " · ".join(x for x in (f"{r.date:%d/%m/%Y}", who, parc, f"[{r.category}]", txt(r.product)) if x)
    opts = {label(r): r for r in show.itertuples()}
    keys = list(opts)
    idx = next((i for i, k in enumerate(keys) if opts[k].id == pre), 0)
    chosen = opts[st.selectbox("Compra", keys, index=idx, key=f"pr_pick_{pre or ''}")]
    with session() as conn:
        cur = produtos.current(conn, chosen.id)
        cats = categorias.available(conn, categorias.OUT)
    n = int(chosen.total_installments) if pd.notna(chosen.total_installments) and chosen.total_installments > 1 else 1
    scope_txt = (f"as {n} parcelas desta compra, inclusive as que o banco ainda não mandou" if n > 1
                 else "este lançamento (compra à vista)")
    if cur is not None:
        st.info(f"Esta compra já está como **{cur['product']}**. Salvar troca o que está gravado; não cria um "
                "segundo vínculo.", icon=":material/info:")
    if cur is not None:
        d_prod, d_store, d_chan = cur["product"], cur["store"] or "", cur["channel"] or "Online"
        d_cat, d_canc = cur["category"] or produtos.cz.PRODUCT_CATEGORY, bool(cur["cancelled"])
    else:
        d_prod, d_store = "", produtos.guess_store(txt(chosen.description), txt(chosen.counterparty))
        d_chan = "Online" if txt(chosen.account_type) == "CREDIT" else "Particular" \
            if txt(chosen.payment_method).upper() == "PIX" else "Loja física"
        d_cat, d_canc = produtos.cz.PRODUCT_CATEGORY, False
    if d_cat not in cats:
        cats = [d_cat] + cats
    with st.form(f"pr_form_{chosen.id}"):
        pname = st.text_input("Produto", d_prod, placeholder="ex.: HD 6TB Seagate Skyhawk")
        c1, c2 = st.columns(2)
        store = c1.text_input("Loja ou de quem comprou", d_store, placeholder="ex.: Mercado Livre, FNAC Lisboa")
        chan = c2.radio("Tipo de local", produtos.CHANNELS, index=produtos.CHANNELS.index(d_chan)
                        if d_chan in produtos.CHANNELS else 0, horizontal=True)
        cat = st.selectbox("Categoria", cats, index=cats.index(d_cat))
        canc = st.checkbox("Compra cancelada (o valor foi estornado)", d_canc,
                           help="As parcelas continuam na fatura, mas a compra sai dos gastos e aparece riscada aqui.")
        visual.scope(f"Vale para {scope_txt}.")
        if st.form_submit_button("Salvar produto", type="primary", disabled=VIEW is not None):
            if not pname.strip():
                st.error("Escreva o nome do produto.")
            else:
                ss["pr_pending"] = {"tx_id": chosen.id, "label": label(chosen), "product": " ".join(pname.split()),
                                    "store": store.strip(), "channel": chan, "category": cat, "cancelled": canc,
                                    "scope": scope_txt[0].upper() + scope_txt[1:],
                                    "replaces": cur["product"] if cur is not None else ""}
                st.rerun()


def goto_gastos() -> None:
    """Abre Gastos no mesmo período que está na Visão geral: o total clicado reaparece igual no detalhe."""
    st.session_state["gs_periodo"] = st.session_state.get("vg_periodo") or periodo.CUR_MONTH
    st.session_state["page"] = "Gastos"


@st.dialog("Registrar recebimento")
def receive_dialog(item: dict) -> None:
    """Baixa interna de um recebimento (registro; nenhum dinheiro é movimentado pelo painel)."""
    directed = item.get("directed", True)
    st.markdown(item.get("head") or f"**{item['person']}** · {item['what']} · vencimento {item['due']:%d/%m/%Y}")
    rd = st.date_input("Data do recebimento", value=date.today(), format="DD/MM/YYYY", key="vg_rc_date")
    ra = st.number_input("Valor recebido (R$)", min_value=0.0, value=float(item["amount"]), step=50.0, key="vg_rc_amt")
    st.caption(("O valor abate este empréstimo ou venda, começando pelas parcelas mais antigas. " if directed else
                "O valor abate os empréstimos desta pessoa, começando pelos mais antigos; se sobrar, passa para o "
                "próximo. ") + "Só registra o que você já recebeu: o painel não movimenta dinheiro.")
    if st.button("Registrar recebimento", type="primary", disabled=ra <= 0, key="vg_rc_save"):
        with session() as conn:
            conn.execute("INSERT INTO loan_payments(loan_id, date, amount, note, directed, order_mode) "
                         "VALUES (?,?,?,?,?,'antigas')", (item["id"], rd.isoformat(), ra, "manual", int(directed)))
        st.rerun()


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def result_text(r) -> str:
    """Resultado de um empréstimo em uma frase: juros recebidos x previstos e pontualidade (linha de loan_results)."""
    parts = [f"juros recebidos {brl(r.interest_received)} de {brl(r.interest_expected)} previstos"
             if r.interest_expected > 0.005 else "sem juros"]
    if not r.scheduled:
        parts.append("sem data combinada: não há atraso a medir")
    elif r.due_count:
        parts.append(f"{r.on_time} de {_plural(r.due_count, 'parcela vencida paga', 'parcelas vencidas pagas')} em dia")
        if r.late_paid:
            parts.append(_plural(r.late_paid, "paga com atraso", "pagas com atraso"))
        if r.late_open:
            parts.append(_plural(r.late_open, "vencida em aberto", "vencidas em aberto"))
        if r.late_days:
            parts.append(f"{_plural(r.late_days, 'dia', 'dias')} de atraso somados")
    else:
        parts.append("nenhuma parcela venceu ainda")
    if r.done and r.realized_rate is not None and pd.notna(r.realized_rate):
        parts.append(f"taxa realizada {100 * r.realized_rate:.2f}% ao mês (combinada {100 * r.agreed_rate:.2f}%)"
                     .replace(".", ","))
    return " · ".join(parts)


@st.dialog("Ficha da pessoa", width="large")
def person_dialog(person: str, asof: date) -> None:
    """Tudo sobre uma pessoa num lugar só: saldo, empréstimos e vendas, próximas parcelas e linha do tempo. Só consulta."""
    with session() as conn:
        status = analytics.loan_status(conn, asof)
        sched = analytics.loan_schedule_open(conn, asof)
        res = analytics.loan_results(conn, asof)
        pays = pd.read_sql("SELECT p.date, p.amount, p.note, p.transaction_id, l.kind, l.item FROM loan_payments p "
                           "JOIN loans l ON l.id = p.loan_id WHERE l.person = ? ORDER BY p.date DESC, p.id DESC",
                           conn, params=(person,))
    mine = status[status["person"] == person] if not status.empty else status
    if mine.empty:
        st.info("Nada registrado para esta pessoa.")
        return
    open_ = mine[mine["closed"] == 0]
    late = float(open_["overdue"].sum())
    visual.hero(f"{person} · falta receber em {asof:%d/%m/%Y}", brl(open_["remaining"].sum()),
                f"emprestado ou vendido {brl(mine['principal'].sum())} · já recebido {brl(mine['paid'].sum())}"
                + ("<br>" + visual.badge(f"{brl(late)} em atraso", "late") if late > 0.005 else ""))
    by_id = {r.id: r for r in res.itertuples()} if not res.empty else {}
    st.markdown("**Empréstimos e vendas**")
    items = []
    for r in mine.sort_values("date", ascending=False).itertuples():
        when = f"{date.fromisoformat(str(r.date)[:10]):%d/%m/%Y}"
        sale = r.kind == "venda"
        title = f"Venda: {r.item or 'sem descrição'}" if sale else f"Empréstimo de {brl(r.principal)}"
        sub = (f"em {when} · {brl(r.principal)} · recebido {brl(r.paid)}" if sale else
               f"em {when} · " + (result_text(by_id[r.id]) if r.id in by_id else f"recebido {brl(r.paid)}"))
        badge = (visual.badge("Quitado", "ok") if r.closed else
                 visual.badge(f"{brl(r.overdue)} em atraso", "late") if r.overdue > 0.005 else "")
        items.append(visual.row_html(visual.mark("sell" if sale else "handshake", "icon"), title, sub,
                                     brl(r.remaining), "falta receber", badge_html=badge, badge_below=True))
    visual.rows(items)
    nxt = sched[sched["person"] == person].sort_values("due_date") if not sched.empty else sched
    if not nxt.empty:
        st.markdown("**Parcelas em aberto**")
        visual.rows([visual.row_html(visual.mark("event", "icon", small=True),
                                     f"Vencimento {date.fromisoformat(r.due_date):%d/%m/%Y}", f"parcela de {brl(r.amount)}",
                                     brl(r.remaining), "em aberto",
                                     badge_html=visual.due_badge(date.fromisoformat(r.due_date), asof))
                     for r in nxt.itertuples()])
    st.markdown("**Linha do tempo**")
    events = [(str(r.date)[:10], 0, visual.row_html(
        visual.mark("north_east", "icon", small=True),
        "Você vendeu" if r.kind == "venda" else "Você emprestou",
        f"{date.fromisoformat(str(r.date)[:10]):%d/%m/%Y}" + (f" · {r.item}" if r.kind == "venda" and r.item else "")
        + (f" · {r.note}" if isinstance(r.note, str) and r.note.strip() else ""), brl(r.principal)))
        for r in mine.itertuples()]
    events += [(str(r.date)[:10], 1, visual.row_html(
        visual.mark("south_west", "icon", small=True), "Você recebeu",
        f"{date.fromisoformat(str(r.date)[:10]):%d/%m/%Y} · "
        + ("Pix ligado ao lançamento do banco" if isinstance(r.transaction_id, str) and r.transaction_id
           else "lançado à mão") + (f" · venda: {r.item}" if r.kind == "venda" and r.item else ""),
        brl(r.amount), value_class="in")) for r in pays.itertuples()]
    visual.rows([h for _, _, h in sorted(events, key=lambda e: (e[0], e[1]), reverse=True)])
    visual.scope("Só consulta. Para registrar um recebimento, feche a ficha e use “Dar baixa”.")


@st.dialog("Confirmar Pix como pagamento")
def pix_confirm_dialog(q: dict) -> None:
    """Baixa interna de um Pix que já entrou na conta. O painel não movimenta dinheiro."""
    st.markdown(f"**{brl(q['amount'])}** recebido em {q['date']:%d/%m/%Y} de **{q['from'] or 'remetente não informado'}**".replace("$", "\\$"))
    labels = {f"{t['label']} · falta {brl(t['remaining'])}": t for t in q["targets"]}
    pick = labels[st.radio(f"Abater de qual registro de {q['person']}?", list(labels), key="fq_target")]
    st.caption(("O valor abate esta venda, começando pelas parcelas mais antigas. " if pick["kind"] == "venda" else
                "O valor abate os empréstimos desta pessoa, começando pelos mais antigos. ")
               + "Esse Pix deixa de contar como entrada comum e passa a contar como recebimento de "
               + ("venda" if pick["kind"] == "venda" else "empréstimo")
               + ", igual ao que o painel faz quando casa um Pix sozinho.")
    if st.button("Confirmar pagamento", type="primary", key="fq_save"):
        with session() as conn:
            analytics.confirm_loan_pix(conn, q["tx_id"], pick["id"])
        st.rerun()


@st.dialog("Registrar pagamento de parcela")
def pay_dialog(item: dict) -> None:
    """Registro de uma parcela de dívida com banco que você já pagou."""
    st.markdown(f"**{item['person']}** · parcela com vencimento {item['due']:%d/%m/%Y}")
    pd_ = st.date_input("Data do pagamento", value=date.today(), format="DD/MM/YYYY", key="vg_bp_date")
    pa = st.number_input("Valor pago (R$)", min_value=0.0, value=float(item["amount"]), step=10.0, key="vg_bp_amt")
    st.caption("Só registra um pagamento que você já fez no banco: o painel não paga nada.")
    if st.button("Registrar pagamento", type="primary", disabled=pa <= 0, key="vg_bp_save"):
        with session() as conn:
            conn.execute("INSERT INTO bank_loan_payments(bank_loan_id, date, amount) VALUES (?,?,?)",
                         (item["id"], pd_.isoformat(), pa))
        st.rerun()


if os.getenv("FIN_ENV_NAME") == "dev":
    st.sidebar.warning("**Desenvolvimento** — dados de teste (clone de prod)")
st.sidebar.caption(f"Base: `{DB}` · versão {__version__}")


@st.cache_data(ttl=3600, show_spinner=False)
def _market(since: str):
    from financas import mercado
    return mercado.load(date.fromisoformat(since))


def pct_br(v, digits: int = 2, sign: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}%".replace(".", ",") if sign else f"{v:.{digits}f}%".replace(".", ",")


WEEKDAYS = ["D", "S", "T", "Q", "Q", "S", "S"]


def _cal_click(d: date) -> None:
    sel = st.session_state.get("_cal_sel") or []
    st.session_state["_cal_sel"] = [d] if len(sel) != 1 else sorted([sel[0], d])


def _cal_move(step: int, months: list) -> None:
    cur = st.session_state.get("_cal_month_pick", months[-1])
    i = max(0, min(len(months) - 1, months.index(cur) + step)) if cur in months else len(months) - 1
    st.session_state["_cal_month_pick"] = months[i]


@st.dialog("Escolher o período", width="large")
def period_dialog(events: dict, first: date, today: date) -> None:
    """Calendário: verde = dia com compra, vermelho = dia com venda. Um clique marca o início, outro o fim."""
    import calendar as cal
    ss = st.session_state
    if "_cal_sel" not in ss:
        ss["_cal_sel"] = list(ss.get("inv_custom") or [])
    sel = ss["_cal_sel"]
    months, m = [], first.replace(day=1)
    while m <= today:
        months.append(m)
        m = (m + timedelta(days=32)).replace(day=1)
    if ss.get("_cal_month_pick") not in months:
        ss["_cal_month_pick"] = (sel[-1] if sel else today).replace(day=1)

    def month_label(mm: date) -> str:
        days = [e for d, e in events.items() if d.year == mm.year and d.month == mm.month]
        nb, ns = sum(bool(e["buy"]) for e in days), sum(bool(e["sell"]) for e in days)
        extra = " · ".join(x for x in (f"{nb} dia{'s' if nb > 1 else ''} com compra" if nb else "",
                                       f"{ns} com venda" if ns else "") if x)
        return month_name(mm.strftime("%Y-%m")) + (f"  ({extra})" if extra else "")

    a, b, c = st.container(key="cal_nav").columns([1, 6, 1], vertical_alignment="bottom")
    a.button("", icon=":material/chevron_left:", key="cal_prev", on_click=_cal_move, args=(-1, months),
             use_container_width=True, help="Mês anterior")
    b.selectbox("Mês", months, key="_cal_month_pick", format_func=month_label, label_visibility="collapsed")
    c.button("", icon=":material/chevron_right:", key="cal_next", on_click=_cal_move, args=(1, months),
             use_container_width=True, help="Mês seguinte")
    st.html('<div class="pf-cal-legend"><span><i class="b"></i>compra</span><span><i class="s"></i>venda</span>'
            '<span><i class="x"></i>compra e venda</span><span><i class="r"></i>período escolhido</span></div>')
    mm = ss["_cal_month_pick"]
    lo, hi = (sel[0], sel[-1]) if sel else (None, None)
    with st.container(key="cal_grid"):
        head = st.columns(7, gap="small")
        for i, w in enumerate(WEEKDAYS):
            head[i].html(f'<div class="pf-cal-wd">{w}</div>')
        for week in cal.Calendar(firstweekday=6).monthdatescalendar(mm.year, mm.month):
            cols = st.columns(7, gap="small")
            for i, d in enumerate(week):
                if d.month != mm.month:
                    cols[i].html('<div class="pf-cal-out"></div>')
                    continue
                e = events.get(d) or {"buy": [], "sell": []}
                kind = "x" if e["buy"] and e["sell"] else "b" if e["buy"] else "s" if e["sell"] else "n"
                mark = 2 if d in (lo, hi) else 1 if lo and lo <= d <= hi else 0
                tip = "\n\n".join(e["buy"][:6] + (["…"] if len(e["buy"]) > 6 else [])
                                  + e["sell"][:6] + (["…"] if len(e["sell"]) > 6 else [])) or None
                cols[i].button(str(d.day), key=f"cal_{kind}_{mark}_{d:%Y%m%d}", on_click=_cal_click, args=(d,),
                               disabled=d > today or d < first, help=tip, use_container_width=True)
    if not sel:
        txt = "Clique no dia de início e depois no dia final (um dia só: clique nele e aplique)."
    elif len(sel) == 1:
        txt = f"Início: **{sel[0]:%d/%m/%Y}**. Clique no dia final, ou aplique para ver só este dia."
    else:
        txt = f"De **{sel[0]:%d/%m/%Y}** a **{sel[1]:%d/%m/%Y}** ({(sel[1] - sel[0]).days + 1} dias)."
    st.markdown(txt)
    x, y = st.columns(2)
    if x.button("Limpar", key="cal_clear", use_container_width=True):
        ss["_cal_sel"] = []
        st.rerun(scope="fragment")
    if y.button("Aplicar", key="cal_apply", type="primary", use_container_width=True, disabled=not sel):
        ss["inv_custom"] = (sel[0], sel[-1])
        ss.pop("_cal_sel", None)
        st.rerun()


def _inv_period_changed() -> None:
    if st.session_state.get("inv_per") == "Personalizado":
        st.session_state["_inv_cal_open"] = True


def period_picker(events: dict, first: date, today: date) -> tuple[str, date, date]:
    """1m · 3m · 6m · 1 ano · YTD · Desde o início · Personalizado (abre o calendário)."""
    from financas import periodo
    ss = st.session_state
    a, b = st.columns([7, 3], vertical_alignment="bottom")
    choice = a.segmented_control("Período analisado", periodo.PRESETS, default=periodo.SINCE_START, key="inv_per",
                                 on_change=_inv_period_changed,
                                 help="Quanto cada investimento rendeu entre as duas datas: valor no fim − valor no "
                                      "começo − o que você aplicou + o que resgatou ou vendeu no período. "
                                      + PERIOD_HELP) or periodo.SINCE_START
    if choice == "Personalizado":
        if not ss.get("inv_custom"):
            ss["_inv_cal_open"] = True
        if b.button("Escolher datas", icon=":material/calendar_month:", key="inv_cal_btn", use_container_width=True):
            ss["_inv_cal_open"] = True
    if ss.pop("_inv_cal_open", False):
        period_dialog(events, first, today)
    lo, hi = periodo.preset_range(choice, today, first, ss.get("inv_custom"))
    return choice, lo, hi


def investment_details(hold: pd.DataFrame) -> None:
    """Renda fixa e fundos título a título: rendeu quanto, sai quanto hoje, sai quanto numa data."""
    from financas import cripto, periodo
    from financas import rendafixa as rf

    st.subheader("Como cada investimento está indo")
    ts = rf.titles(hold.to_dict("records")) if "raw" in hold else []
    if not ts:
        st.info("Sincronize a Pluggy uma vez (Sincronizar → Sincronizar tudo) para ver, título a título, "
                "quanto aplicou, quanto rendeu e quanto sai se resgatar hoje ou numa data.")
        return
    today = date.today()
    with session() as conn:
        cdata = cripto.load(conn)
    first = min([rf.oldest_start(ts) or today]
                + ([date.fromisoformat(cdata["first_trade"])] if cdata else []))
    with st.spinner("Buscando CDI e IPCA no Banco Central…"):
        idx = rf.Indices(_market(first.isoformat()))

    # fundos: aplicado e rendimento vêm do extrato da conta da corretora (a corretora não manda pela Pluggy)
    from financas import fundos
    fund_perf: dict[int, dict] = {}
    fund_pending: list = []
    fund_auto: list = []
    with session() as conn:
        links = fundos.load_links(conn)
        for inst in sorted({t.source.split(" (")[0] for t in ts if t.is_fund}):
            group = [t for t in ts if t.is_fund and t.source.split(" (")[0] == inst]
            auto: list = []
            by_fund, pend, hist = fundos.movements(conn, inst, [t.name for t in group], links,
                                                   {t.name: t.gross_now for t in group}, auto)
            fund_auto += [(inst, m) for m in auto]
            fund_pending += [(inst, p, [t.name for t in group]) for p in pend]
            for t in group:
                p = fundos.performance(by_fund.get(t.name, []), t.gross_now, t.net_now, t.ref, idx, hist,
                                       ir_now=t.ir_now)
                if p:
                    p["flows"] = by_fund[t.name]
                    fund_perf[id(t)] = p

    # ---- período analisado: dias com compra (verde) e venda (vermelho) no calendário
    events: dict = {}
    for t in ts:
        fp = fund_perf.get(id(t))
        if fp:
            for f in fp["flows"]:
                periodo.add_event(events, f.when, "buy" if f.amount > 0 else "sell",
                                  f"{'Aplicação' if f.amount > 0 else 'Resgate'} em {t.name} ({brl(abs(f.amount))})")
        elif t.start and t.applied:
            periodo.add_event(events, t.start, "buy", f"Aplicação em {t.name} ({brl(t.applied)})")
    if cdata:
        periodo.crypto_events(events, cdata["trades"], usd)
    first = min([first] + list(events))
    per_name, p_lo, p_hi = period_picker(events, first, today)
    whole = per_name == periodo.SINCE_START
    s_day = p_lo - timedelta(days=1)
    if s_day < first:
        p_lo, s_day = first, first - timedelta(days=1)
    per_txt = (f"{p_lo:%d/%m/%Y}" if p_lo == p_hi else f"{p_lo:%d/%m/%Y} a {p_hi:%d/%m/%Y}")

    c1, c2 = st.columns([5, 7], gap="large")
    when = c1.date_input("Simular resgate em", value=today.replace(year=today.year + 1), min_value=today,
                         max_value=date(2100, 12, 31), format="DD/MM/YYYY", key="inv_when",
                         help="Mostra em cada título quanto sairia, já sem IR e IOF, se resgatasse nesta data.")
    curve = [t for t in ts if t.has_curve]
    applied = sum(t.applied for t in curve)
    net_now = sum(t.net_now for t in curve)
    at = [rf.value_at(t, idx, when) for t in curve]
    at_ok = [v for v in at if v]
    with c2, st.container(border=True, key="inv_rf_total"):
        items = [("Aplicado (títulos com taxa)", brl(applied), f"{len(curve)} títulos"),
                 ("Líquido se resgatar hoje", brl(net_now), pct_br(100 * (net_now / applied - 1), sign=True)
                  + " sobre o aplicado" if applied else "", "in" if net_now >= applied else "out")]
        if at_ok:
            items.append((f"Líquido em {when:%d/%m/%Y} (estimado)", brl(sum(v["net"] for v in at_ok)),
                          f"{len(at_ok)} de {len(curve)} títulos" if len(at_ok) < len(curve) else "todos os títulos"))
        st.html(visual.facts_html(items))
    if not idx.ok:
        st.warning("Sem os índices do Banco Central (sem internet?): títulos atrelados a CDI e IPCA aparecem "
                   "sem projeção. Os prefixados continuam calculados.")
    else:
        visual.scope(f"Projeções com CDI e IPCA previstos pelo Boletim Focus de "
                     f"{pd.Timestamp(idx.focus_date):%d/%m/%Y} e CDI de hoje {pct_br(idx.cdi_now)} a.a. "
                     "(Banco Central). São estimativas: o índice real vai ser outro. Não é recomendação.")

    for inst, m in fund_auto:  # ligadas sozinhas pelo valor: só um aviso, sem pedir confirmação
        months = sorted({f"{f.when:%m/%Y}" for f in m.flows})
        visual.scope(f"{visual.institution_name(inst)}: {len(m.flows)} aplicação(ões) sem nome do fundo no extrato "
                     f"(TED para o banco {m.bank}, {months[0]}" + (f" a {months[-1]}" if len(months) > 1 else "")
                     + f", {brl(m.total)}) ligadas pelo valor a {m.fund}: "
                     + ("o resgate total dele" if m.closed else "o saldo e os resgates dele")
                     + f" ({brl(m.returned)}) só fecha com elas ({pct_br(100 * (m.returned / m.total - 1), 1, sign=True)}). "
                     "Nenhum outro fundo fecha a conta.")
    for j, (inst, p, names) in enumerate(fund_pending):
        with st.container(border=True, key=f"inv_fund_link_{j}"):
            dates = f"{p.flows[0].when:%d/%m/%Y}" + (f" a {p.flows[-1].when:%d/%m/%Y}" if len(p.flows) > 1 else "")
            st.html(visual.row_html(visual.mark("help", "icon"), "De qual fundo são estas aplicações?",
                                    f"{visual.institution_name(inst)}: {len(p.flows)} TED “APLICAÇÃO FUNDOS” para o "
                                    f"banco {p.bank}, de {dates}, sem o nome do fundo no extrato",
                                    brl(p.total), "aplicado", badge_html=visual.badge("Confirme uma vez", "soon"),
                                    badge_below=True))
            st.html('<hr class="pf-sep">'.join(visual.row_html("", f"{f.when:%d/%m/%Y}", "", brl(f.amount))
                                               for f in p.flows))
            NONE = "Não é de nenhum destes fundos"
            opts = names + [NONE]
            a, b = st.columns([3, 1], vertical_alignment="bottom")
            pick = a.selectbox("Fundo", opts, index=opts.index(p.suggestion) if p.suggestion in opts else 0,
                               key=f"inv_fund_pick_{j}",
                               help="O painel lembra: próximas aplicações para este banco já entram neste fundo.")
            if b.button("Confirmar", key=f"inv_fund_ok_{j}", type="primary", use_container_width=True):
                with session() as conn:
                    fundos.save_link(conn, p.key, "" if pick == NONE else pick)
                st.rerun()

    # ---- ordenar e filtrar os cartões (títulos, fundos e as moedas da Binance na mesma lista)
    sums = {id(t): rf.summary(t, idx) for t in ts}
    coins = [c for c in (cdata or {}).get("coins", []) if c.get("kind") != "reais"]
    for c in coins:
        c["moment"] = cripto.buy_moment(c.get("price_usd"), c.get("avg_usd"))
    is_coin = lambda x: isinstance(x, dict)  # noqa: E731 — moeda é dict; título é rf.Title

    # ---- resultado de cada um no período escolhido
    marks = cripto.period_marks(cdata, {s_day, p_hi, today}) if cdata and coins else {}
    per: dict[int, periodo.Result | None] = {}
    for t in ts:
        fp = fund_perf.get(id(t))
        if fp:
            per[id(t)] = periodo.fund_period(fp["flows"], t.gross_now, t.ref, fp.get("annual_pct"), p_lo, p_hi)
        else:
            per[id(t)] = periodo.title_period(t, idx, p_lo, p_hi)
    for c in coins:
        per[id(c)] = periodo.coin_period(c, marks, cdata["closes"], p_lo, p_hi, today)
    # quem só foi comprado depois do fim do período não existia nele
    after = [t for t in ts + coins if per.get(id(t)) is None]
    res = [r for r in per.values() if r]
    # desde o início, a cripto vale pela conta da Binance inteira (reais que entraram e saíram × o que vale hoje):
    # o histórico moeda a moeda tem buracos antigos (transferências internas que a Binance não mostra mais)
    bin_perf = None
    if whole and cdata and cdata.get("fiat") and coins:
        from financas import fundos as _f
        fl = [_f.Flow(date.fromisoformat(f["time"][:10]), f["amount"] if f["kind"] == "deposito" else -f["amount"])
              for f in cdata["fiat"]]
        bin_perf = _f.performance(fl, cdata["value_now"], cdata["value_now"], today)
    if bin_perf:
        coin_ids = {id(c) for c in coins}
        res_t = [r for k, r in per.items() if r and k not in coin_ids]
        p_gain = sum(r.gain for r in res_t) + bin_perf["gain_gross"]
        p_base = sum(r.base for r in res_t) + bin_perf["applied"]
        inflow = sum(r.inflow for r in res_t) + bin_perf["applied"]
        out = sum(r.outflow for r in res_t) + bin_perf["redeemed_gross"]
    else:
        p_gain, p_base = sum(r.gain for r in res), sum(r.base for r in res)
        inflow, out = sum(r.inflow for r in res), sum(r.outflow for r in res)
    cdi_p = (100 * (idx.cdi_factor(s_day, p_hi) - 1) if idx.ok and s_day >= min(idx.cdi, default=today)
             and p_hi > s_day else None)
    with st.container(border=True, key="inv_period"):
        lbl = "Desde a primeira aplicação" if whole else f"No período: {per_txt}"
        items_p = [(lbl, brl(p_gain), (pct_br(100 * p_gain / p_base, sign=True) + " sobre o que tinha no começo "
                                       "mais o que aplicou") if p_base > 0.01 else "",
                    "in" if p_gain >= 0 else "out")]
        if cdi_p is not None:
            items_p.append(("CDI no mesmo período", pct_br(cdi_p), "para comparar"))
        if inflow:
            items_p.append(("Aplicado / comprado no período", brl(inflow), "dinheiro novo, fora do resultado"
                            + (" · Binance: os reais depositados" if bin_perf else "")))
        if out:
            items_p.append(("Resgatado no período", brl(out), "fundos e saques em reais da Binance" if bin_perf
                            else "fundos"))
        items_p.append(("Investimentos no período", str(len(res)),
                        f"{len(after)} sem dado no período (comprado{'s' if len(after) > 1 else ''} depois ou sem preço)"
                        if after else ""))
        st.html(visual.facts_html(items_p))
        visual.scope("Resultado = valor no fim − valor no começo − o que entrou + o que saiu (rendimento bruto, antes "
                     "do IR). Entre a compra e hoje, títulos seguem o próprio índice e fundos a taxa média deles: "
                     "é estimado. "
                     + ("Cripto, desde o início, pela Binance inteira: o que vale hoje + o que você sacou − o que "
                        "depositou em reais (o mesmo “Ganho total” do quadro da Binance)." if bin_perf else
                        "Cripto usa o fechamento de cada dia (e só as moedas que você tem hoje)."))

    def annual(t) -> float | None:  # % ao ano desde a compra (comparável entre títulos de tamanhos diferentes)
        if is_coin(t):
            return None
        fp = fund_perf.get(id(t))
        return (fp or {}).get("annual_pct", sums[id(t)].get("annual_pct"))

    def gain(t) -> float | None:  # R$ desde o início (moeda: resultado em real do saldo de hoje) ou no período
        if not whole:
            return per[id(t)].gain if per.get(id(t)) else None
        if is_coin(t):
            return t.get("gain_brl")
        fp = fund_perf.get(id(t))
        return fp["gain_net"] if fp else sums[id(t)].get("gain_net")

    def kind(t) -> str:
        if is_coin(t):
            return "Cripto"
        return "Fundos" if t.is_fund else ("Tesouro" if t.market else "CDB e CRI")

    def index_of(t) -> str:
        if is_coin(t):
            return "Sem taxa"
        return {"PRE": "Prefixado", "CDI": "CDI", "SELIC": "CDI", "IPCA": "IPCA"}.get(t.index, "Sem taxa (fundo)")

    def locked(t) -> bool:
        if is_coin(t):
            return False
        return bool(t.grace and t.due and t.grace >= t.due - timedelta(days=5) and t.due > today and not t.market)

    def value(t) -> float:
        return t["value_brl"] if is_coin(t) else (t.net_now or 0)

    def source(t) -> str:
        return "binance" if is_coin(t) else t.source

    def due(t):
        return None if is_coin(t) else t.due

    def started(t):
        if is_coin(t):
            return date.fromisoformat(t["since"]) if t.get("since") else None
        return t.start

    def last(v, reverse: bool):  # quem não tem o dado vai para o fim nos dois sentidos
        return (v is None, -(v or 0) if reverse else (v or 0))

    SORTS = {
        "Maior valor": lambda t: -value(t),
        "Maior rendimento (% ao ano)": lambda t: last(annual(t), True),
        "Menor rendimento (% ao ano)": lambda t: last(annual(t), False),
        "Maior rendimento (R$)": lambda t: last(gain(t), True),
        "Menor rendimento (R$)": lambda t: last(gain(t), False),
        "Vencimento mais próximo": lambda t: (due(t) is None, due(t) or date.max),
        "Vencimento mais distante": lambda t: (due(t) is None, -(due(t).toordinal() if due(t) else 0)),
        "Mais recente (data da aplicação)": lambda t: (started(t) is None,
                                                       -(started(t).toordinal() if started(t) else 0)),
    }
    if not whole:
        def per_pct(t):
            return per[id(t)].pct if per.get(id(t)) else None
        SORTS["Maior rendimento no período (%)"] = lambda t: last(per_pct(t), True)
        SORTS["Menor rendimento no período (%)"] = lambda t: last(per_pct(t), False)
    if coins:
        SORTS["Cripto mais abaixo do preço médio"] = lambda t: (
            not is_coin(t) or t["moment"] is None, -((t.get("moment") or {}).get("below_pct", 0) if is_coin(t) else 0))
    items = ts + coins
    st.html('<p class="pf-eyebrow" style="margin-top:.8rem">Organizar os investimentos</p>')
    f1, f2 = st.columns(2, gap="medium")
    how = f1.selectbox("Ordenar por", list(SORTS), key="inv_sort",
                       help="Rendimento ao ano conta desde a compra (fundos: cada aplicação e resgate na sua data). "
                            "Rendimento em R$ segue o período analisado escolhido acima. "
                            "Cripto não tem rendimento ao ano nem vencimento: nessas ordens vai para o fim. "
                            "Quem não tem o dado vai para o fim.")
    insts = sorted({source(t) for t in items})
    pick_inst = f2.pills("Instituição", [visual.institution_name(x) for x in insts], selection_mode="multi",
                         key="inv_f_inst") if len(insts) > 1 else []
    g1, g2 = st.columns(2, gap="medium")
    kinds = [x for x in ("CDB e CRI", "Tesouro", "Fundos", "Cripto") if x in {kind(t) for t in items}]
    pick_kind = g1.pills("Tipo", kinds, selection_mode="multi", key="inv_f_kind")
    idxs = [x for x in ("Prefixado", "CDI", "IPCA") if x in {index_of(t) for t in items}]
    pick_idx = g2.pills("Indexador", idxs, selection_mode="multi", key="inv_f_idx")
    h1, h2 = st.columns(2, gap="medium")
    LIQ = ["Resgate livre", "Só no vencimento"]
    pick_liq = h1.pills("Liquidez", LIQ, selection_mode="multi", key="inv_f_liq",
                        help="“Só no vencimento”: tem carência até o vencimento. “Resgate livre”: Tesouro, fundos e "
                             "cripto, que saem a qualquer momento (pelo preço do dia).")
    SIT = {"ideal": "Momento ideal de compra", "compra": "Momento de compra", None: "Acima do preço médio"}
    sits = [v for k, v in SIT.items() if any((c["moment"] or {}).get("level") == k for c in coins)]
    pick_sit = h2.pills("Cripto: situação", sits, selection_mode="multi", key="inv_f_sit",
                        help="Pela cotação em dólar comparada ao seu preço médio em dólar. “Momento ideal”: 10% ou "
                             "mais abaixo do preço médio. É a sua regra, não uma recomendação.") if sits else []
    shown = [t for t in items
             if (whole or not (started(t) and started(t) > p_hi and per.get(id(t)) is None))
             and (not pick_kind or kind(t) in pick_kind)
             and (not pick_idx or index_of(t) in pick_idx)
             and (not pick_liq or LIQ[int(locked(t))] in pick_liq)
             and (not pick_inst or visual.institution_name(source(t)) in pick_inst)
             and (not pick_sit or (is_coin(t) and SIT[(t["moment"] or {}).get("level")] in pick_sit))]
    # o quadro da Binance (depósitos, resultado por moeda, imposto) aparece quando alguma moeda está na lista
    st.session_state["_inv_show_crypto"] = any(is_coin(t) for t in shown)
    order = sorted(shown, key=SORTS[how])
    if shown and len(shown) < len(items):
        visual.scope(f"Mostrando {len(shown)} de {len(items)} investimentos · {brl(sum(value(t) for t in shown))} "
                     "hoje. Os totais acima são da carteira toda.")
    if not shown:
        st.info("Nenhum investimento com esses filtros.")

    for i, t in enumerate(order):
        if is_coin(t):
            coin_card(t, cdata, None if whole else (per.get(id(t)), per_txt))
            continue
        s = sums[id(t)]
        fp = fund_perf.get(id(t))
        with st.container(border=True, key=f"inv_rf_{ts.index(t)}"):
            sub = [t.rate_text if not t.is_fund else "Fundo"]
            if t.start:
                sub.append(f"aplicado em {t.start:%d/%m/%Y}")
            if t.due:
                sub.append(f"vence em {t.due:%d/%m/%Y}")
            badge = ""
            if "pct_of_cdi" in s and not t.market:
                p = s["pct_of_cdi"]
                badge = visual.badge(f"{pct_br(p, 0)} do CDI até hoje", "ok" if p >= 100 else "info")
            elif t.market and "gain_net" in s:
                badge = visual.badge("Abaixo do aplicado a preço de hoje", "late") if s["gain_net"] < 0 else \
                    visual.badge(f"{pct_br(s.get('pct_of_cdi'), 0)} do CDI a preço de hoje", "info")
            elif fp and fp["gain_gross"] < 0:
                badge = visual.badge("Abaixo do aplicado", "late")
            elif fp and "pct_of_cdi" in fp:
                p = fp["pct_of_cdi"]
                badge = visual.badge(f"{pct_br(p, 0)} do CDI desde a compra", "ok" if p >= 100 else "info")
            elif t.is_fund and t.rate_12m is not None and s.get("cdi_12m"):
                p = 100 * t.rate_12m / s["cdi_12m"]
                badge = visual.badge(f"{pct_br(p, 0)} do CDI em 12 meses", "ok" if p >= 100 else "info")
            st.html(visual.row_html(visual.mark(t.source), t.name, " · ".join(sub), brl(t.net_now),
                                    "líquido hoje", badge_html=badge, badge_below=True))

            facts = []
            pr = per.get(id(t))
            if not whole and pr:
                # CDI do mesmo trecho: se comprou dentro do período, desde a compra
                held_from = max(s_day, (fp["flows"][0].when if fp else t.start) or s_day)
                cdi_t = (100 * (idx.cdi_factor(held_from, p_hi) - 1) if cdi_p is not None and p_hi > held_from
                         else None)
                facts.append((f"No período ({per_txt})", brl(pr.gain),
                              "bruto" + (f" · {pct_br(pr.pct, sign=True)}" if pr.pct is not None else "")
                              + (f" · CDI {pct_br(cdi_t)}" + (f" desde {held_from:%d/%m/%Y}" if held_from > s_day
                                                               else "") if cdi_t is not None else "")
                              + (f" · aplicado no período {brl(pr.inflow)}" if pr.inflow else "")
                              + (" · estimado" if pr.estimated else ""), "in" if pr.gain >= 0 else "out"))
            if fp:
                apps = [f for f in fp["flows"] if f.amount > 0]
                span = (f"{len(apps)} aplicaç{'ões' if len(apps) > 1 else 'ão'} de {apps[0].when:%d/%m/%Y}"
                        + (f" a {apps[-1].when:%d/%m/%Y}" if len(apps) > 1 else ""))
                facts.append(("Saldo", brl(t.gross_now), f"bruto, cota de {t.ref:%d/%m/%Y}"))
                if "cost_open" in fp:  # como a corretora mostra: o custo do que continua no fundo
                    facts.append(("Valor aplicado", brl(fp["cost_open"]),
                                  "o que continua no fundo" if fp["redeemed_gross"] else span))
                    facts.append(("Rendimento", brl(fp["gain_open_gross"]),
                                  f"bruto ({pct_br(fp['gain_open_pct'], sign=True)}) · "
                                  f"líquido {brl(fp['gain_open_net'])}",
                                  "in" if fp["gain_open_gross"] >= 0 else "out"))
                if fp["redeemed_gross"]:
                    sub = f"líquido · bruto {brl(fp['redeemed_gross'])}, IR {brl(fp['ir_paid'])}"
                    if "gain_realized_gross" in fp:
                        sub += f" · desse, {brl(fp['gain_realized_gross'])} era ganho"
                    facts.append(("Já resgatado", brl(fp["redeemed_net"]), sub))
                    facts.append(("Total desde o início", brl(fp["gain_net"]),
                                  f"ganho líquido, com o resgatado · {brl(fp['applied'])} aplicados ({span})",
                                  "in" if fp["gain_net"] >= 0 else "out"))
                elif "cost_open" not in fp:
                    facts.append(("Rendeu até hoje", brl(fp["gain_net"]), "líquido",
                                  "in" if fp["gain_net"] >= 0 else "out"))
                if "annual_pct" in fp:
                    facts.append(("Ao ano", pct_br(fp["annual_pct"]),
                                  "considerando cada aplicação e resgate na sua data"))
                if "cdi_gain" in fp:
                    facts.append(("No CDI, o mesmo dinheiro", brl(fp["cdi_gain"]),
                                  "teria rendido (bruto), aplicado e resgatado nas mesmas datas"))
            if "applied" in s:
                facts.append(("Aplicado", brl(s["applied"]), ""))
                facts.append(("Rendeu até hoje", brl(s["gain_net"]),
                              f"líquido · {pct_br(s['gain_pct'], sign=True)} bruto"
                              + (f" · {pct_br(s['annual_pct'])} a.a." if "annual_pct" in s else ""),
                              "in" if s["gain_net"] >= 0 else "out"))
                if "cdi_period_pct" in s:
                    facts.append(("CDI no mesmo período", pct_br(s["cdi_period_pct"]),
                                  f"o título: {pct_br(s['gain_pct'])} bruto"))
            facts.append(("Se resgatar hoje", brl(t.net_now),
                          f"já sem IR {brl(t.ir_now)}" + (f" e IOF {brl(t.iof_now)}" if t.iof_now else "")
                          if (t.ir_now or t.iof_now) else ("isento de IR" if t.exempt else "sem imposto informado")))
            v = rf.value_at(t, idx, when)
            if v and not v["capped"]:
                facts.append((f"Em {when:%d/%m/%Y}", brl(v["net"]),
                              "líquido, pela taxa contratada (vendendo antes, vale o preço do dia)" if t.market
                              else f"líquido estimado · rende mais {brl(v['net'] - t.net_now)}"))
            end = rf.value_at(t, idx, date(2100, 1, 1))
            if end:
                lbl = f"No início das parcelas ({end['when']:%m/%Y})" if t.pays_from else f"No vencimento ({end['when']:%d/%m/%Y})"
                facts.append((lbl, brl(end["net"]),
                              f"líquido estimado · {brl(end['real'])} em dinheiro de hoje" if end.get("real")
                              else "líquido estimado"))
            if "ahead_pct_of_cdi" in s:
                facts.append(("Daqui às parcelas" if t.pays_from else "Daqui ao vencimento",
                              f"{pct_br(s['ahead_pct_of_cdi'], 0)} do CDI",
                              "rendimento bruto previsto, comparado ao CDI previsto"))
            if t.is_fund and t.rate_12m is not None:
                facts.append(("Rendeu em 12 meses", pct_br(t.rate_12m),
                              f"CDI: {pct_br(s.get('cdi_12m'))}" if s.get("cdi_12m") else ""))
            st.html(visual.facts_html(facts))

            notes = []
            if t.grace and t.due and t.grace >= t.due - timedelta(days=5) and t.due > today and not t.market:
                notes.append("Carência até o vencimento: “se resgatar hoje” é o valor pela taxa contratada. "
                             "Antes do vencimento, só vendendo na corretora, a um preço que pode ser outro.")
            if t.market:
                cn = rf.curve_now(t, idx)
                if cn:
                    diff = t.net_now - cn["net"]
                    notes.append(f"Tesouro: hoje vale {brl(t.net_now)} a preço de mercado; pela taxa contratada "
                                 f"valeria {brl(cn['net'])} ({'+' if diff >= 0 else '−'}{brl(abs(diff))[3:]}). "
                                 "Quem fica até o vencimento recebe a taxa contratada; quem vende antes recebe o "
                                 "preço do dia, que sobe e desce com os juros. Sem a taxa de custódia da B3.")
            if t.pays_from:
                notes.append(f"Paga em parcelas mensais de {t.pays_from:%m/%Y} até {t.due:%m/%Y}: o valor acima é "
                             "o acumulado quando as parcelas começam.")
            if t.index == "CDI" and t.pct == 100 and not t.spread and s.get("pct_of_cdi", 0) > 102:
                notes.append(f"A corretora informa só “100% do CDI”, mas até hoje rendeu {pct_br(s['pct_of_cdi'], 0)} "
                             "do CDI: deve ter um adicional que não veio. A projeção usa 100% (fica por baixo).")
            if t.is_fund and fp:
                notes.append("Fundo: aplicado e resgates vêm do extrato da sua conta na corretora (ela não manda "
                             "o valor aplicado do fundo). Fundo não tem taxa garantida, por isso não há projeção."
                             + (" Com resgate, o valor aplicado do que ficou sai do IR que a corretora calcula hoje "
                                "(a aplicação mais antiga sai primeiro)." if fp["redeemed_gross"] and "cost_open" in fp
                                else "")
                             + (" Não deu para separar o custo do que já saiu (aplicações em faixas de IR "
                                "diferentes): o total desde o início continua certo." if fp["redeemed_gross"]
                                and "cost_open" not in fp else "")
                             + (" Atenção: o extrato pode não ter todas as aplicações (começa perto da primeira "
                                "ou resgatou mais do que aplicou)." if fp["incomplete"] else ""))
            elif t.is_fund and fund_pending:
                notes.append("Falta dizer, no quadro “De qual fundo são estas aplicações?” acima, de qual fundo são "
                             "algumas aplicações do extrato. Depois disso aparecem aqui o aplicado e o rendimento.")
            elif t.is_fund:
                notes.append("Fundo: a corretora não informa o valor aplicado, e não achei as aplicações dele no "
                             "extrato. Fundo não tem taxa garantida, por isso não há projeção.")
            if not t.has_curve and not t.is_fund:
                notes.append("A corretora não informou taxa ou valor aplicado deste título: sem projeção.")
            for n in notes:
                visual.scope(n)


def fund_links_expander() -> None:
    """Aplicações em fundos que o usuário confirmou (para desfazer). Fica no fim da tela: pouco usado."""
    from financas import fundos
    with session() as conn:
        links = fundos.load_links(conn)
    if links:
        with st.expander("Aplicações em fundos que você confirmou"):
            for j, (key, fund) in enumerate(sorted(links.items())):
                inst, bank = key.split(":", 1)
                a, b = st.columns([4, 1], vertical_alignment="center")
                a.html(visual.row_html("", f"{visual.institution_name(inst.lower())} · TED para o banco {bank}",
                                       fund or "não é de nenhum fundo atual"))
                if b.button("Desfazer", key=f"inv_fund_undo_{j}", use_container_width=True):
                    with session() as conn:
                        fundos.save_link(conn, key, None)
                    st.rerun()


def _num_br(v: float, digits: int = 8) -> str:
    """Quantidade ou preço com até `digits` algarismos significativos, sem notação científica (0,0000566)."""
    if v and abs(v) < 1e-3:
        txt = f"{v:.{digits + 6}f}".rstrip("0").rstrip(".")
        lead = len(txt.split(".")[1]) - len(txt.split(".")[1].lstrip("0")) if "." in txt else 0
        txt = f"{v:.{lead + min(digits, 4)}f}".rstrip("0")
        return txt.replace(".", ",")
    return f"{v:,.{digits}g}".replace(",", "X").replace(".", ",").replace("X", ".")


def _fx(v: float) -> str:
    return f"R$ {v:.2f}".replace(".", ",")


def usd(v) -> str:
    """Valor em dólar com centavos: US$ 1.444,44."""
    if v is None:
        return "—"
    return f"US$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _brl_small(v: float) -> str:
    """Preço de moeda barata (PEPE): R$ 0,0000566 em vez de R$ 0,00."""
    return brl(v) if v is None or abs(v) >= 1 else "R$ " + _num_br(v, 3)


def _var_badge(v: float, label: str) -> str:
    kind = "info" if abs(v) < 0.05 else ("ok" if v > 0 else "late")
    return visual.badge(f"{pct_br(v, 1, sign=True)} {label}", kind)


def coin_lots(c: dict, data: dict) -> None:
    """Compra a compra: quanto cada compra que você ainda tem ganhou ou perdeu, olhando só para ela (real e dólar)."""
    from financas import cripto
    a = c["asset"]
    lots = cripto.lots(data["trades"], data["rates"], cripto.usd_lookup(data["closes"]), a, c["qty"])
    if not lots:
        return
    price, fx_now = c.get("price_usd"), c.get("fx_now")
    res = [(lt, lt.result(price, fx_now)) for lt in lots]
    up = sum(1 for _, r in res if (r["gain_usd"] or 0) >= 0 and r["gain_usd"] is not None)
    down = sum(1 for _, r in res if r["gain_usd"] is not None and r["gain_usd"] < 0)

    def gbadge(label, v, pct, fmt):
        if v is None:
            return visual.badge(f"{label}: sem preço", "info")
        sign = "+" if v >= 0 else "−"
        return visual.badge(f"{label} {sign}{fmt(abs(v))}" + (f" ({pct_br(pct, 1, sign=True)})" if pct is not None
                                                                else ""), "ok" if v >= 0 else "late")

    title = f"Compra a compra ({len(lots)}): {up} ganhando, {down} perdendo"
    with st.expander(title, icon=":material/receipt_long:"):
        visual.scope("Cada compra que você ainda tem, olhando só para ela: quanto pagou e quanto vale hoje. As vendas "
                     "saem das compras mais antigas primeiro. Ganhando/perdendo pela cotação em dólar.")
        rows = []
        for lt, r in res:
            when = pd.Timestamp(lt.when)
            sub = [f"{_num_br(lt.left)} {a}"]
            if r["price_paid_usd"]:
                sub.append(f"pagou US$ {_num_br(r['price_paid_usd'], 6)} por {a}")
            if lt.fx:
                sub.append(f"dólar a {_fx(lt.fx)}")
            if lt.share < 0.999:
                sub.append(f"resta {pct_br(100 * lt.share, 0)} desta compra")
            if lt.paid_with not in cripto.STABLES and lt.paid_with != "BRL":
                sub.append(f"paga com {lt.paid_with}")
            part = " (a parte que resta)" if lt.share < 0.999 else ""
            invested = (f"Investido {brl(r['cost_brl'])}" if r["cost_brl"] is not None else "Investido: custo desconhecido") + (
                f" ({usd(r['cost_usd'])})" if r["cost_usd"] is not None else "") + part
            now = ((f"Vale hoje {brl(r['value_brl'])}" if r["value_brl"] is not None else "Vale hoje: sem preço")
                   + (f" ({usd(r['value_usd'])})" if r["value_usd"] is not None else ""))
            rows.append(visual.row_html(
                "", f"{when:%d/%m/%Y} · {invested}", now + " · " + " · ".join(sub),
                brl(r["value_brl"]) if r["value_brl"] is not None else "—",
                usd(r["value_usd"]) if r["value_usd"] is not None else "vale hoje",
                badge_html=gbadge("Em real", r["gain_brl"], r["pct_brl"], brl) + " "
                + gbadge("Em dólar", r["gain_usd"], r["pct_usd"], usd), badge_below=True))
        visual.rows(rows)
        visual.scope("O custo em real usa o dólar que você pagou ao converter reais na Binance (até 2 dias antes da "
                     "compra); sem conversão sua, o dólar do dia. Por isso pode diferir um pouco do preço médio acima.")


def coin_card(c: dict, data: dict, period: tuple | None = None) -> None:
    """Cartão de uma moeda (Binance), no mesmo formato dos títulos: real e dólar lado a lado."""
    from financas import cripto
    a = c["asset"]
    var = cripto.changes(a, c.get("price_usd"), data["closes"], date.fromisoformat(data["snapshot"]))
    with st.container(border=True, key=f"cx_{a}"):
        sub = f"{_num_br(c['qty'])} {a}"
        if c.get("price_usd"):
            sub += f" · US$ {_num_br(c['price_usd'], 6)}"
        badge = ""
        if c.get("gain_brl") is not None and c.get("gain_usd") is not None:
            up_r, up_d = c["gain_brl"] >= 0, c["gain_usd"] >= 0
            txt = {(True, True): "Ganhando em real e em dólar", (False, False): "Perdendo em real e em dólar",
                   (True, False): "Ganhando em real, perdendo em dólar",
                   (False, True): "Perdendo em real, ganhando em dólar"}[(up_r, up_d)]
            badge = visual.badge(txt, "ok" if up_r and up_d else ("late" if not (up_r or up_d) else "soon"))
        if c["moment"]:
            badge += " " + visual.badge(c["moment"]["text"], "ok" if c["moment"]["level"] == "ideal" else "info")
        usd_txt = usd(c["value_usd"]) if c.get("value_usd") else ""
        st.html(visual.row_html(visual.mark(a[:3], "institution"), a, sub, brl(c["value_brl"]),
                                usd_txt or "vale hoje", badge_html=badge, badge_below=True))
        facts = []
        if period:  # (resultado no período, texto das datas)
            pr, txt = period
            if pr:
                facts.append((f"No período ({txt})", brl(pr.gain),
                              (f"{pct_br(pr.pct, 1, sign=True)} · " if pr.pct is not None else "")
                              + (f"em dólar {usd(pr.gain_usd)}" if pr.gain_usd is not None else "")
                              + (f" ({pct_br(pr.pct_usd, 1, sign=True)})" if pr.pct_usd is not None else "")
                              + (f" · comprou {brl(pr.inflow)} no período" if pr.inflow >= 0.01 else ""),
                              "in" if pr.gain >= 0 else "out"))
            else:
                facts.append((f"No período ({txt})", "—", "sem preço histórico desta moeda: sincronize a Binance"))
        if c.get("avg_brl"):
            since = (f"compras desde {date.fromisoformat(c['since']):%d/%m/%Y}" if c.get("since") else "")
            facts += [("Preço médio", _brl_small(c["avg_brl"]), f"US$ {_num_br(c['avg_usd'], 6)}"
                       + (f" · {since}" if since else "")),
                      ("Preço hoje", _brl_small(c["value_brl"] / c["qty"]) if c["qty"] else "—",
                       f"US$ {_num_br(c['price_usd'], 6)}" if c.get("price_usd") else ""),
                      ("Resultado em real", brl(c["gain_brl"]),
                       f"{pct_br(c['gain_pct'], 1, sign=True)} sobre {brl(c['cost_brl'])} pagos"
                       if c.get("gain_pct") is not None else "", "in" if c["gain_brl"] >= 0 else "out")]
            if c.get("gain_usd") is not None:
                facts.append(("Resultado em dólar", usd(c["gain_usd"]),
                              f"{pct_br(c['gain_usd_pct'], 1, sign=True)} sobre {usd(c['cost_usd'])} pagos" if c.get("gain_usd_pct") is not None else "",
                              "in" if c["gain_usd"] >= 0 else "out"))
            if c.get("fx_buy"):
                facts.append(("Dólar médio de compra", _fx(c["fx_buy"]), "quanto o dólar custou nas suas compras"))
            if c.get("fx_now"):
                facts.append(("Dólar hoje", _fx(c["fx_now"]),
                              f"{pct_br(100 * (c['fx_now'] / c['fx_buy'] - 1), 1, sign=True)} desde as compras"
                              if c.get("fx_buy") else "", "in" if c.get("fx_buy") and c["fx_now"] >= c["fx_buy"]
                              else "out" if c.get("fx_buy") else ""))
        if abs(c["realized_brl"]) >= 0.01:
            facts.append(("Já realizado (vendas)", brl(c["realized_brl"]),
                          usd(c["realized_usd"]) + " · desde o início", "in" if c["realized_brl"] >= 0 else "out"))
        for n in (1, 7, 30):
            if n in var:
                facts.append((f"Preço em {n} dia{'s' if n > 1 else ''}", pct_br(var[n], 1, sign=True), "em dólar",
                              "in" if var[n] >= 0 else "out"))
        st.html(visual.facts_html(facts))
        coin_lots(c, data)
        notes = []
        if c["missing_qty"] > max(1e-8, 0.001 * c["qty"]):
            notes.append(f"{_num_br(c['missing_qty'], 6)} {a} do saldo não aparecem no histórico de compras: "
                         "sem custo conhecido, ficam fora do preço médio e do lucro.")
        if c["estimated_qty"] > 0:
            notes.append(f"{_num_br(c['estimated_qty'], 6)} {a} entraram de fora (depósito de cripto): o custo "
                         "usado é o preço do dia da entrada.")
        if c["uncovered"] > 1e-8:
            notes.append(f"Houve venda de {_num_br(c['uncovered'], 6)} {a} sem compra registrada antes (entrou "
                         "por um caminho que a Binance não mostra mais). O lucro realizado dessa parte conta custo "
                         "zero, então pode estar maior do que foi. O preço médio do saldo de hoje não é afetado.")
        for n in notes:
            visual.scope(n)


def crypto_details() -> None:
    """Binance moeda a moeda: aportes em reais, preço médio, lucro, variações e imposto de renda."""
    from financas import cripto, fundos
    from financas import rendafixa as rf

    if not st.session_state.get("_inv_show_crypto", True):  # o filtro do topo da página escondeu a cripto
        return
    with session() as conn:
        data = cripto.load(conn)
    if not data:
        return
    st.subheader("Binance: como está indo")
    today = date.today()
    fl = [fundos.Flow(date.fromisoformat(f["time"][:10]), f["amount"] if f["kind"] == "deposito" else -f["amount"])
          for f in data["fiat"]]
    idx = rf.Indices(_market(min([f.when for f in fl] + [today]).isoformat())) if fl else rf.Indices(None)
    perf = fundos.performance(fl, data["value_now"], data["value_now"], today, idx) if fl else None
    chg = cripto.total_changes(data["history"], today)

    with st.container(border=True, key="cx_total"):
        sub = f"posição de {pd.Timestamp(data['snapshot']):%d/%m/%Y}"
        st.html(visual.row_html(visual.mark("binance"), "Binance", sub, brl(data["value_now"]), "vale hoje",
                                badge_html=_var_badge(chg[1][1], "em 24 h") if 1 in chg and chg[1][1] is not None
                                else "",
                                badge_below=True))
        items = []
        open_coins = [c for c in data["coins"] if c.get("gain_usd") is not None]
        if open_coins:
            # resultado de cada moeda separado, em real e em dólar (sem somar moedas diferentes)
            def res_badge(label, v, pct, fmt):
                return visual.badge(f"{label} {fmt(v)} ({pct_br(pct, 1, sign=True)})" if pct is not None
                                    else f"{label} {fmt(v)}", "ok" if v >= 0 else "late")
            st.html('<p class="pf-eyebrow" style="margin-top:.6rem">Resultado por moeda</p>')
            visual.rows([visual.row_html(
                visual.mark(c["asset"][:3], "institution", small=True), c["asset"], "",
                brl(c["value_brl"]), usd(c.get("value_usd")),
                badge_html=res_badge("Em real", c["gain_brl"], c.get("gain_pct"), brl) + " "
                + res_badge("Em dólar", c["gain_usd"], c.get("gain_usd_pct"), usd), badge_below=True)
                for c in sorted(open_coins, key=lambda c: -c["value_brl"])])
            c_r = sum(c["cost_brl"] for c in open_coins)
            c_d = sum(c["cost_usd"] for c in open_coins)
            items.append(("Vale hoje em dólar", usd(data["value_now_usd"]), "mesma carteira, em US$"))
            if c_d and data["value_now_usd"]:
                fx_buy, fx_now = c_r / c_d, data["value_now"] / data["value_now_usd"]
                items += [("Dólar médio de compra", _fx(fx_buy), "das moedas que você tem hoje"),
                          ("Dólar hoje", _fx(fx_now), f"{pct_br(100 * (fx_now / fx_buy - 1), 1, sign=True)} desde as "
                           "compras", "in" if fx_now >= fx_buy else "out")]
        if perf:
            deps = [f for f in fl if f.amount > 0]
            items += [("Depositado em reais", brl(perf["applied"]),
                       f"{len(deps)} depósitos de {deps[0].when:%m/%Y} a {deps[-1].when:%m/%Y}"),
                      ("Sacado em reais", brl(perf["redeemed_gross"]), "já sem a taxa do saque"),
                      ("Ganho total", brl(perf["gain_gross"]),
                       f"vale hoje + sacado − depositado ({pct_br(perf['gain_pct'], 1, sign=True)})",
                       "in" if perf["gain_gross"] >= 0 else "out")]
            if "annual_pct" in perf:
                items.append(("Ao ano", pct_br(perf["annual_pct"]), "cada depósito e saque na sua data"))
            if "cdi_gain" in perf:
                items.append(("No CDI, o mesmo dinheiro", brl(perf["cdi_gain"]), "teria rendido nas mesmas datas"))
        for n, lbl in ((1, "24 horas"), (7, "7 dias"), (30, "30 dias")):
            if n in chg:
                items.append((f"Variação em {lbl}", brl(chg[n][0]), pct_br(chg[n][1], 1, sign=True),
                              "in" if chg[n][0] >= 0 else "out"))
        st.html(visual.facts_html(items))
        visual.scope("Conta só o dinheiro que entrou e saiu em reais (Pix/TED). Cripto que entrou de fora "
                     "(mineração, outra corretora) não está no “depositado”. Variações pelo total guardado de cada dia.")

    with st.expander("Imposto de renda da cripto (para conferir com o contador)"):
        months = cripto.monthly_sales(data["sales"])
        years = sorted({m["month"][:4] for m in months} | {str(y) for y in data["year_end"]}, reverse=True)
        if not years:
            st.write("Sem vendas registradas.")
        else:
            year = st.selectbox("Ano", years, key="cx_ir_year")
            ym = [m for m in months if m["month"].startswith(year)]
            st.html('<p class="pf-eyebrow" style="margin-top:.5rem">Vendas por mês</p>')
            if ym:
                visual.rows([visual.row_html(
                    "", month_name(m["month"]), f"{m['n']} venda{'s' if m['n'] > 1 else ''} · lucro {brl(m['gain'])}",
                    brl(m["proceeds"]), "vendido",
                    badge_html=visual.badge("Acima de R$ 35 mil", "soon") if m["over"] else "",
                    badge_below=True) for m in ym])
                tot_gain = sum(m["gain"] for m in ym)
                visual.scope(f"{year}: {brl(sum(m['proceeds'] for m in ym))} vendidos, lucro somado {brl(tot_gain)}. "
                             "Trocar uma cripto por outra (ex.: comprar BTC com USDT) conta como venda da que saiu.")
            else:
                st.write(f"Sem vendas em {year}.")
            ye = data["year_end"].get(int(year))
            if ye:
                st.html(f'<p class="pf-eyebrow" style="margin-top:.8rem">Bens e direitos em 31/12/{year} '
                        "(pelo custo de aquisição)</p>")
                visual.rows([visual.row_html("", a, f"{_num_br(q)} {a}", brl(cost), "custo")
                             for a, (q, cost) in sorted(ye.items(), key=lambda kv: -kv[1][1]) if cost >= 1])
            visual.scope("Regras usadas: custo médio ponderado em reais; vendas somadas no mês, com o limite de "
                         "isenção de R$ 35 mil das corretoras nacionais. Se a Binance for tratada como corretora no "
                         "exterior (Lei 14.754/2023), a regra é outra (apuração anual, sem esse limite). O painel só "
                         "mostra as contas a partir do histórico: confirme com um contador. Não é recomendação.")


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _new_release():
    from financas import updates
    return updates.available(__version__)


if os.getenv("FIN_ENV_NAME") != "dev":
    with db_session() as _c:
        _check = settings.get(_c, "update_check") == "1"
    _rel = _new_release() if _check else None
    if _rel:
        st.sidebar.info(f"**Versão {_rel['version']} disponível** (você usa {__version__}). "
                        f"[Ver novidades e como atualizar]({_rel['url']})")

# ------------------------------------------------------------------ Começar
if page == "Começar":
    from financas.ui import guide
    guide.render(lambda name: st.session_state.update(page=name))

# ------------------------------------------------------------------ Visão geral
elif page == "Visão geral":
    st.title("Visão geral")
    today = date.today()
    with session() as conn:
        hold = analytics.latest_holdings(conn)
        loans = analytics.loan_status(conn)
        sched = analytics.loan_schedule_open(conn)
        bank_loans, bank_sched = analytics.bank_loan_status(conn)
        cards = analytics.card_summary(conn)
        hist = analytics.net_worth_history(conn)
        accts = pd.read_sql("SELECT institution, name, type, balance, balance_date, owner FROM accounts", conn)
        bills = pd.read_sql("SELECT provider, ref_month, due_date, paid_date, amount FROM utility_bills "
                            "WHERE due_date >= ? ORDER BY due_date", conn, params=(today.isoformat(),))
        if OWNER:
            accts = accts[accts["owner"].fillna(OWNER_DEFAULT) == OWNER]
            cards = [c for c in cards if (c["owner"] or OWNER_DEFAULT) == OWNER]
    sp, inc = analytics.spending(df), analytics.income(df)
    cur = today.strftime("%Y-%m")
    pal = visual.palette()

    left, right = st.columns([6, 5], gap="medium")

    # ---------- bloco do período: o filtro mora dentro do que ele controla
    with left, st.container(border=True, key="vg_gasto"):
        per = period_bar("vg_periodo", PERIODS[:-1], "Período do gasto")  # sem Personalizado: as datas ficam em Gastos
        if sp.empty:
            visual.hero("Gasto no período", "—")
            st.info("Sem transações ainda. Vá em **Sincronizar**.")
        else:
            win, total, label, note, _, _ = spend_window(sp, per, today)
            visual.hero(label, brl(total), note)
            cats = win.groupby("category")["value"].sum().sort_values(ascending=False)
            cats = cats[cats > 0]
            if not cats.empty:
                st.html('<p class="pf-eyebrow" style="margin-top:.6rem">Para onde foi</p>')
                top, rest = cats.head(6), cats.iloc[6:]
                items = [{"label": c, "value": v, "text": brl(v), "sub": f"{100 * v / total:.0f}%" if total else ""}
                         for c, v in top.items()]
                if not rest.empty:
                    items.append({"label": f"Outras {len(rest)} categorias", "value": float(rest.sum()),
                                  "text": brl(rest.sum()), "sub": f"{100 * rest.sum() / total:.0f}%" if total else "",
                                  "icon": "more_horiz", "kind": "icon"})
                visual.bars(items)
            st.button("Ver os lançamentos em Gastos", icon=":material/arrow_forward:", type="tertiary",
                      on_click=goto_gastos, key="vg_go_gastos")
        visual.scope("O período acima muda só este bloco. O bloco “Hoje” e a agenda mostram a posição atual.")

    # ---------- bloco "Hoje": estado atual, o período não mexe aqui
    with right, st.container(border=True, key="vg_hoje"):
        st.html(f'<p class="pf-eyebrow">Hoje · {today:%d/%m/%Y}</p>')

        def today_row(html: str, target: str, key: str) -> None:
            a_, b_ = st.columns([9, 1], vertical_alignment="center")
            a_.html(html)
            b_.button("", icon=":material/chevron_right:", key=key, type="tertiary", on_click=goto, args=(target,),
                      help=f"Abrir {target}")

        bank = accts[accts["type"] == "BANK"] if not accts.empty else accts
        bank_total = bank["balance"].sum() if not bank.empty else 0
        insts = " · ".join(sorted({visual.institution_name(i) for i in bank["institution"].dropna()})) if not bank.empty else ""
        st.html(visual.row_html(visual.mark("account_balance", "icon"), "Saldo em conta", insts or "sem contas ainda",
                                brl(bank_total)))
        st.html('<hr class="pf-sep">')
        inv_total = hold["value_brl"].sum() if not hold.empty else 0
        inv_src = " · ".join(visual.institution_name(x) for x in sorted(hold["source"].unique())) if not hold.empty else ""
        today_row(visual.row_html(visual.mark("trending_up", "icon"), "Investimentos", inv_src or "sem posições ainda",
                                  brl(inv_total)), "Investimentos", "vg_go_inv")
        st.html('<hr class="pf-sep">')
        open_l = loans[loans["closed"] == 0] if not loans.empty else loans
        rec_total = loans["remaining"].sum() if not loans.empty else 0
        late_total = float(open_l["overdue"].sum()) if not open_l.empty else 0.0
        by_kind = open_l.groupby("kind")["remaining"].sum() if not open_l.empty else {}
        parts = [f"{nome} {brl(by_kind.get(k, 0))}" for k, nome in (("emprestimo", "empréstimos"), ("venda", "vendas"))
                 if by_kind.get(k, 0) > 0]
        today_row(visual.row_html(visual.mark("handshake", "icon"), "A receber", " + ".join(parts) or "nada em aberto",
                                  brl(rec_total),
                                  badge_html=visual.badge(f"{brl(late_total)} em atraso", "late") if late_total > 0.005 else "",
                                  badge_below=True),
                  "Empréstimos e vendas", "vg_go_rec")
        with session() as conn:
            cash = dinheiro.balance(conn)
        if cash["total"]:
            st.html('<hr class="pf-sep">')
            today_row(visual.row_html(visual.mark("payments", "icon"), "Dinheiro em mãos",
                                      cash_sources(cash), brl(cash["total"])), "Gastos", "vg_go_cash")
        if CHECKS_ON:
            with session() as conn:
                chq = cheques.summary(conn)
            if chq["n_held"]:
                st.html('<hr class="pf-sep">')
                today_row(visual.row_html(visual.mark("money_bag", "icon"), "Guardado em cheque",
                                          _plural(chq["n_held"], "cheque sem uso", "cheques sem uso"), brl(chq["held"])),
                          "Cheques", "vg_go_chq")
        for i, c in enumerate(cards):
            st.html('<hr class="pf-sep">')
            used_pct = (f"{100 * c['used'] / c['limit']:.0f}% do limite usado" if c["limit"] and c["used"] is not None
                        else "")
            today_row(visual.row_html(visual.mark("credit_card", "icon"), "Fatura do cartão",
                                      " · ".join(x for x in ("aberta, estimada", visual.institution_name(c["institution"]), used_pct) if x),
                                      brl(c["open_bill_estimate"])), "Cartão", f"vg_go_card{i}")
        debt = bank_loans["remaining"].sum() if not bank_loans.empty else 0
        if debt > 0.005:
            st.html('<hr class="pf-sep">')
            today_row(visual.row_html(visual.mark("account_balance_wallet", "icon"), "Dívida com banco",
                                      "falta pagar", brl(debt)), "Empréstimos e vendas", "vg_go_debt")

    # ---------- pendências: só o que pede uma ação do dono, com atalho para o lugar de resolver
    since60 = (today - timedelta(days=60)).isoformat()
    with session() as conn:
        pix_q = analytics.loan_pix_queue(conn, today)
        unpaid = conn.execute("SELECT COUNT(*) FROM utility_bills WHERE due_date < ? AND due_date >= ? "
                              "AND (paid_date IS NULL OR paid_date = '')", (today.isoformat(), since60)).fetchone()[0]
        last_sync = conn.execute("SELECT MAX(at) FROM sync_log WHERE ok = 1").fetchone()[0]
    unsorted = sp[(sp["date"] >= pd.Timestamp(since60)) & sp["category"].isin(UNSORTED)] if not sp.empty else sp
    revisar = len(list((config.BILLS_DIR / "revisar").glob("*.pdf"))) if (config.BILLS_DIR / "revisar").exists() else 0
    pend = []  # (ícone, título, detalhe, função de clique, argumentos)
    if CASH["total"] or CASH["short"]:
        pend.append(("local_atm", "Gasto em dinheiro sem dinheiro para cobrir" if CASH["short"] else
                     f"Falta dar saída a {brl(CASH['total'])} em dinheiro", cash_sources(CASH) or "Confira em Gastos.",
                     goto_cash, ()))
    if CHECKS_ON:
        with session() as conn:
            chq = cheques.summary(conn)
        if chq["n_bounced"]:
            pend.append(("undo", f"{_plural(chq['n_bounced'], 'cheque devolvido', 'cheques devolvidos')} em aberto",
                         f"{brl(chq['bounced'])} a cobrar de quem passou ou emitiu.", goto_checks, ()))
        if chq["to_link"]:
            pend.append(("link", f"{_plural(len(chq['to_link']), 'depósito de cheque', 'depósitos de cheque')} a ligar ao extrato",
                         "Enquanto não liga, o crédito do banco pode contar como entrada de novo.", goto_checks, ()))
        if chq["due"]:
            pend.append(("event_busy", f"{_plural(len(chq['due']), 'cheque guardado com prazo perto ou vencido', 'cheques guardados com prazo perto ou vencido')}",
                         "Deposite ou passe antes do prazo de apresentação.", goto_checks, ()))
    if pix_q:
        pend.append(("help", f"{_plural(len(pix_q), 'Pix pode', 'Pix podem')} ser pagamento de quem deve a você",
                     "Confirme ou ignore em Empréstimos e vendas.", goto, ("Empréstimos e vendas",)))
    if len(unsorted):
        pend.append(("label", f"{_plural(len(unsorted), 'gasto sem categoria definida', 'gastos sem categoria definida')}",
                     f"Dos últimos 60 dias, em “Outros” ou “Pix enviado”: {brl(unsorted['value'].sum())}.",
                     goto_unsorted, ()))
    if unpaid:
        pend.append(("receipt_long", f"{_plural(unpaid, 'conta de consumo vencida', 'contas de consumo vencidas')} "
                     "sem pagamento registrado", "Pode já estar paga: o painel só sabe quando a data de pagamento é lançada.",
                     goto, ("Contas de consumo",)))
    if revisar:
        pend.append(("upload_file", f"{_plural(revisar, 'PDF de conta aguardando', 'PDFs de conta aguardando')} revisão",
                     "O painel não conseguiu ler sozinho.", goto, ("Contas de consumo",)))
    last_sync = local_time(last_sync)
    if last_sync:
        age = (today - last_sync.date()).days
        if age >= 3:
            pend.append(("sync_problem", f"Dados de {age} dias atrás",
                         f"Última sincronização que deu certo: {last_sync:%d/%m/%Y}.",
                         goto, ("Sincronizar",)))
    st.subheader(f"Pendências ({len(pend)})" if pend else "Pendências")
    if not pend:
        visual.scope("Nada pendente: sem Pix a conferir, gastos sem categoria, contas sem pagamento registrado ou dados "
                     "desatualizados.")
    else:
        with st.container(border=True, key="vg_pend"):
            for i, (ico, title_, sub_, fn, args_) in enumerate(pend):
                if i:
                    st.html('<hr class="pf-sep">')
                a_, b_ = st.columns([12, 1], vertical_alignment="center")
                a_.html(visual.row_html(visual.mark(ico, "icon"), title_, sub_))
                b_.button("", icon=":material/chevron_right:", key=f"vg_pd_{i}", type="tertiary", on_click=fn,
                          args=args_, help="Abrir o lugar de resolver")

    # ---------- agenda: o que vence e o que entra, com o aviso e a ação na própria linha
    st.subheader("Agenda: a receber e a pagar")
    horizon = today + timedelta(days=45)
    kind_of = dict(zip(loans["id"], loans["kind"])) if not loans.empty else {}
    item_of = dict(zip(loans["id"], loans["item"])) if not loans.empty else {}
    agenda = []
    for r in sched.itertuples():
        due = date.fromisoformat(r.due_date)
        if due <= horizon:
            venda = kind_of.get(r.loan_id) == "venda"
            agenda.append({"due": due, "dir": "in", "id": int(r.loan_id), "person": r.person, "amount": float(r.remaining),
                           "what": f"venda: {item_of.get(r.loan_id) or 'sem descrição'}" if venda else "parcela de empréstimo",
                           "mark": visual.mark("sell" if venda else "handshake", "icon")})
    for r in bank_sched.itertuples():
        due = date.fromisoformat(r.due_date)
        if due <= horizon:
            agenda.append({"due": due, "dir": "out", "id": int(r.bank_loan_id), "person": r.bank, "amount": float(r.remaining),
                           "what": "parcela de dívida com banco", "mark": visual.mark("account_balance", "icon")})
    for r in bills.itertuples():
        due = date.fromisoformat(r.due_date)
        if due <= horizon:
            paid = bool(r.paid_date) and str(r.paid_date) <= today.isoformat()
            agenda.append({"due": due, "dir": "bill", "id": None, "person": PROVIDER_NAMES.get(r.provider, r.provider.title()),
                           "amount": float(r.amount or 0), "what": f"conta de {month_name(r.ref_month).lower()}", "paid": paid,
                           "mark": visual.mark("water_drop" if r.provider == "cesama" else "bolt", "icon")})
    agenda.sort(key=lambda x: x["due"])

    def when_badge(it: dict) -> str:
        return visual.due_badge(it["due"], today, paid=bool(it.get("paid")))

    if not agenda:
        st.caption("Nada a receber ou a pagar nos próximos 45 dias.")
    else:
        late_n = sum(1 for it in agenda if it["due"] < today and not it.get("paid"))
        visual.scope(("" if not late_n else ("1 item em atraso. " if late_n == 1 else f"{late_n} itens em atraso. ")) +
                     f"Mostra o que está atrasado e o que vence até {horizon:%d/%m/%Y}. "
                     "Os botões só registram o que já aconteceu: o painel não paga nem transfere.")
        with st.container(border=True, key="vg_agenda"):
            for i, it in enumerate(agenda[:10]):
                if i:
                    st.html('<hr class="pf-sep">')
                a_, b_ = st.columns([6, 1.6], vertical_alignment="center")
                sign = "+ " if it["dir"] == "in" else ""
                a_.html(visual.row_html(it["mark"], it["person"], f"{it['due']:%d/%m/%Y} · {it['what']}",
                                        sign + brl(it["amount"]), "a receber" if it["dir"] == "in" else "a pagar",
                                        badge_html=when_badge(it), value_class="in" if it["dir"] == "in" else ""))
                if it["dir"] == "in":
                    if b_.button("Dar baixa", key=f"vg_ag_{i}", disabled=VIEW is not None, use_container_width=True):
                        receive_dialog(it)
                elif it["dir"] == "out":
                    if b_.button("Registrar", key=f"vg_ag_{i}", disabled=VIEW is not None, use_container_width=True,
                                 help="Registrar que esta parcela já foi paga"):
                        pay_dialog(it)
            if len(agenda) > 10:
                st.caption(f"Mais {len(agenda) - 10} item(ns) em Empréstimos e vendas.")

    # ---------- tendências
    left, right = st.columns(2, gap="large")
    with left:
        st.subheader("Entradas e saídas por mês")
        if not sp.empty:
            flow = pd.DataFrame({"Entradas": inc.groupby("month")["amount"].sum(),
                                 "Saídas": sp.groupby("month")["value"].sum()}).fillna(0).tail(12)
            flow = flow.reset_index(names="month").melt("month", var_name="Tipo", value_name="Valor")
            flow["txt"] = flow["Valor"].map(brl)
            fig = px.bar(flow, x="month", y="Valor", color="Tipo", barmode="group", custom_data=["txt"],
                         color_discrete_map={"Entradas": C_IN, "Saídas": C_OUT}, labels={"month": "", "Valor": ""})
            fig.update_traces(hovertemplate="%{customdata[0]}<extra>%{fullData.name}</extra>")
            st.plotly_chart(style(fig, 300), use_container_width=True)
            st.caption("Últimos 12 meses. O mês atual vai só até hoje.")
        else:
            st.info("Sem transações ainda. Vá em **Sincronizar**.")
    with right:
        st.subheader("Investimentos ao longo do tempo")
        if not hist.empty:
            piv = hist.pivot_table(index="snapshot", columns="source", values="value", aggfunc="sum").ffill().fillna(0)
            piv = piv.rename(columns=visual.institution_name)
            piv = piv.reset_index().melt("snapshot", var_name="Fonte", value_name="Valor")
            piv["txt"] = piv["Valor"].map(brl)
            srcs = sorted(piv["Fonte"].unique())
            fig = px.area(piv, x="snapshot", y="Valor", color="Fonte", custom_data=["txt"],
                          color_discrete_map={s_: SERIES[i] for i, s_ in enumerate(srcs)},
                          labels={"snapshot": "", "Valor": ""})
            fig.update_traces(hovertemplate="%{customdata[0]}<extra>%{fullData.name}</extra>", line_width=2)
            st.plotly_chart(style(fig, 300, month_axis=False), use_container_width=True)
            st.caption("Valor de cada retrato das posições, por instituição.")
        else:
            st.info("Sem histórico de investimentos ainda.")

# ------------------------------------------------------------------ Gastos
elif page == "Gastos":
    st.title("Gastos")
    today = date.today()
    cash_pending = bool(CASH["total"] or CASH["short"])
    if cash_pending:  # só ocupa o topo enquanto há o que resolver
        st.session_state.pop("din_quiet", None)
        cash_panel()
    else:
        show_cash_message()
    sp = analytics.spending(df)
    if sp.empty:
        st.info("Sem transações ainda. Vá em **Sincronizar**.")
        if not cash_pending:
            cash_quiet()
        st.stop()
    months = sorted(sp["month"].unique())

    def pick_cats(cats: list[str]) -> None:
        """Clique numa linha do ranking: filtra os lançamentos por ela (clicar de novo desfaz)."""
        st.session_state["gs_cats"] = [] if st.session_state.get("gs_cats") == cats else cats

    left, right = st.columns(2, gap="medium")

    # ---------- bloco do período: total em destaque e o mês a mês
    with left, st.container(border=True, key="gs_resumo"):
        per = period_bar("gs_periodo")
        custom = custom_dates("gs_custom", sp["date"].min().date(), today) if per == "Personalizado" else None
        win, total, label, note, sel_months, n_months = spend_window(sp, per, today, custom)
        visual.hero(label, brl(total), note)
        by_month = sp.groupby("month")["value"].sum()
        first = min([months[-12:][0]] + sel_months[:1])
        mm = by_month[by_month.index >= first].reset_index()
        mm["txt"] = mm["value"].map(brl)
        fig = px.bar(mm, x="month", y="value", custom_data=["txt"], labels={"month": "", "value": ""})
        fig.update_traces(marker_color=[C_OUT if m in sel_months else OTHER for m in mm["month"]],
                          hovertemplate="%{customdata[0]}<extra></extra>")
        style(fig, 230)
        # gráfico pequeno: um rótulo a cada dois meses (o último sempre aparece); o ano entra quando muda
        mlist, ticks, last_year = list(mm["month"]), [], None
        for i, m in enumerate(mlist):
            if len(mlist) > 6 and (len(mlist) - 1 - i) % 2:
                ticks.append("")
                continue
            ticks.append(MES_ABR[int(m[5:]) - 1] + (f"<br>’{m[2:4]}" if m[:4] != last_year else ""))
            last_year = m[:4]
        fig.update_xaxes(ticktext=ticks)
        st.plotly_chart(fig, use_container_width=True, key="gs_mes_a_mes")
        visual.scope("Cada barra é o gasto de um mês; em destaque, o período escolhido. O mês atual vai só até hoje. "
                     "O período muda o total, o ranking e os lançamentos desta tela.")

    # ---------- ranking: cada linha leva aos lançamentos que a explicam
    cats_total = win.groupby("category")["value"].sum().sort_values(ascending=False)
    cats_total = cats_total[cats_total.abs() > 0.005]
    cat_options = sorted(win["category"].unique())
    chosen_cats = [c for c in st.session_state.get("gs_cats", []) if c in cat_options]
    st.session_state["gs_cats"] = chosen_cats
    with right, st.container(border=True, key="gs_rank"):
        st.html('<p class="pf-eyebrow">Para onde foi</p>')
        if cats_total.empty:
            st.caption("Sem gastos neste período.")
        else:
            top = float(cats_total.abs().max())
            for i, (c, v) in enumerate(cats_total.items()):
                a_, b_ = st.columns([9, 1], vertical_alignment="center")
                a_.html(visual.bar_row_html(c, v, top, brl(v), f"{100 * v / total:.0f}%" if total else "",
                                            selected=c in chosen_cats))
                b_.button("", icon=":material/chevron_right:", key=f"gs_go_{i}", type="tertiary", on_click=pick_cats,
                          args=([c],), help=f"Ver os lançamentos de {c}")
            visual.scope("A seta de cada linha filtra os lançamentos abaixo por aquela categoria.")

    if len(sel_months) > 1:
        with st.expander("Composição mês a mês, por categoria", icon=":material/stacked_bar_chart:"):
            folded, cmap = fold_categories(win, "category", "value")
            agg = folded.groupby(["month", "category"], as_index=False)["value"].sum()
            agg["mes_txt"] = agg["month"].map(month_name)
            agg["valor_txt"] = agg["value"].map(brl)
            fig = px.bar(agg, x="month", y="value", color="category", color_discrete_map=cmap,
                         category_orders={"category": list(cmap)}, labels={"month": "", "value": "", "category": ""},
                         custom_data=["mes_txt", "valor_txt"])
            fig.update_traces(hovertemplate="%{customdata[0]}<br>%{customdata[1]}<extra>%{fullData.name}</extra>")
            st.plotly_chart(style(fig, 360), use_container_width=True, key="gasto_mensal_cat")
    with st.expander("Ranking com produtos e média por mês (para conferir)", icon=":material/table_rows:"):
        rlabel = win["category"] + win["product"].map(lambda p: "" if pd.isna(p) or not p else f" › {p}")
        rank = win.groupby(rlabel)["value"].agg(["sum", "count"]).sort_values("sum", ascending=False)
        rank["média/mês"] = rank["sum"] / n_months
        visual.table(rank.rename(columns={"sum": "total", "count": "lançamentos"}).reset_index()
                     .rename(columns={"index": "categoria", "category": "categoria"})
                     .style.format({"total": brl, "média/mês": brl}), use_container_width=True)

    # ---------- lançamentos: os filtros moram dentro do bloco que eles controlam
    st.subheader("Lançamentos")
    with st.container(border=True, key="gs_lanc"):
        f1, f2 = st.columns([3, 2])
        cats = f1.multiselect("Categorias", cat_options, key="gs_cats", placeholder="Todas as categorias")
        q = f2.text_input("Buscar descrição, contraparte ou comentário", key="gs_busca")
        show = win if not cats else win[win["category"].isin(cats)]
        if q:
            show = show[(show["description"].fillna("") + " " + show["counterparty"].fillna("") + " "
                     + show["comment"].fillna(""))
                        .str.contains(q, case=False, regex=False)]
        visual.scope(f"{len(show)} lançamento{'s' if len(show) != 1 else ''} · total {brl(show['value'].sum())} · "
                     + label.replace("Gasto ", "", 1)
                     + ("" if not cats else " · " + ", ".join(cats)))
        ordered = show.fillna({"counterparty": "", "description": ""}).sort_values("date", ascending=False)
        if msg := st.session_state.pop("fix_msg", None):
            st.success(msg)
        visual.scope("A seta de cada linha abre o detalhe do lançamento, onde dá para corrigir a categoria.")
        ledger_rows(ordered, "value", "gs", refund_green=True)
        with st.expander("Ver como tabela (uma coluna por campo)", icon=":material/table_rows:"):
            visual.table(ordered.assign(institution=[paid_with(r) for r in ordered.itertuples()])[
                ["date", "description", "counterparty", "category", "product", "tag", "value", "institution",
                 "installment_number", "total_installments", "comment"]].rename(columns={"tag": "subdivisão",
                                                                              "product": "produto",
                                                                              "comment": "comentário",
                                                                              "category": "categoria",
                                                                              "institution": "pago com"})
                .style.format({"value": brl, "date": lambda d: d.strftime("%d/%m/%Y"),
                               "installment_number": lambda v: "" if pd.isna(v) else str(int(v)),
                               "total_installments": lambda v: "" if pd.isna(v) else str(int(v))}, na_rep=""),
                use_container_width=True, hide_index=True)
        st.caption("Valores negativos são reembolsos (ex.: amigos devolvendo a parte deles) e abatem o gasto.")

    # ---------- recorrentes e subdivisões: não dependem do período
    st.subheader("Recorrentes detectados")
    visual.scope("Pix e cobranças que se repetem quase todo mês com valor parecido. Considera todo o histórico: "
                 "o período escolhido não muda esta lista.")
    rec = analytics.recurring(df)
    visual.listing(rec.rename(columns={"key": "descrição", "category": "categoria", "monthly": "valor/mês",
                                     "hits": "meses", "last": "último"})
                 .style.format({"valor/mês": brl, "último": lambda m: f"{MES_ABR[int(str(m)[5:7]) - 1]}/{str(m)[:4]}"
                                if re.fullmatch(r"\d{4}-\d{2}", str(m)) else m}),
                 title="{descrição}", value="{valor/mês}", value_sub="por mês", sub=["{categoria}", "{meses} meses", "último em {último}"], icon=("category", "{categoria}"), table="os recorrentes", use_container_width=True, hide_index=True)

    with session() as conn:
        tagged = analytics.transactions(conn)
    if not tagged.empty:  # do saque conta só o que ainda não teve saída: o resto conta nos gastos feitos com ele
        tagged["amount"] = tagged["amount"].where(tagged["cash_left"].isna(), -tagged["cash_left"])
        tagged = tagged[tagged["tag"].notna() & (tagged["amount"].abs() > 0.004)]
    if not tagged.empty:
        st.subheader("Por subdivisão")
        visual.scope("Custo líquido (gastos − reembolsos) de cada subdivisão, em todo o histórico.")
        agg = tagged.groupby("tag").agg(custo=("amount", lambda x: -x.sum()), lançamentos=("amount", "size"),
                                        início=("date", "min"), fim=("date", "max"),
                                        categorias=("category", lambda x: ", ".join(sorted(set(x))))).reset_index()
        visual.listing(agg.rename(columns={"tag": "subdivisão"}).sort_values("início", ascending=False)
                     .style.format({"custo": brl, "início": lambda d: d.strftime("%d/%m/%Y"),
                                    "fim": lambda d: d.strftime("%d/%m/%Y")}), title="{subdivisão}", value="{custo}", sub=["{lançamentos} lançamentos", "de {início} a {fim}", "{categorias}"], icon=("icon", "sell"), table="as subdivisões", use_container_width=True, hide_index=True)

    # ---------- correções: cadastro separado da consulta
    st.subheader("Corrigir e organizar")
    visual.scope("Use os filtros de Lançamentos, acima, para achar o lançamento. Suas correções sempre vencem as "
                 "regras padrão.")
    if msg := st.session_state.pop("fix_msg", None):
        st.success(msg)
    pick = show.sort_values("date", ascending=False).head(300)

    def txt(v) -> str:
        return "" if v is None or pd.isna(v) else str(v)

    labels = {" · ".join(x for x in (f"{r.date:%d/%m/%Y}", txt(r.description), txt(r.counterparty), brl(r.value),
                                     f"[{r.category}]") if x): r for r in pick.itertuples()}
    with st.expander("Corrigir a categoria de um lançamento", icon=":material/edit:"):
        if pick.empty:
            st.info("Nenhum lançamento no filtro atual.")
        else:
            # fora do form para que o nome sugerido acompanhe o lançamento escolhido
            chosen = labels[st.selectbox("Lançamento", list(labels))]
            with session() as conn:
                if chosen.category in (UNASSIGNED, OLD_WITHDRAWAL):  # nome só de tela: gravado, o lançamento é um Saque
                    chosen = chosen._replace(category=WITHDRAWAL)
                all_cat_options = correcoes.allowed_categories(conn, chosen.id, all_categories(conn))
                tag_options = all_tags(conn)
                cat_names = category_names(conn, chosen.id, all_cat_options)
            req = None
            with st.form("fix_category"):
                new_cat = st.selectbox("Categoria certa", all_cat_options,
                                       index=all_cat_options.index(chosen.category)
                                       if chosen.category in all_cat_options else 0, format_func=cat_names.get)
                scope = st.radio("Aplicar em", ["Só este lançamento", "Sempre que aparecer este nome"], horizontal=True)
                name = st.text_input("Nome que identifica (para 'sempre')",
                                     rule_name(chosen), key=f"rule_name_{chosen.id}",
                                     help="Pode encurtar: 'MARIA SILVA' pega todo Pix com esse nome. Acentos e "
                                          "maiúsculas não importam.")
                t1, t2 = st.columns(2)
                cur_tag = txt(chosen.tag)
                tag_pick = t1.selectbox("Subdivisão (opcional)", ["— nenhuma —"] + tag_options,
                                        index=(tag_options.index(cur_tag) + 1) if cur_tag in tag_options else 0,
                                        key=f"tag_pick_{chosen.id}")
                tag_new = t2.text_input("…ou criar nova subdivisão", key=f"tag_new_{chosen.id}",
                                        placeholder="ex.: Viagem Rio 2027")
                if st.form_submit_button("Salvar correção"):
                    tag = tag_new.strip() or (None if tag_pick == "— nenhuma —" else tag_pick)
                    if (new_cat == analytics.LOAN_CATEGORY and new_cat != chosen.category
                            and getattr(chosen, "amount", -1) < 0):
                        loan_redirect(chosen, scope != "Só este lançamento")
                        st.rerun()
                    req = fix_request(chosen, new_cat, scope, name, tag)
            if req:  # fora do form: o diálogo tem botões
                fix_confirm_dialog(req)

    corrections_history()

    st.button("Criar ou desativar categorias", icon=":material/label:", on_click=goto, args=("Configurações",),
              key="gs_go_cats", help="Abre Configurações, na parte Categorias.")
    st.button("Dizer qual produto foi uma compra", icon=":material/shopping_bag:", on_click=goto, args=("Produtos",),
              help="Os produtos agora têm tela própria: total, parcelas, forma de pagamento e local de cada compra.")
    with session() as conn:  # vínculos por "loja + valor" que sobraram: os das compras parceladas emprestadas
        plinks = pd.DataFrame() if not produtos.ready(conn) else pd.read_sql("SELECT l.id, l.product, COALESCE(l.pattern, 'lançamento único') AS loja, l.amount, "
                             "(SELECT COUNT(*) FROM transactions t WHERE t.product_link_id = l.id) AS lançamentos "
                             "FROM product_links l WHERE l.purchase_key IS NULL ORDER BY l.id", conn)
    if not plinks.empty:
        with st.expander(f"Vínculos de empréstimo ({len(plinks)})", icon=":material/link:"):
            visual.listing(plinks.drop(columns="id").rename(columns={"product": "vínculo", "amount": "valor"})
                         .style.format({"valor": lambda v: "" if pd.isna(v) else brl(v)}),
                         title="{vínculo}", value="{valor}", sub=["{loja}", "{lançamentos} lançamentos"], icon=("icon", "link"), use_container_width=True, hide_index=True)
            with st.form("delete_product_link"):
                opts = {f"{r.product} · {r.loja}": r.id for r in plinks.itertuples()}
                rmp = st.selectbox("Apagar vínculo", ["—"] + list(opts))
                if st.form_submit_button("Apagar") and rmp != "—":
                    with session() as conn:
                        delete_product_link(conn, opts[rmp])
                    st.session_state["fix_msg"] = f"Vínculo **{rmp}** apagado; lançamentos voltaram à categoria das regras."
                    st.rerun()

    with session() as conn:
        mine = pd.read_sql("SELECT pattern, category, created_at FROM user_rules ORDER BY created_at DESC", conn)
    mine["created_at"] = [f"{t:%d/%m/%Y %H:%M}" if (t := local_time(v)) else str(v or "") for v in mine["created_at"]]
    if not mine.empty:
        with st.expander(f"Minhas regras ({len(mine)})", icon=":material/rule:"):
            visual.listing(mine.rename(columns={"pattern": "nome", "category": "categoria", "created_at": "criada em"}),
                         title="{nome}", sub=["{categoria}", "criada em {criada em}"], icon=("category", "{categoria}"), use_container_width=True, hide_index=True)
            # em form: escolher a regra não recarrega a página (senão o expander fecha e esconde o botão)
            with st.form("delete_rule"):
                rm = st.selectbox("Apagar regra", ["—"] + mine["pattern"].tolist())
                if st.form_submit_button("Apagar") and rm != "—":
                    with session() as conn:
                        delete_rule(conn, rm)
                    st.session_state["fix_msg"] = f"Regra **{rm}** apagada; lançamentos voltaram às regras padrão."
                    st.rerun()

    if not cash_pending:
        cash_quiet()

# ------------------------------------------------------------------ Produtos
elif page == "Produtos":
    st.title("Produtos")
    today = date.today()
    ss = st.session_state
    with session() as conn:
        P = produtos.purchases(conn, today)
    if msg := ss.pop("pr_msg", None):
        st.success(msg, icon=":material/check_circle:")
    visual.scope("Cada compra numa linha só, com todas as parcelas: quanto custou, como foi paga, onde e o que "
                 "ainda falta. Cancelada e estornada continua aqui, mas não conta como gasto.")

    years = sorted({int(d.year) for d in P["bought"]} | {today.year}, reverse=True)
    left, right = st.columns(2, gap="medium")
    with left, st.container(border=True, key="pr_resumo"):
        yr = st.segmented_control("Ano da compra", [str(y) for y in years] + ["Todos"], default=str(today.year),
                                  key="pr_ano", label_visibility="collapsed") or str(today.year)
        sel = P if yr == "Todos" else P[P["bought"].dt.year == int(yr)]
        ok = sel[~sel["cancelled"].astype(bool)]
        visual.hero("Comprei " + ("em todo o histórico" if yr == "Todos" else f"em {yr}"), brl(ok["total"].sum()),
                    f"{len(ok)} compra{'s' if len(ok) != 1 else ''} · valor cheio de cada compra, mesmo parcelada")
        facts = []
        if yr != "Todos":
            start = df["date"].min() if not df.empty else None
            facts.append((f"Paguei em {yr}", brl(produtos.paid_in_year(P, int(yr), today)),
                          "parcelas que caíram no ano, inclusive de compras antigas"
                          + (f" · o app só tem dados desde {start:%d/%m/%Y}" if start is not None
                             and start.year == int(yr) and (start.month, start.day) != (1, 1) else "")))
        live = P[~P["cancelled"].astype(bool)]
        facts.append(("Ainda falta pagar", brl(live["remaining"].sum()), "parcelas futuras de todas as compras"))
        canc = sel[sel["cancelled"].astype(bool)]
        if not canc.empty:
            facts.append(("Canceladas", brl(canc["total"].sum()), f"{len(canc)} compra{'s' if len(canc) > 1 else ''}"
                          " · fora dos gastos"))
        st.html(visual.facts_html(facts))
    with right, st.container(border=True, key="pr_canal"):
        st.html('<p class="pf-eyebrow">Onde comprei</p>')
        by = ok.groupby(ok["channel"].fillna("Sem local"))["total"].agg(["sum", "size"]).sort_values(
            "sum", ascending=False)
        if by.empty:
            st.caption("Nenhuma compra neste período.")
        else:
            visual.rows([visual.row_html(visual.mark(CHANNEL_ICONS.get(c, "label"), "icon"), c,
                                         f"{int(v['size'])} compra{'s' if v['size'] != 1 else ''}", brl(v["sum"]))
                         for c, v in by.iterrows()])

    st.subheader("Compras")
    with st.container(border=True, key="pr_lista"):
        f1, f2, f3 = st.columns([2, 2, 1], vertical_alignment="bottom")
        chans = f1.multiselect("Tipo de local", produtos.CHANNELS, key="pr_chan", placeholder="Todos os locais")
        q = f2.text_input("Buscar produto ou loja", key="pr_q")
        aberto = f3.toggle("A pagar", key="pr_aberto")
        show = sel
        if chans:
            show = show[show["channel"].isin(chans)]
        if q:
            show = show[(show["product"].fillna("") + " " + show["store"].fillna(""))
                        .str.contains(q, case=False, regex=False)]
        if aberto:
            show = show[(show["remaining"] > 0.005) & ~show["cancelled"].astype(bool)]
        if show.empty:
            st.html('<div class="ft-empty">Nenhuma compra com produto neste filtro. Use “Dizer qual produto foi uma '
                    'compra”, abaixo.</div>')
        for i, r in enumerate(show.itertuples()):
            a_, b_ = st.columns([12, 1], vertical_alignment="center")
            a_.html(visual.row_html(visual.mark(CHANNEL_ICONS.get(r.channel, "shopping_bag"), "icon"), r.product,
                                    purchase_sub(r), brl(r.total),
                                    f"{r.installments}x de {brl(r.parcel)}" if r.installments > 1 else "à vista",
                                    badge_html=visual.badge("Cancelada", "late") if r.cancelled else "",
                                    badge_below=True))
            if b_.button("", icon=":material/chevron_right:", key=f"pr_go_{i}", type="tertiary",
                         help="Ver as parcelas, editar ou desvincular"):
                purchase_dialog(int(r.link_id))
        visual.scope("Total = valor cheio da compra (todas as parcelas). A seta abre as parcelas de cada uma.")

    st.subheader("Dizer qual produto foi uma compra")
    with st.container(border=True, key="pr_cad"):
        out = df[df["amount"] < 0].copy()
        if not out.empty:
            out["value"] = -out["amount"]
            out = out[~out["category"].isin(non_spending()) | out["product"].notna()
                      | out["category"].eq(produtos.cz.CANCELLED_CATEGORY)]
            # uma linha por compra: a parcela mais recente que já caiu (ou a primeira, se todas são futuras)
            out["pkey"] = [purchase_key(r.id, r.account_id, r.description, r.amount, r.total_installments, r.raw)
                           for r in out.itertuples()]
            out["_fut"] = out["date"] > pd.Timestamp(today)
            out = out.sort_values(["_fut", "date"], ascending=[True, False]).drop_duplicates("pkey")
            out = out.sort_values("date", ascending=False)
        product_form(out)

    tails = df.loc[(df["account_type"] == "CREDIT") & (df["card_tail"] != "")] if not df.empty else df
    if not tails.empty:
        with st.expander("Apelidos dos cartões", icon=":material/credit_card:"):
            st.caption("O Inter cria um cartão virtual por loja, então o final muda de uma compra para outra. Dê um "
                       "nome a cada final para reconhecer (ex.: “físico”, “virtual Mercado Livre”).")
            use = tails.groupby("card_tail").agg(n=("id", "size"), last=("date", "max")).sort_values("last",
                                                                                                  ascending=False)
            with st.form("card_names"):
                vals = {t: st.text_input(f"Final {t} · {int(u.n)} lançamentos · último em {u.last:%d/%m/%Y}",
                                         CARD_NAMES.get(t, ""), key=f"cn_{t}") for t, u in use.iterrows()}
                if st.form_submit_button("Salvar apelidos", disabled=VIEW is not None):
                    with session() as conn:
                        for t, v in vals.items():
                            produtos.set_card_name(conn, t, v)
                    ss["pr_msg"] = "Apelidos dos cartões salvos."
                    st.rerun()

# ------------------------------------------------------------------ Entradas
elif page == "Entradas":
    st.title("Entradas")
    today = date.today()
    cash_in_panel()
    inc = analytics.income(df)
    if inc.empty:
        st.info("Nenhuma entrada registrada ainda.")
        st.stop()
    months = sorted(inc["month"].unique())

    def pick_inc_cats(cats: list[str]) -> None:
        """Clique numa linha de "De onde veio": filtra os lançamentos por ela (clicar de novo desfaz)."""
        st.session_state["inc_cats"] = [] if st.session_state.get("inc_cats") == cats else cats

    left, right = st.columns(2, gap="medium")

    # ---------- bloco do período: os mesmos filtros de Gastos
    with left, st.container(border=True, key="en_resumo"):
        per = period_bar("inc_periodo")
        custom = custom_dates("inc_custom", inc["date"].min().date(), today) if per == "Personalizado" else None
        win, total_in, label, note, sel_months, n_months = spend_window(inc, per, today, custom, col="amount",
                                                                       noun="Entradas", more_is_good=True)
        visual.hero(label, brl(total_in), note)
        by_month = inc.groupby("month")["amount"].sum()
        first = min([months[-12:][0]] + sel_months[:1])
        mm = by_month[by_month.index >= first].reset_index()
        mm["txt"] = mm["amount"].map(brl)
        fig = px.bar(mm, x="month", y="amount", custom_data=["txt"], labels={"month": "", "amount": ""})
        fig.update_traces(marker_color=[C_IN if m in sel_months else OTHER for m in mm["month"]],
                          hovertemplate="%{customdata[0]}<extra></extra>")
        style(fig, 230)
        mlist, ticks, last_year = list(mm["month"]), [], None
        for i, m in enumerate(mlist):
            if len(mlist) > 6 and (len(mlist) - 1 - i) % 2:
                ticks.append("")
                continue
            ticks.append(MES_ABR[int(m[5:]) - 1] + (f"<br>’{m[2:4]}" if m[:4] != last_year else ""))
            last_year = m[:4]
        fig.update_xaxes(ticktext=ticks)
        st.plotly_chart(fig, use_container_width=True, key="en_mes_a_mes")
        visual.scope("Cada barra é o que entrou num mês; em destaque, o período escolhido. O mês atual vai só até "
                     "hoje. Só conta salário, mesada, vendas e outras entradas (não transferência entre suas contas, "
                     "resgates nem estornos). O período muda tudo nesta tela, menos “Vendas a receber”.")

    # ---------- de onde veio: cada linha filtra os lançamentos
    by_cat = win.groupby("category")["amount"].agg(["sum", "count"]).sort_values("sum", ascending=False)
    by_cat = by_cat[by_cat["sum"].abs() > 0.005]
    cat_options = sorted(win["category"].unique())
    chosen_cats = [c for c in st.session_state.get("inc_cats", []) if c in cat_options]
    st.session_state["inc_cats"] = chosen_cats
    with right, st.container(border=True, key="en_rank"):
        st.html('<p class="pf-eyebrow">De onde veio</p>')
        if by_cat.empty:
            st.caption("Sem entradas neste período.")
        else:
            top = float(by_cat["sum"].abs().max())
            for i, (c, v) in enumerate(by_cat["sum"].items()):
                a_, b_ = st.columns([9, 1], vertical_alignment="center")
                a_.html(visual.bar_row_html(c, v, top, brl(v), f"{100 * v / total_in:.0f}%" if total_in else "",
                                            selected=c in chosen_cats))
                b_.button("", icon=":material/chevron_right:", key=f"en_go_{i}", type="tertiary",
                          on_click=pick_inc_cats, args=([c],), help=f"Ver os lançamentos de {c}")
            visual.scope("A seta de cada linha filtra os lançamentos abaixo por aquele tipo de entrada.")

    if len(sel_months) > 1:
        with st.expander("Composição mês a mês, por tipo", icon=":material/stacked_bar_chart:"):
            folded, cmap = fold_categories(win, "category", "amount")
            agg = folded.groupby(["month", "category"], as_index=False)["amount"].sum()
            agg["mes_txt"] = agg["month"].map(month_name)
            agg["valor_txt"] = agg["amount"].map(brl)
            fig = px.bar(agg, x="month", y="amount", color="category", color_discrete_map=cmap,
                         category_orders={"category": list(cmap)}, labels={"month": "", "amount": "", "category": ""},
                         custom_data=["mes_txt", "valor_txt"])
            fig.update_traces(hovertemplate="%{customdata[0]}<br>%{customdata[1]}<extra>%{fullData.name}</extra>")
            st.plotly_chart(style(fig, 340), use_container_width=True, key="en_mensal_cat")
    with st.expander("Por tipo de entrada, com média por mês (para conferir)", icon=":material/table_rows:"):
        by_cat["média/mês"] = by_cat["sum"] / n_months
        visual.table(by_cat.rename(columns={"sum": "total", "count": "lançamentos"}).reset_index()
                     .rename(columns={"category": "tipo"}).style.format({"total": brl, "média/mês": brl}),
                     use_container_width=True, hide_index=True)

    # ---------- lançamentos: os filtros moram dentro do bloco que eles controlam
    st.subheader("Lançamentos")
    with st.container(border=True, key="en_lanc"):
        f1, f2 = st.columns([3, 2])
        cats = f1.multiselect("Tipos", cat_options, key="inc_cats", placeholder="Todos os tipos")
        q = f2.text_input("Buscar descrição, quem enviou ou comentário", key="inc_q")
        show = win if not cats else win[win["category"].isin(cats)]
        if q:
            show = show[(show["description"].fillna("") + " " + show["counterparty"].fillna("") + " "
                         + show["comment"].fillna("")).str.contains(q, case=False, regex=False)]
        visual.scope(f"{len(show)} lançamento{'s' if len(show) != 1 else ''} · total {brl(show['amount'].sum())} · "
                     + label.replace("Entradas ", "", 1)
                     + ("" if not cats else " · " + ", ".join(cats)))
        ordered = show.fillna({"counterparty": "", "description": ""}).sort_values("date", ascending=False)
        if msg := st.session_state.pop("fix_msg", None):
            st.success(msg)
        visual.scope("A seta de cada linha abre o detalhe do lançamento, onde dá para corrigir a categoria e "
                     "escrever um comentário.")
        ledger_rows(ordered, "amount", "en")
    with st.expander("Ver como tabela (uma coluna por campo)", icon=":material/table_rows:"):
        visual.table(ordered.assign(institution=[paid_with(r) for r in ordered.itertuples()])[
                         ["date", "description", "counterparty", "category", "amount", "institution", "comment"]]
                     .rename(columns={"date": "data", "description": "descrição", "counterparty": "quem enviou",
                                      "category": "tipo", "amount": "valor", "institution": "entrou por",
                                      "comment": "comentário"})
                     .style.format({"valor": brl, "data": lambda d: d.strftime("%d/%m/%Y")}, na_rep=""),
                     use_container_width=True, hide_index=True)

    # ---- vendas parceladas (ligadas ao módulo Empréstimos e vendas)
    with session() as conn:
        sales_sum, sales_up = analytics.sales_overview(conn)
    st.subheader("Vendas a receber")
    visual.scope("Posição de hoje: não muda com o período escolhido acima.")
    if sales_sum.empty:
        st.caption("Nenhuma venda parcelada ainda. Transforme uma entrada recorrente em venda logo abaixo.")
    else:
        m1, m2 = st.columns(2)
        m1.metric("Falta receber de vendas", brl(sales_sum["falta_receber"].sum()))
        m2.metric("Parcelas por vir", len(sales_up))
        visual.listing(sales_sum.assign(recebidas=lambda d: d["recebidas"].astype(str) + "/" + d["parcelas"].astype(str))
                     [["produto", "comprador", "recebidas", "faltam", "parcela", "falta_receber", "proxima", "ultima"]]
                     .rename(columns={"recebidas": "parcelas recebidas", "parcela": "valor da parcela",
                                      "falta_receber": "falta receber", "proxima": "próxima", "ultima": "termina em"})
                     .style.format({"valor da parcela": brl, "falta receber": brl,
                                    "próxima": lambda d: "" if pd.isna(d) else d.strftime("%d/%m/%Y"),
                                    "termina em": lambda d: d.strftime("%m/%Y")}),
                     title="{produto}", value="{falta receber}", value_sub="faltam {faltam}", sub=["{comprador}", "{parcelas recebidas} recebidas", "parcela de {valor da parcela}", "próxima em {próxima}", "termina em {termina em}"], icon=("icon", "sell"), table="as vendas", use_container_width=True, hide_index=True)
        st.button("Dar baixa ou ver o detalhe em Empréstimos e vendas", icon=":material/arrow_forward:", type="tertiary",
                  on_click=goto, args=("Empréstimos e vendas",), key="en_go_vendas")
        with st.expander(f"Datas das próximas parcelas ({len(sales_up)})", icon=":material/event:"):
            visual.listing(sales_up.drop(columns="id").rename(columns={"valor": "valor a receber"})
                         .style.format({"valor a receber": brl, "vencimento": lambda d: d.strftime("%d/%m/%Y"),
                                        "atrasada": lambda v: "sim" if v else ""}),
                         title="{produto}", value="{valor a receber}", icon=("icon", "event"), badge=lambda row: visual.badge("Atrasada", "late") if row.get("atrasada") else "", use_container_width=True, hide_index=True)

    st.subheader("Cadastrar e ajustar")
    if msg := st.session_state.pop("inc_msg", None):
        st.success(msg)
    with st.expander("Transformar uma entrada recorrente em venda parcelada", icon=":material/sell:"):
        st.caption("Para uma entrada que se repete (ex.: alguém pagando um produto seu em parcelas). Cria a venda em "
                   "**Empréstimos e vendas**, dá baixa nos Pix já recebidos desse nome com o mesmo valor e deixa as "
                   "parcelas restantes como a receber, com data.")
        pickable = show[(show["category"] != "Venda recebida") & ~show["account_id"].isin(OWN_ACCOUNTS)].sort_values("date", ascending=False).head(300)
        if pickable.empty:
            st.info("Nenhuma entrada disponível no filtro atual.")
        else:
            sel_lab = {f"{r.date:%d/%m/%Y} · {r.description} · {brl(r.amount)}": r for r in pickable.itertuples()}
            tx = sel_lab[st.selectbox("Entrada", list(sel_lab), key="isv_pick")]
            who = analytics.income_person({"counterparty": tx.counterparty, "description": tx.description})
            same = inc[(inc["amount"].round(2) == round(tx.amount, 2)) & (inc["category"] != "Venda recebida")
                       & (inc["description"].fillna("") + " " + inc["counterparty"].fillna(""))
                       .map(analytics._norm).str.contains(analytics._norm(who), regex=False)].sort_values("date")
            k = tx.id
            a, b = st.columns(2)
            isv_item = a.text_input("O que foi vendido", key=f"isv_item_{k}", placeholder="ex.: Projetor LG HU70LA")
            st.session_state.setdefault(f"isv_person_{k}", who or None)
            with b:
                isv_who = person_picker("Comprador", f"isv_person_{k}")
            a, b, c = st.columns(3)
            isv_n = a.number_input("Nº total de parcelas", min_value=1, step=1, value=10, key=f"isv_n_{k}")
            isv_amt = b.number_input("Valor da parcela (R$)", min_value=0.0, step=10.0, value=float(tx.amount), key=f"isv_amt_{k}")
            isv_first = c.date_input("1º vencimento", value=(same["date"].iloc[0] if len(same) else tx.date).date(), key=f"isv_first_{k}",
                                     help="Padrão: a data do Pix mais antigo com esse nome e valor.", format="DD/MM/YYYY")
            isv_pix = st.text_input("Nome no Pix (para baixar as próximas parcelas sozinho)", who, key=f"isv_pix_{k}")
            end = (pd.Timestamp(isv_first) + pd.DateOffset(months=int(isv_n) - 1)).date()
            got = same[same["date"].dt.date >= isv_first]
            st.info(f"{len(got)} Pix igual(is) já recebido(s) serão baixados · faltam **{max(0, int(isv_n) - len(got))}** "
                    f"parcela(s) de **{brl(isv_amt)}** · última em **{end:%m/%Y}** · total da venda {brl(isv_amt * isv_n)}.".replace("$", "\\$"))
            if st.button("Criar venda", type="primary", key=f"isv_save_{k}",
                         disabled=not isv_item.strip() or not isv_who or isv_amt <= 0 or VIEW is not None):
                with session() as conn:
                    _, isv_person = save_person(conn, isv_who)
                    _, n_paid = analytics.register_sale_from_income(conn, tx.id, isv_item, int(isv_n), isv_amt, isv_first,
                                                                    isv_person, isv_pix.strip())
                st.session_state["inc_msg"] = (f"Venda **{isv_item.strip()}** criada: {n_paid} parcela(s) já baixada(s), "
                                               f"termina em {end:%m/%Y}. Veja em Empréstimos e vendas.")
                st.rerun()

# ------------------------------------------------------------------ Cheques
elif page == "Cheques":
    checks_page()

# ------------------------------------------------------------------ Pessoas
elif page == "Pessoas":
    st.title("Pessoas")
    visual.scope("Uma ficha só para cada pessoa, usada em entradas e gastos em dinheiro, cheques, vendas e empréstimos.")
    if msg := st.session_state.pop("ps_msg", None):
        (st.success if msg[1] else st.error)(msg[0])
    with st.container(border=True, key="ps_new"):
        k = f"ps_name_{st.session_state.get('ps_n', 0)}"
        who = person_picker("Cadastrar pessoa", k)
        if who and who["id"] and not who["rename"]:
            visual.scope(f"{who['name']} já está na ficha.")
        elif st.button("Completar o nome" if who and who["rename"] else "Salvar na ficha", type="primary", key="ps_add",
                       icon=":material/person_add:", disabled=not who or VIEW is not None):
            try:
                with session() as conn:
                    _, name = save_person(conn, who)
                st.session_state["ps_msg"] = (f"{name} está na ficha.", True)
                st.session_state["ps_n"] = st.session_state.get("ps_n", 0) + 1
            except pessoas.Invalid as e:
                st.session_state["ps_msg"] = (str(e), False)
            st.rerun()
    with session() as conn:
        listed = [(p, pessoas.usage(conn, p["id"])) for p in pessoas.everyone(conn)]
    if not listed:
        st.info("Ninguém cadastrado ainda.")
    else:
        with st.container(border=True, key="ps_list"):
            for i, (p, u) in enumerate(listed):
                if i:
                    st.html('<hr class="pf-sep">')
                sub_ = " · ".join(x for x in (
                    f"recebi {brl(u['received'])} em dinheiro" if u["received"] else "",
                    f"paguei {brl(u['paid'])} em dinheiro" if u["paid"] else "",
                    f"recebi {brl(u['check_in'])} em cheque" if u["check_in"] else "",
                    f"paguei {brl(u['check_out'])} com cheque" if u["check_out"] else "",
                    _plural(u["loans"], "empréstimo ou venda", "empréstimos e vendas") if u["loans"] else "") if x)
                a_, b_ = st.columns([12, 1], vertical_alignment="center")
                a_.html(visual.row_html(visual.mark("person", "icon"), p["name"], sub_ or "ainda sem movimento"))
                if b_.button("", icon=":material/chevron_right:", key=f"ps_go_{p['id']}", type="tertiary",
                             help="Abrir a ficha"):
                    person_sheet(p["id"])

# ------------------------------------------------------------------ Cartão
elif page == "Cartão":
    st.title("Cartão")
    with session() as conn:
        cards = analytics.card_summary(conn)
    if OWNER:
        cards = [c for c in cards if (c["owner"] or OWNER_DEFAULT) == OWNER]
    if not cards:
        st.info("Nenhum cartão conectado.")
        st.stop()
    for ci, card in enumerate(cards):
        st.subheader(f"{visual.institution_name(card['institution'])} · {card['name']}"
                     + (f" · {card['owner']}" if card["owner"] else ""))
        with st.container(border=True, key=f"ct_resumo_{ci}"):
            h_, d_ = st.columns([3, 2], gap="medium")
            with h_:
                visual.hero("Fatura aberta (estimativa)", brl(card["open_bill_estimate"]),
                            "Usado menos as parcelas dos próximos meses. A fatura real só fecha no vencimento.")
                if card.get("last_due"):
                    visual.scope(f"Última fatura registrada: vencimento em {date.fromisoformat(card['last_due'][:10]):%d/%m/%Y}. "
                                 "A data da próxima não vem do banco.")
            with d_:
                if card["limit"]:
                    frac = min(1.0, (card["used"] or 0) / card["limit"])
                    visual.progress(frac, f"{(card['used'] or 0) / card['limit']:.0%} do limite comprometido")
                visual.rows([visual.row_html("", "Limite", "", brl(card["limit"])),
                             visual.row_html("", "Usado", "inclui as parcelas futuras", brl(card["used"])),
                             visual.row_html("", "Parcelas futuras", "já contratadas", brl(card["future_installments"])),
                             visual.row_html("", "Disponível", "", brl(card["available"]))])
        left, right = st.columns(2)
        with left:
            st.markdown("**Parcelas já contratadas por mês**")
            if not card["ahead"].empty:
                fig = px.bar(card["ahead"].assign(txt=card["ahead"]["value"].map(brl)), x="month", y="value",
                             custom_data=["txt"], labels={"month": "", "value": ""})
                fig.update_traces(marker_color=C_OUT, hovertemplate="%{customdata[0]}<extra></extra>")
                st.plotly_chart(style(fig, 280), use_container_width=True)
            else:
                st.caption("Nenhuma parcela futura.")
        with right:
            st.markdown("**Faturas fechadas (últimos 12 meses, por vencimento)**")
            if not card["bills"].empty:
                fig = px.bar(card["bills"].assign(txt=card["bills"]["total"].map(brl)), x="due_date", y="total",
                             custom_data=["txt"], labels={"due_date": "", "total": ""})
                fig.update_traces(marker_color=OTHER, hovertemplate="vencimento %{x|%d/%m/%Y}<br>%{customdata[0]}<extra></extra>")
                st.plotly_chart(style(fig, 280, month_axis=False), use_container_width=True)
        oi = card["open_installments"]
        if not oi.empty:
            st.markdown("**Compras parceladas em aberto**")
            visual.listing(oi.sort_values("to_pay", ascending=False)[
                ["date", "description", "installment_number", "total_installments", "value", "remaining", "to_pay"]]
                .rename(columns={"date": "última parcela", "description": "compra", "installment_number": "parcela",
                                 "total_installments": "de", "value": "valor parcela", "remaining": "faltam",
                                 "to_pay": "a pagar"})
                .style.format({"valor parcela": brl, "a pagar": brl, "última parcela": lambda d: d.strftime("%d/%m/%Y"),
                               "parcela": "{:.0f}", "de": "{:.0f}"}), title="{compra}", value="{a pagar}", value_sub="faltam {faltam}", sub=["parcela {parcela} de {de}", "{valor parcela} por mês", "última cobrada em {última parcela}"], icon=("icon", "credit_card"), table="as compras parceladas", use_container_width=True, hide_index=True)

# ------------------------------------------------------------------ Previsão
elif page == "Previsão":
    st.title("Previsão")
    with st.container(border=True, key="pv_resumo"):
        h_, f_ = st.columns([3, 2], gap="medium")
        with f_:
            n = st.slider("Meses à frente", 3, 12, 6)
            visual.scope("Muda o gráfico e a tabela. O número ao lado é sempre o do próximo mês.")
        with session() as conn:
            fc = analytics.forecast(conn, n)
        with h_:
            if fc.empty:
                visual.hero("Sobra prevista", "—")
            else:
                f0 = fc.iloc[0]
                visual.hero(f"Sobra prevista em {month_name(f0['month']).lower()} (estimativa)", brl(f0["Saldo previsto"]),
                            f"entradas previstas {brl(f0['Salário'] + f0['Benefícios (Flash)'] + f0['A receber (empréstimos)'])}"
                            f" − saídas previstas {brl(f0['Saídas previstas'])}")
                visual.scope("É uma estimativa pelo histórico: pode não se confirmar. Veja abaixo como cada parte é "
                             "calculada.")
    visual.notes("Como a previsão é calculada", [
        "**Salário**: mediana dos últimos 3 meses fechados.",
        "**Recorrentes**: Pix e assinaturas detectados.",
        "**Cemig/Cesama**: mesmo mês do ano anterior (ou média de 3 meses).",
        "**Parcelas**: compras parceladas já feitas.",
        "**Variáveis**: mediana do resto dos gastos.",
        "**A receber**: parcelas combinadas dos empréstimos.",
        "**Benefícios (Flash)**: rendas fora do banco, cadastradas abaixo.",
        "A mesada não entra (visão conservadora).",
    ], expanded=False)
    out_cols = ["Recorrentes", "Cemig + Cesama", "Parcelas cartão", "Empréstimo (banco)", "Variáveis (média)"]
    long = fc.melt("month", value_vars=out_cols, var_name="Componente", value_name="Valor")
    fig = px.bar(long, x="month", y="Valor", color="Componente",
                 color_discrete_map={c: SERIES[j] for c, j in zip(out_cols, (0, 1, 3, 4, 6))}, labels={"month": "", "Valor": ""})
    fig.add_scatter(x=fc["month"], y=fc["Salário"] + fc["Benefícios (Flash)"] + fc["A receber (empréstimos)"], mode="lines+markers",
                    name="Entradas previstas", line=dict(color=C_IN, width=2), marker=dict(size=8))
    st.plotly_chart(style(fig, 380), use_container_width=True)
    money = [c for c in fc.columns if c != "month"]
    visual.listing(fc.assign(month=fc["month"].map(month_name)).rename(columns={"month": "mês"})
                 .style.format({c: brl for c in money}), title="{mês}", value="{Saldo previsto}", value_sub="sobra prevista", icon=("icon", "calendar_month"), table="a previsão", use_container_width=True, hide_index=True)

    st.subheader("Rendas fora do banco")
    st.caption("Valores fixos que o Open Finance não enxerga (ex.: benefícios no Flash). Entram só na previsão; "
               "o histórico mostra apenas o que de fato caiu na conta.")
    with session() as conn:
        oi = pd.read_sql("SELECT id, name, amount, day, category, active, note FROM other_income ORDER BY day", conn)
    if not oi.empty:
        visual.listing(oi.drop(columns="id").rename(columns={"name": "nome", "amount": "valor/mês", "day": "dia",
                                                           "category": "categoria", "active": "ativa", "note": "obs"})
                     .style.format({"valor/mês": brl}), title="{nome}", value="{valor/mês}", value_sub="por mês", sub=["dia {dia}", "{categoria}", "{obs}"], icon=("icon", "payments"), badge=lambda row: visual.badge("Entra na previsão", "ok") if row.get("ativa") in ("1", "True") else visual.badge("Desativada", "info"), table="as rendas", use_container_width=True, hide_index=True)
    with st.expander("Cadastrar ou atualizar uma renda", icon=":material/add_circle:"), st.form("other_income"):
        a, b, c = st.columns([3, 2, 1])
        name = a.text_input("Nome (igual a um existente = atualiza)")
        amt = b.number_input("Valor mensal (R$)", min_value=0.0, step=10.0)
        day = c.number_input("Dia", min_value=1, max_value=31, value=1)
        active = st.checkbox("Ativa (entra na previsão)", value=True)
        note = st.text_input("Observação")
        if st.form_submit_button("Salvar renda") and name:
            with session() as conn:
                conn.execute("INSERT INTO other_income(name, amount, day, active, note) VALUES (?,?,?,?,?) "
                             "ON CONFLICT(name) DO UPDATE SET amount=excluded.amount, day=excluded.day, "
                             "active=excluded.active, note=excluded.note", (name, amt, int(day), int(active), note))
            st.rerun()

# ------------------------------------------------------------------ Contas de consumo
elif page == "Contas de consumo":
    st.title("Contas de consumo")
    with session() as conn:
        energia = {p: analytics.utility_bills(conn, p) for p in ENERGY_PROVIDERS}
        ces = analytics.utility_bills(conn, "cesama")
    energia = {p: d for p, d in energia.items() if not d.empty} or {"cemig": energia["cemig"]}
    cem = next(iter(energia.values()))
    if cem.empty and ces.empty:
        st.info("Nenhuma conta ainda. Envie o PDF abaixo ou lance manualmente.")
    esc = lambda txt: txt.replace("$", "\\$")  # noqa: E731  (evita o Streamlit ler R$ como fórmula)
    pct = lambda v: "—" if pd.isna(v) else f"{v:+.0f}%"  # noqa: E731
    fmt = lambda f, suf="": (lambda v: "—" if pd.isna(v) else format(v, f).replace(".", ",") + suf)  # noqa: E731  (conta sem detalhe não quebra a tabela)

    def last_bill_hero(bills: pd.DataFrame, nome: str, key: str) -> None:
        """Conta mais recente como número dominante da aba, com vencimento e estado."""
        r = bills.iloc[-1]
        due = date.fromisoformat(r["due_date"][:10]) if isinstance(r["due_date"], str) and r["due_date"] else None
        paid = isinstance(r["paid_date"], str) and bool(r["paid_date"]) and r["paid_date"][:10] <= date.today().isoformat()
        note = []
        if due:
            state = (visual.badge("Paga", "ok") if paid else visual.due_badge(due, date.today()) if due >= date.today()
                     else visual.badge("Pagamento não registrado", "info"))
            note.append(f"vencimento {due:%d/%m/%Y} {state}")
        if pd.notna(r.get("amount_var")):
            note.append(f"{r['amount_var']:+.0f}% em relação à conta anterior")
        with st.container(border=True, key=key):
            visual.hero(f"Conta de {month_name(r['ref_month']).lower()} · {nome}", brl(r["amount"]), " · ".join(note))

    tab_e, tab_a = st.tabs([f":material/bolt: Energia ({', '.join(PROVIDER_NAMES[p] for p in energia)})", ":material/water_drop: Água (Cesama)"])

    with tab_e:
        if len(energia) > 1:  # mais de uma distribuidora com contas (ex.: mudança de cidade)
            prov_e = st.radio("Distribuidora", list(energia), format_func=PROVIDER_NAMES.get, horizontal=True)
            cem = energia[prov_e]
        if not cem.empty:
            dist = PROVIDER_NAMES[cem["provider"].iloc[0]]
            last12 = cem.tail(12)
            last_bill_hero(cem, dist, "cc_energia")
            st.html('<p class="pf-eyebrow">Últimos 12 meses</p>')
            c1, c2, c3, c4, c5 = st.columns(5)
            c1.metric("Gasto em 12 meses", brl(last12["amount"].sum()), f"média {brl(last12['amount'].mean())}/mês",
                      delta_color="off")
            c2.metric("Consumo em 12 meses", f"{last12['consumption'].sum():,.0f} kWh".replace(",", "."),
                      f"média {last12['consumption'].mean():.0f} kWh/mês", delta_color="off")
            c3.metric("kWh puro (sem impostos)", brl(last12["energy_untaxed"].sum() / last12["consumption"].sum()),
                      f"tarifa da {dist}", delta_color="off")
            c4.metric("kWh cheio (tudo incluído)", brl(last12["amount"].sum() / last12["consumption"].sum()),
                      "impostos + iluminação + taxas", delta_color="off")
            c5.metric("Impostos", f"{100 * last12['taxes_total'].sum() / last12['amount'].sum():.1f}% da conta".replace(".", ","),
                      f"iluminação pública: {100 * last12['public_lighting'].sum() / last12['amount'].sum():.1f}%".replace(".", ","),
                      delta_color="off")

            st.subheader("Para onde vai o dinheiro da conta")
            comp = cem.assign(**{"Energia (tarifa)": cem["energy_untaxed"], "ICMS": cem["icms"],
                                 "PIS + COFINS": cem["pis"].fillna(0) + cem["cofins"].fillna(0),
                                 "Iluminação pública": cem["public_lighting"], "Multas, juros e créditos": cem["other_fees"]})
            # arredondamento da tarifa: a diferença vai para a energia, para a pilha fechar com o total
            comp["Energia (tarifa)"] += comp["amount"] - comp[["Energia (tarifa)", "ICMS", "PIS + COFINS",
                                                                "Iluminação pública", "Multas, juros e créditos"]].sum(axis=1)
            long = comp.melt(id_vars="ref_month", value_vars=["Energia (tarifa)", "ICMS", "PIS + COFINS",
                                                              "Iluminação pública", "Multas, juros e créditos"],
                             var_name="Parte", value_name="R$")
            st.plotly_chart(style(px.bar(long, x="ref_month", y="R$", color="Parte", color_discrete_sequence=SERIES,
                                         labels={"ref_month": "", "R$": ""})), use_container_width=True)

            a, b = st.columns(2)
            a.subheader("Preço do kWh")
            pr = cem.melt(id_vars="ref_month", value_vars=["tariff_untaxed", "price_taxed", "price_full"],
                          var_name="Preço", value_name="R$/kWh")
            pr["Preço"] = pr["Preço"].map({"tariff_untaxed": "Puro (sem impostos)", "price_taxed": "Com impostos",
                                           "price_full": "Cheio (tudo incluído)"})
            fig = px.line(pr, x="ref_month", y="R$/kWh", color="Preço", markers=True, color_discrete_sequence=SERIES,
                          labels={"ref_month": ""})
            a.plotly_chart(style(fig, 300), use_container_width=True)
            a.caption("A iluminação pública é cobrada por faixa de consumo: abaixo de ~100 kWh ela cai para R\\$ 6–7, por isso o "
                      "preço cheio fica menor nesses meses.")
            b.subheader("Consumo (kWh)")
            fig = px.bar(cem.assign(flag=cem["flag"].fillna("Não informada")), x="ref_month", y="consumption", color="flag", labels={"ref_month": "", "consumption": "kWh",
                         "flag": "Bandeira"}, category_orders={"ref_month": cem["ref_month"].tolist()},
                         color_discrete_map={"Verde": SERIES[2], "Amarela": SERIES[3], "Vermelha": SERIES[7],
                                                                  "Vermelha Patamar 1": SERIES[7],
                                                                  "Vermelha Patamar 2": "#a01c1c"},
                         hover_data={"daily": ":.1f", "days": True})
            b.plotly_chart(style(fig, 300).update_yaxes(tickprefix=""), use_container_width=True)

            st.subheader("Mês a mês")
            t = cem.iloc[::-1]
            visual.listing(pd.DataFrame({
                "Mês": t["ref_month"].map(month_name), "Total": t["amount"].map(brl), "vs mês ant.": t["amount_var"].map(pct),
                "kWh": t["consumption"].round().astype("Int64"), "kWh vs ant.": t["cons_var"].map(pct),
                "kWh/dia": t["daily"].map(fmt(".1f")), "Puro R$/kWh": t["tariff_untaxed"].map(fmt(".4f")),
                "Cheio R$/kWh": t["price_full"].map(fmt(".2f")), "ICMS": t["icms"].map(brl),
                "PIS+COFINS": (t["pis"].fillna(0) + t["cofins"].fillna(0)).map(brl),
                "Impostos %": t["taxes_pct"].map(fmt(".1f", "%")), "Iluminação": t["public_lighting"].map(brl),
                "Iluminação %": t["lighting_pct"].map(fmt(".1f", "%")), "Bandeira": t["flag"],
                "Multas/créditos": t["other_fees"].map(lambda v: brl(v) if v else ""),
                "Vencimento": t["due_date"]}), title="{Mês}", value="{Total}", value_sub="{vs mês ant.} vs mês anterior", sub=["{kWh} kWh", "consumo {kWh vs ant.} vs mês anterior", "{kWh/dia} kWh por dia", "R$ {Cheio R$/kWh} por kWh, com tudo", "impostos {Impostos %}", "iluminação {Iluminação}", "bandeira {Bandeira}", "multas/créditos {Multas/créditos}", "vence em {Vencimento}"], icon=("icon", "bolt"), table="a energia mês a mês", use_container_width=True, hide_index=True)

            with st.expander("Detalhe de uma fatura", icon=":material/receipt_long:"):
                mes = st.selectbox("Mês", t["ref_month"].tolist(), key="cemig_mes")
                row = cem[cem["ref_month"] == mes].iloc[0]
                det = json.loads(row["details"]) if isinstance(row["details"], str) else {}
                st.markdown(esc(f"**{det.get('tariff_class') or ''} · {det.get('supply') or ''}** · leitura {det.get('read_prev')} → "
                         f"{det.get('read_curr')} ({row['days']} dias) · próxima leitura {det.get('read_next')} · "
                         f"emitida em {row['issue_date']}"))
                st.markdown(esc(f"ICMS {det.get('icms_rate')}% sobre {brl(det.get('icms_base'))} = {brl(row['icms'])} · "
                         f"PIS {det.get('pis_rate')}% = {brl(row['pis'])} · COFINS {det.get('cofins_rate')}% = "
                         f"{brl(row['cofins'])}"))
                if row["flag_value"]:
                    st.markdown(esc(f"Bandeira {row['flag']}: {brl(row['flag_value'])} (já incluída no valor da energia)"))
                for it in det.get("other_items", []):
                    st.markdown(esc(f"{it['item']}: {brl(it['valor'])}"))
                if row["file"]:
                    st.caption(f"Arquivo: {row['file']}")

    with tab_a:
        if not ces.empty:
            last12 = ces.tail(12)
            last_bill_hero(ces, "Cesama", "cc_agua")
            st.html('<p class="pf-eyebrow">Últimos 12 meses</p>')
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Gasto em 12 meses", brl(last12["amount"].sum()), f"média {brl(last12['amount'].mean())}/mês",
                      delta_color="off")
            c2.metric("Consumo em 12 meses", f"{last12['consumption'].sum():.0f} m³",
                      f"média {last12['consumption'].mean():.1f} m³/mês".replace(".", ","), delta_color="off")
            c3.metric("Preço cheio do m³", brl(last12["amount"].sum() / last12["consumption"].sum()),
                      "tudo incluído", delta_color="off")
            fundo = last12.dropna(subset=["other_fees"])
            c4.metric("Impostos", "não destacados", f"fundo municipal: {100 * fundo['other_fees'].sum() / fundo['amount'].sum():.1f}% "
                      "da conta" if not fundo.empty else "envie o PDF para ver água, esgoto e fundo", delta_color="off")
            a, b = st.columns(2)
            a.subheader("Valor (R$)")
            a.plotly_chart(style(px.bar(ces, x="ref_month", y="amount", color_discrete_sequence=[SERIES[0]],
                                        labels={"ref_month": "", "amount": "Valor"}), 300), use_container_width=True)
            b.subheader("Consumo (m³)")
            b.plotly_chart(style(px.bar(ces, x="ref_month", y="consumption", color_discrete_sequence=[SERIES[2]],
                                        labels={"ref_month": "", "consumption": "m³"}), 300).update_yaxes(tickprefix=""),
                           use_container_width=True)
            st.caption(esc(f"No histórico, o consumo ficou entre {ces['consumption'].min():.0f} e {ces['consumption'].max():.0f} m³ "
                           f"por mês e a conta entre {brl(ces['amount'].min())} e {brl(ces['amount'].max())}."))
            st.subheader("Mês a mês")
            t = ces.iloc[::-1]
            visual.listing(pd.DataFrame({
                "Mês": t["ref_month"].map(month_name), "Total": t["amount"].map(brl), "vs mês ant.": t["amount_var"].map(pct),
                "m³": t["consumption"].round().astype("Int64"), "R$/m³": t["price_full"].map(brl),
                "Emissão": t["issue_date"], "Vencimento": t["due_date"], "Pago em": t["paid_date"],
                "Obs.": t["note"].fillna("")}), title="{Mês}", value="{Total}", value_sub="{vs mês ant.} vs mês anterior", sub=["{m³} m³", "{R$/m³} por m³", "emitida em {Emissão}", "vence em {Vencimento}", "paga em {Pago em}", "{Obs.}"], icon=("icon", "water_drop"), table="a água mês a mês", use_container_width=True, hide_index=True)

    st.subheader("Adicionar conta")
    with st.expander("Enviar PDF da fatura", icon=":material/upload_file:"):
        from financas.importers import bills_folder
        st.caption("O fornecedor é reconhecido pela própria fatura. Também dá para só salvar o PDF na pasta "
                   f"`{config.BILLS_DIR / 'entrada'}`: ele é lançado na próxima sincronização.")
        files = st.file_uploader("PDF da fatura", type="pdf", accept_multiple_files=True)
        if files and st.button("Importar PDFs"):
            entrada = bills_folder.ensure(config.BILLS_DIR) / "entrada"
            for f in files:
                (entrada / Path(f.name).name).write_bytes(f.getbuffer())
            with session() as conn:
                res = bills_folder.import_folder(conn, config.BILLS_DIR, min_age=0)
            for r in res:
                (st.success if r["ok"] else st.warning)(esc(f"{r['file']}: {r['message']}"))
        revisar = sorted((config.BILLS_DIR / "revisar").glob("*.pdf")) if (config.BILLS_DIR / "revisar").exists() else []
        if revisar:
            st.warning(f"{len(revisar)} PDF(s) aguardando revisão em `{config.BILLS_DIR / 'revisar'}`")
            for p in revisar:
                why = p.with_suffix(".txt")
                st.caption(esc(why.read_text(encoding="utf-8").splitlines()[0] if why.exists() else p.name))

    from financas.importers import utilities
    with st.expander("Lançar ou completar uma conta à mão", icon=":material/edit:", expanded="bill_msg" in st.session_state):
        for kind, msg in st.session_state.pop("bill_msg", []):
            getattr(st, kind)(esc(msg))
        p = st.radio("Fornecedor", ["cemig", "cesama"], horizontal=True,
                     format_func={"cemig": "Cemig", "cesama": "Cesama"}.get)
        with session() as conn:
            last = utilities.load(conn, p, before="9999-99")
            next_ref = (pd.Period(last["ref_month"], "M") + 1).strftime("%Y-%m") if last else date.today().strftime("%Y-%m")
            ref = st.text_input("Mês de referência (AAAA-MM)", next_ref).strip()
            ok_ref = bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", ref))
            cur = (utilities.load(conn, p, ref) if ok_ref else None) or {}
            prev = (utilities.load(conn, p, before=ref) if ok_ref else None) or {}
        if not ok_ref:
            st.error("Mês de referência no formato AAAA-MM (ex.: 2026-10).")
            st.stop()
        st.caption(("Este mês já está lançado: os campos mostram o que está gravado. " if cur else "Mês novo. ")
                   + "Campo vazio não apaga nada. Consumo, dias, tarifa e impostos totais são calculados.")
        iso = lambda v: date.fromisoformat(v) if isinstance(v, str) and v else None  # noqa: E731
        num = lambda k, d=cur: None if d.get(k) is None or pd.isna(d.get(k)) else d[k]  # noqa: E731
        integer = lambda v: None if v is None else int(v)  # noqa: E731
        money = dict(step=0.01, format="%.2f", min_value=0.0)
        with st.form(f"bill_{p}_{ref}"):
            c = st.columns(3)
            bill = {"provider": p, "ref_month": ref,
                    "issue_date": c[0].date_input("Emissão", value=iso(cur.get("issue_date")), format="DD/MM/YYYY"),
                    "due_date": c[1].date_input("Vencimento", value=iso(cur.get("due_date")), format="DD/MM/YYYY"),
                    "paid_date": c[2].date_input("Pago em", value=iso(cur.get("paid_date")), format="DD/MM/YYYY")}
            if p == "cemig":
                c = st.columns(5)
                bill["amount"] = c[0].number_input("Valor total (R$)", value=num("amount"), **money)
                bill["meter_prev"] = c[1].number_input("Leitura anterior", min_value=0, step=1,
                                                       value=integer(num("meter_prev") if cur else num("meter_curr", prev)))
                bill["read_prev_date"] = c[2].date_input("Data da leitura anterior", format="DD/MM/YYYY",
                                                         value=_read_date(cur, "read_prev") if cur else _read_date(prev))
                bill["meter_curr"] = c[3].number_input("Leitura atual", min_value=0, step=1, value=integer(num("meter_curr")))
                bill["read_curr_date"] = c[4].date_input("Data da leitura atual", value=_read_date(cur), format="DD/MM/YYYY")
                c = st.columns(5)
                bill["energy_untaxed"] = c[0].number_input("Energia sem impostos (R$)", value=num("energy_untaxed"), **money)
                bill["icms"] = c[1].number_input("ICMS (R$)", value=num("icms"), **money)
                bill["pis"] = c[2].number_input("PIS (R$)", value=num("pis"), **money)
                bill["cofins"] = c[3].number_input("COFINS (R$)", value=num("cofins"), **money)
                bill["public_lighting"] = c[4].number_input("Iluminação pública (R$)", value=num("public_lighting"), **money)
                c = st.columns([1, 1, 3])
                flags = ["", "Verde", "Amarela", "Vermelha Patamar 1", "Vermelha Patamar 2"]
                bill["flag"] = c[0].selectbox("Bandeira", flags, index=flags.index(cur["flag"]) if cur.get("flag") in flags else 0,
                                              format_func=lambda f: f or "—")
                bill["flag_value"] = c[1].number_input("Valor da bandeira (R$)", value=num("flag_value"), **money)
                items = c[2].data_editor(pd.DataFrame(cur.get("other_items") or [], columns=["item", "valor"]).astype(
                                             {"item": "str", "valor": "float"}),
                                         num_rows="dynamic", use_container_width=True, key=f"bill_items_{ref}",
                                         column_config={"item": "Outros itens (multa, juros, Bônus Itaipu…)",
                                                        "valor": st.column_config.NumberColumn("R$ (crédito negativo)",
                                                                                               format="%.2f")})
                items = items.dropna(subset=["valor"])
                bill["other_items"] = [{"item": i if isinstance(i, str) else "", "valor": float(v)}
                                       for i, v in zip(items["item"], items["valor"])]
            else:
                c = st.columns(3)
                bill["amount"] = c[0].number_input("Valor total (R$)", value=num("amount"), **money)
                bill["meter"] = c[1].number_input("Leitura do hidrômetro (m³)", min_value=0, step=1,
                                                  value=integer(num("meter")))
                bill["read_date"] = c[2].date_input("Data da leitura", value=iso(cur.get("read_date")), format="DD/MM/YYYY")
                c = st.columns(3)
                bill["taxes_total"] = c[0].number_input("Impostos (R$, se tiver o PDF)", value=num("taxes_total"), **money)
            bill["note"] = st.text_input("Observação", cur.get("note") or "")
            if st.form_submit_button("Salvar conta"):
                if not cur and not bill["amount"]:
                    st.error("Conta nova: informe pelo menos o valor total.")
                    st.stop()
                with session() as conn:
                    b = utilities.manual(conn, bill)
                unit = "kWh" if p == "cemig" else "m³"
                msgs = [("success", f"{p.title()} {ref} {'atualizada' if cur else 'lançada'}: {brl(b.get('amount'))}"
                         + (f" · {b['consumption']:.0f} {unit}" if b.get("consumption") is not None else ""))]
                gap = utilities.total_gap(b)
                if gap:
                    msgs.append(("warning", f"As partes somam {brl(b['amount'] - gap)}, mas o total é "
                                            f"{brl(b['amount'])} (diferença {brl(gap)}). Confira os valores."))
                st.session_state["bill_msg"] = msgs
                st.rerun()

# ------------------------------------------------------------------ Empréstimos
elif page == "Empréstimos e vendas":
    from dataclasses import replace as dc_replace

    from financas import loans as lo

    def rate_txt(rate, period, comp) -> str:
        if not rate:
            return "sem juros"
        return f"{rate * 100:.2f}% a.{'m.' if period == 'mes' else 'a.'} · {comp}".replace(".", ",", 1)

    def rate_equiv(rate, period, comp) -> str:
        m, a = lo.monthly_rate(rate, period, comp), lo.annual_rate(rate, period, comp)
        return f"{m * 100:.3f}% ao mês  ≈  {a * 100:.2f}% ao ano ({comp})".replace(".", ",")

    def rate_inputs(key: str, default_comp: str, allow_none: bool = True):
        """Campos de taxa. Devolve (taxa em fração, 'mes'|'ano', 'simples'|'composto')."""
        if allow_none:
            with_int = st.radio("Esse empréstimo cobra juros?", ["Não, sem juros", "Sim, com juros"], horizontal=True,
                                key=f"{key}_wi") == "Sim, com juros"
        else:
            with_int = True
        if not with_int:
            return 0.0, "mes", default_comp
        c1, c2, c3 = st.columns(3)
        st.session_state.setdefault(f"{key}_pct", 1.0)
        st.session_state.setdefault(f"{key}_comp", default_comp)
        pct = c1.number_input("Taxa (%)", min_value=0.0, step=0.1, format="%.3f", key=f"{key}_pct")
        per = c2.radio("Período da taxa", ["ao mês", "ao ano"], horizontal=True, key=f"{key}_per")
        comp = c3.radio("Cálculo dos juros", ["simples", "composto"],
                        horizontal=True, key=f"{key}_comp",
                        help="Simples: rende só sobre o valor emprestado. Composto: juros sobre juros.")
        return pct / 100, ("mes" if per == "ao mês" else "ano"), comp

    def hp12c_help() -> None:
        with st.popover("Como conferir na HP 12C", icon=":material/calculate:", use_container_width=True):
            st.markdown("""
**Antes de tudo:** `f` `CLX` (limpa registros) · `f` `FIN` (limpa financeiros) · aperte `STO` `EEX` até aparecer **C** no visor
(sem o **C**, a HP 12C usa juros simples na parte fracionária de `n` e o resultado não bate com o painel).

**Períodos (n)** — é o que o painel usa: *meses de calendário completos* + *dias que sobram ÷ 30,4375*.
Ex.: 17/10/2026 → 17/10/2027 = **12 meses exatos** → `n` = 12. De 17/10/2026 a 02/01/2027 = 2 meses + 16 dias → `16` `ENTER` `30.4375` `÷` `2` `+` → `n` = 2,5257.
Taxa **ao ano**: `n` = meses ÷ 12 (ex.: 12 meses → `n` = 1).
(Dias que sobram: `g` `D.MY`, data1 `ENTER` data2 `g` `ΔDYS`.)

---
**Juros compostos (saldo numa data)**
1. `n` = períodos (acima) · `i` = taxa em % (ex.: `2` `i`)
2. `PV` = valor emprestado com `CHS` (ex.: `1000` `CHS` `PV`)
3. `FV` → **saldo** (principal + juros) na data.

**Juros simples (saldo numa data)**
`1000` `ENTER` `2` `%` (juros de 1 período; o 1000 fica guardado) → digite `n` `×` `+` → **saldo**.
*(Não use `f` `INT`: ela usa ano de 360/365 dias, outra convenção.)*

**Descobrir a taxa na quitação**
- Compostos: `PV` = −emprestado, `FV` = valor pago, `n` = períodos → `i` = taxa por período.
- Simples: `valor pago` `ENTER` `emprestado` `÷` `1` `−` `n` `÷` `100` `×` → taxa por período em %.

**Parcelas iguais (regra do painel: juros sobre o valor total)**
Compostos: `n` = meses até o **último** vencimento · `i` = taxa ao mês · `PV` = −valor emprestado · `FV` → **total** a receber;
parcela = total ÷ nº de parcelas. Ex.: 20.000 a 14% a.a., 12 parcelas → total 22.800, parcela 1.900.
Simples: total = valor × (1 + taxa × meses até o último vencimento); parcela = total ÷ nº de parcelas.
*(Não é a Tabela Price: aqui os juros não diminuem conforme as parcelas são pagas.)*

**Com recebimentos no meio:** o painel calcula o saldo até a data do recebimento, abate o valor
(**primeiro juros, depois principal**) e recomeça dali. Na HP: calcule o saldo, subtraia o recebimento
e use o resultado como novo `PV` até a próxima data. A tabela *Memória de cálculo* mostra cada passo.
""")

    def schedule_summary(label: str, sched: list, principal: float, extra: str = "", cost: str = "Juros") -> None:
        """Cartão de resumo ao lado de um cadastro: total, parcela, juros e datas, calculados enquanto se preenche."""
        total = sum(x for _, x in sched)
        visual.hero(label, brl(total), extra)
        lines = [("Parcelas", f"{len(sched)}x de {brl(sched[0][1])}"), (cost, brl(total - principal)),
                 ("Primeira parcela", f"{sched[0][0]:%d/%m/%Y}"), ("Última parcela", f"{sched[-1][0]:%d/%m/%Y}")]
        if abs(sched[-1][1] - sched[0][1]) > 0.005:
            lines.insert(1, ("Última parcela (ajuste de centavos)", brl(sched[-1][1])))
        visual.rows([visual.row_html("", k, "", v) for k, v in lines])

    def missing_hint(missing: list[str]) -> None:
        if missing:
            visual.scope("Para registrar, falta: " + ", ".join(missing) + ".")

    def new_loan_form() -> None:
        """Novo empréstimo: começa pela saída do dinheiro (Pix/TED da conta ou compra no cartão), que dá o valor e a data."""
        ss = st.session_state
        with session() as conn:
            pix_names = {r["name"]: r["match_name"] or "" for r in conn.execute("SELECT name, match_name FROM people")}
            linked = [r[0] for r in conn.execute("SELECT transaction_id FROM loans WHERE transaction_id IS NOT NULL")]
        outs = analytics.loan_outflows(df, linked)
        if (pre := ss.pop("ln_pre_tx", None)) is not None:  # veio de "corrigir categoria → Empréstimo concedido"
            hit = analytics.find_outflow(outs, df, pre)
            if hit is None:
                ss["emp_info"] = ("Essa saída não aparece entre as que podem virar empréstimo"
                                  + (": ela já está ligada a um empréstimo." if pre in linked else ".")
                                  + " Nada foi gravado.")
            else:
                ss["ln_pre_id"] = hit["id"]
        if msg := ss.pop("emp_info", None):
            st.info(msg, icon=":material/info:")
        ss.setdefault("ln_how", "Em parcelas com data")
        ss.setdefault("ln_n", 1)
        with st.container(border=True, key="ln_box"):
            a, b = st.columns([5, 1], vertical_alignment="center")
            a.html('<p class="pf-eyebrow">Novo empréstimo a uma pessoa</p>')
            if b.button("Fechar", key="ln_close", type="tertiary", icon=":material/close:", use_container_width=True):
                ss["ln_open"] = False
                st.rerun()
            form_, resumo_ = st.columns([3, 2], gap="large")
            with form_:
                visual.step(1, "De onde saiu o dinheiro")
                ss.setdefault("ln_src", "Pix ou TED da conta")  # sem default=: a correção de categoria já escolhe
                src = st.segmented_control("Saída", ["Pix ou TED da conta", "Compra no cartão"], key="ln_src",
                                           label_visibility="collapsed") \
                    or "Pix ou TED da conta"
                kind = "cartao" if src == "Compra no cartão" else "conta"
                opts = {}
                for o in outs:
                    if o["kind"] != kind:
                        continue
                    to = f" · {o['counterparty']}" if o.get("counterparty") else ""
                    if o["installments"] > 1:
                        val = (f"{o['installments']}x de {brl(o['parcel'])}" if len(o["parcels"]) == 1
                               else f"{o['installments']} parcelas") + f" = {brl(o['amount'])}"
                    else:
                        val = brl(o["amount"])
                    tail = f" · cartão final {o['card_tail']}" if o.get("card_tail") else ""
                    opts[f"{o['date']:%d/%m/%Y} · {o['description']}{to} · {val}{tail}"] = o
                if (pre_id := ss.pop("ln_pre_id", None)) is not None:
                    ss[f"ln_out_{kind}"] = next((lbl for lbl, o in opts.items() if o["id"] == pre_id), None)
                out_lbl = st.selectbox("Saída", list(opts), index=None, key=f"ln_out_{kind}",
                                       placeholder="Escolha o Pix/TED que você fez" if kind == "conta"
                                       else "Escolha a compra que foi para a pessoa",
                                       label_visibility="collapsed",
                                       help="O valor e a data do empréstimo vêm desta saída. Ela sai dos gastos (vira "
                                            "“Empréstimo concedido”). Compra parcelada: entra o valor total, e todas as "
                                            "parcelas, inclusive as que ainda vão chegar, saem dos gastos. Dá para "
                                            "digitar para procurar.")
                out = opts.get(out_lbl) if out_lbl else None
                if not opts:
                    visual.scope("Nenhuma saída disponível aqui. Sincronize para trazer os lançamentos mais recentes.")
                principal = out["amount"] if out else 0.0
                d = out["date"] if out else today
                if out:
                    visual.scope(f"Empréstimo de {brl(principal)} em {d:%d/%m/%Y}"
                                 + (f" ({out['installments']} parcelas no cartão)" if out["installments"] > 1 else "")
                                 + ".")
                visual.step(2, "Para quem")
                who = person_picker("Pessoa", "ln_person")
                person = who["name"] if who else ""
                ln_pix = st.text_input("Nome como aparece no Pix dela (opcional)", value=pix_names.get(person, ""),
                                       key=f"ln_pix_{person}",
                                       help="Só preencha se ela costuma pagar só por Pix e nunca manda Pix por outros "
                                            "motivos. Em branco = nenhum Pix é casado sozinho.")
                visual.step(3, "Juros")
                rate, period, comp = rate_inputs("ln", "simples")
                visual.step(4, "Devolução")
                how = st.segmented_control("Como a pessoa vai devolver", ["Em parcelas com data", "Sem data combinada"],
                                           key="ln_how", label_visibility="collapsed")
                no_sched = how == "Sem data combinada"
                sched_new: list = []
                if not no_sched:
                    a, b = st.columns(2)
                    n = a.number_input("Nº de parcelas", min_value=1, step=1, key="ln_n")
                    fkey = f"ln_first_{d.isoformat()}"
                    if ss.get(fkey) is None:
                        ss[fkey] = (pd.Timestamp(d) + pd.DateOffset(months=1)).date()
                    first = b.date_input("1º vencimento", key=fkey, format="DD/MM/YYYY",
                                         help="Padrão: 1 mês depois do empréstimo. Se for no mesmo dia, a 1ª parcela é uma "
                                              "entrada (sem juros).")
                    sched_new = lo.make_schedule(principal, rate, period, comp, int(n), first, start=d) if principal > 0 else []
                visual.step(5, "Observação (opcional)")
                note = st.text_input("Observação", key="ln_note", placeholder="ex.: conserto do carro",
                                     label_visibility="collapsed")
            with resumo_, st.container(border=True, key="ln_resumo"):
                if sched_new:
                    schedule_summary("Você vai receber no total", sched_new, principal,
                                     ("Taxa: " + rate_equiv(rate, period, comp) if rate else "Sem juros"))
                    visual.scope("Juros sobre o valor total pelo prazo todo; parcela = total ÷ nº de parcelas.")
                elif principal > 0 and no_sched:
                    visual.hero("Valor emprestado", brl(principal),
                                ("Taxa: " + rate_equiv(rate, period, comp)) if rate else "Sem juros combinados")
                    visual.scope("Sem data combinada: " + ("o saldo cresce com os juros até o dia em que a pessoa pagar. "
                                 if rate else "") + "Quando ela pagar, use “Quitar”, na aba de empréstimos"
                                 + ("." if rate else ", para o painel descobrir a taxa."))
                else:
                    st.html('<p class="pf-eyebrow">Resumo</p>')
                    visual.scope("Escolha a saída do dinheiro para ver aqui o total a receber, a parcela, os juros e "
                                 "as datas.")
            missing = (([] if out else ["escolher a saída do dinheiro"]) + ([] if person else ["escolher a pessoa"]))
            missing_hint(missing)
            if st.button("Registrar empréstimo", type="primary", key="ln_save", disabled=bool(missing) or VIEW is not None):
                ss["ln_confirm"] = True
            confirmed = False
            if ss.get("ln_confirm") and not missing:
                with st.container(border=True, key="ln_confirm_box"):
                    st.markdown("**Confira antes de registrar**")
                    st.markdown(f"A saída de **{brl(principal)}** em {d:%d/%m/%Y}"
                                + (f" ({out['counterparty']})" if out.get("counterparty") else "")
                                + f" vira **empréstimo a {person}** e sai dos gastos.")
                    cy, cn = st.columns(2)
                    confirmed = cy.button("Confirmar e registrar", type="primary", key="ln_ok",
                                          icon=":material/check:", use_container_width=True)
                    if cn.button("Voltar", key="ln_back", icon=":material/arrow_back:", use_container_width=True):
                        ss["ln_confirm"] = False
                        st.rerun()
            if confirmed:
                with session() as conn:
                    before = conn.execute("SELECT category, manual_category FROM transactions WHERE id=?",
                                          (out["id"],)).fetchone()
                    last_link = conn.execute("SELECT COALESCE(MAX(id), 0) FROM product_links").fetchone()[0]
                    _, person = save_person(conn, who)
                    if ln_pix.strip():
                        conn.execute("UPDATE people SET match_name=? WHERE name=?", (ln_pix.strip(), person))
                    cur = conn.execute(
                        "INSERT INTO loans(person, match_name, date, principal, note, transaction_id, rate, rate_period, "
                        "compounding) VALUES (?,?,?,?,?,?,?,?,?)",
                        (person, None, d.isoformat(), principal, note, out["id"], rate, period, comp))
                    for due, amt in sched_new:
                        conn.execute("INSERT INTO loan_schedule(loan_id, due_date, amount) VALUES (?,?,?)",
                                     (cur.lastrowid, due.isoformat(), amt))
                    if out["installments"] > 1:  # todas as parcelas da compra (as futuras também) saem dos gastos
                        for amt in out["parcels"]:
                            add_product_link(conn, f"Empréstimo a {person}", pattern=out["description"],
                                             amount=amt, category=analytics.LOAN_CATEGORY)
                    else:
                        conn.execute("UPDATE transactions SET category=?, manual_category=? WHERE id=?",
                                     (analytics.LOAN_CATEGORY, analytics.LOAN_CATEGORY, out["id"]))
                    if before is not None:  # entra no Histórico de correções, com Desfazer
                        links = [r[0] for r in conn.execute("SELECT id FROM product_links WHERE id>?", (last_link,))]
                        correcoes.log_loan(conn, out["id"], cur.lastrowid, before["category"],
                                           before["manual_category"], links)
                    analytics.match_loan_payments(conn)
                for k in [k for k in ss if k.startswith("ln_")]:
                    del ss[k]
                ss["emp_msg"] = f"Empréstimo de {brl(principal)} a {person} registrado."
                st.rerun()

    t_, b_ = st.columns([3, 1.3], vertical_alignment="bottom")
    t_.title("Empréstimos e vendas")
    today = date.today()
    if b_.button("Novo empréstimo", key="emp_new_loan", icon=":material/add_circle:", use_container_width=True,
                 disabled=VIEW is not None, help="Registrar dinheiro que você emprestou (Pix, TED ou compra no cartão)."):
        st.session_state["ln_open"] = True
    if st.session_state.get("ln_open"):
        new_loan_form()

    # ---------- topo: o mesmo "A receber" da Visão geral, com a data de referência dentro do bloco
    with st.container(border=True, key="emp_topo"):
        h_, f_ = st.columns([3, 2], gap="medium")
        with f_:
            asof = st.date_input("Posição em", value=today, key="asof", format="DD/MM/YYYY",
                                 help="Só muda o cálculo na tela (juros acumulados até essa data). Nada é gravado.")
            visual.scope("Escolha uma data futura para simular quanto estará devendo. Vale para as abas de empréstimos "
                         "e de vendas.")
            hp12c_help()
        with session() as conn:
            loans = analytics.loan_status(conn, asof)
            sched = analytics.loan_schedule_open(conn, asof)
            pays = pd.read_sql("SELECT p.*, l.person FROM loan_payments p JOIN loans l ON l.id=p.loan_id "
                               "ORDER BY p.date DESC", conn)
        all_open = loans[loans["closed"] == 0] if not loans.empty else loans
        rec_total = loans["remaining"].sum() if not loans.empty else 0
        late_total = float(all_open["overdue"].sum()) if not all_open.empty else 0.0
        by_kind = all_open.groupby("kind")["remaining"].sum() if not all_open.empty else {}
        parts = [f"{nome} {brl(by_kind.get(k, 0))}" for k, nome in (("emprestimo", "empréstimos"), ("venda", "vendas"))
                 if by_kind.get(k, 0) > 0]
        with h_:
            visual.hero(f"A receber em {asof:%d/%m/%Y}" + ("" if asof == today else " (simulação)"), brl(rec_total),
                        (" + ".join(parts) or "nada em aberto")
                        + ("<br>" + visual.badge(f"{brl(late_total)} em atraso", "late") if late_total > 0.005 else ""))
            visual.scope("Soma das abas de empréstimos e de vendas, com juros até a data. Não inclui o que você deve ao "
                         "banco.")
    if asof != today:
        st.warning(f"Simulação: valores calculados para **{asof:%d/%m/%Y}**, não para hoje.")
    # ---------- fila de Pix a conferir: o painel sugere, quem decide é o usuário
    with session() as conn:
        queue = analytics.loan_pix_queue(conn, today)
        n_ignored = len(analytics.ignored_loan_pix(conn))
    if queue:
        st.subheader(f"Pix a conferir ({len(queue)})")
        visual.scope("Pix que já entraram na conta e podem ser pagamento de quem deve a você. O painel só sugere: "
                     "confirme ou ignore. Nenhum dinheiro é movimentado.")
        with st.container(border=True, key="emp_fila"):
            for i, q in enumerate(queue[:20]):
                if i:
                    st.html('<hr class="pf-sep">')
                a_, b_, c_ = st.columns([6, 1.6, 1.4], vertical_alignment="center")
                a_.html(visual.row_html(visual.mark("help", "icon"), f"Pode ser pagamento de {q['person']}",
                                        f"{q['date']:%d/%m/%Y} · de {q['from'] or 'remetente não informado'} · {q['why']}",
                                        brl(q["amount"])))
                if b_.button("Confirmar", key=f"emp_fq_ok_{i}", disabled=VIEW is not None, use_container_width=True):
                    pix_confirm_dialog(q)
                if c_.button("Ignorar", key=f"emp_fq_no_{i}", type="tertiary", disabled=VIEW is not None,
                             use_container_width=True, help="Tira este Pix da fila. Ele continua nos lançamentos."):
                    with session() as conn:
                        analytics.ignore_loan_pix(conn, q["tx_id"])
                    st.rerun()
            if len(queue) > 20:
                visual.scope(f"Aparecem os 20 mais recentes de {len(queue)}.")
    if n_ignored:
        if st.button(f"Rever {_plural(n_ignored, 'Pix ignorado', 'Pix ignorados')}", key="emp_fq_rever", type="tertiary",
                     icon=":material/undo:", disabled=VIEW is not None,
                     help="Devolve à fila “Pix a conferir” os Pix que você ignorou."):
            with session() as conn:
                analytics.restore_ignored_loan_pix(conn)
            st.rerun()
    if msg := st.session_state.pop("emp_msg", None):
        st.success(msg)
    if msg := st.session_state.pop("emp_info", None):
        st.info(msg, icon=":material/info:")
    if not loans.empty:
        with st.container(border=True, key="emp_ficha"):
            a_, b_ = st.columns([4, 1.5], vertical_alignment="bottom")
            who_f = a_.selectbox("Ficha por pessoa", sorted(loans["person"].unique(), key=str.lower), key="emp_ficha_quem",
                                 help="Saldo, empréstimos e vendas, parcelas em aberto e linha do tempo de uma pessoa, "
                                      "inclusive de quem já quitou.")
            if b_.button("Abrir ficha", icon=":material/person_search:", key="emp_ficha_abrir", use_container_width=True):
                person_dialog(who_f, asof)
    tab_rec, tab_sales, tab_debt = st.tabs(["Empréstimos (a receber)", "Vendas (a receber)", "Que eu devo (banco)"])

    # ================================================== A RECEBER
    with tab_rec:
        sales = loans[loans["kind"] == "venda"]
        sales_sched = sched[sched["loan_id"].isin(sales["id"])]
        sales_pays = pays[pays["loan_id"].isin(sales["id"])]
        loans = loans[loans["kind"] == "emprestimo"]
        sched = sched[sched["loan_id"].isin(loans["id"])]
        pays = pays[pays["loan_id"].isin(loans["id"])]
        if not loans.empty:
            open_ = loans[loans["closed"] == 0]
            c1, c2, c3 = st.columns(3)
            c1.metric("A receber de empréstimos (com juros até a data)", brl(open_["remaining"].sum()))
            c2.metric("Em atraso", brl(open_["overdue"].sum()))
            c3.metric("Pessoas com saldo", open_["person"].nunique())
            if not open_.empty:
                st.subheader("Quem me deve")
                visual.scope("“Dar baixa” só registra um valor que você já recebeu: o painel não movimenta dinheiro.")
                with st.container(border=True, key="emp_pessoas"):
                    by_person = open_.groupby("person")["remaining"].sum().sort_values(ascending=False)
                    for i, (person, rem) in enumerate(by_person.items()):
                        if i:
                            st.html('<hr class="pf-sep">')
                        mine = open_[open_["person"] == person]
                        late = float(mine["overdue"].sum())
                        nxt = sched[sched["person"] == person].sort_values("due_date")
                        sub = (f"{len(mine)} empréstimo{'s' if len(mine) != 1 else ''} em aberto · " +
                               (f"próximo vencimento {date.fromisoformat(nxt.iloc[0].due_date):%d/%m/%Y}" if not nxt.empty
                                else "sem data combinada"))
                        a_, f_, b_ = st.columns([5, 1.7, 1.6], vertical_alignment="center")
                        a_.html(visual.row_html(visual.mark("person", "icon"), person, sub, brl(rem), "falta receber",
                                                badge_html=visual.badge(f"{brl(late)} em atraso", "late")
                                                if late > 0.005 else "", badge_below=True))
                        if f_.button("Ver ficha", key=f"emp_fi_{i}", icon=":material/person_search:", use_container_width=True,
                                     help=f"Histórico completo de {person}"):
                            person_dialog(person, asof)
                        if b_.button("Dar baixa", key=f"emp_rc_{i}", disabled=VIEW is not None, use_container_width=True):
                            receive_dialog({"id": int(mine["id"].iloc[0]), "directed": False,
                                            "amount": float(nxt.iloc[0].remaining) if not nxt.empty else 0.0,
                                            "head": f"**{person}** · falta receber {brl(rem)}"})
            if not sched.empty:
                st.subheader("Quando vou receber")
                with st.container(border=True, key="emp_agenda"):
                    visual.rows([visual.row_html(
                        visual.mark("handshake", "icon", small=True), r.person,
                        f"vencimento {date.fromisoformat(r.due_date):%d/%m/%Y} · parcela de {brl(r.amount)}",
                        brl(r.remaining), "em aberto", badge_html=visual.due_badge(date.fromisoformat(r.due_date), asof))
                        for r in sched.sort_values("due_date").itertuples()])
            with session() as conn:
                res = analytics.loan_results(conn, asof)
            if not res.empty:
                st.subheader("Resultado por empréstimo")
                visual.scope("Juros já recebidos contra os previstos e pontualidade das parcelas vencidas, até a data "
                             "escolhida. No empréstimo parcelado o juro vem na mesma proporção em todas as parcelas "
                             "(parcela = total ÷ n).")
                with st.container(border=True, key="emp_result"):
                    visual.rows([visual.row_html(
                        visual.mark("percent", "icon"),
                        f"{r.person} · {brl(r.principal)} em {r.date:%d/%m/%Y}", result_text(r),
                        brl(r.interest_received), f"de {brl(r.interest_expected)} em juros",
                        badge_html=(visual.badge("Quitado", "ok") if r.done else
                                    visual.badge(_plural(r.late_open, "parcela vencida em aberto",
                                                         "parcelas vencidas em aberto"), "late") if r.late_open else ""),
                        badge_below=True) for r in res.sort_values("date", ascending=False).itertuples()])
            with session() as conn:
                tl_person, tl_total = analytics.loan_timeline(conn, asof)
            if not tl_person.empty:
                st.subheader("Evolução do que tenho a receber (empréstimos parcelados)")
                folded, cmap = fold_categories(tl_person, "person", "saldo")
                fig = px.bar(folded.groupby(["month", "person"], as_index=False)["saldo"].sum(), x="month", y="saldo",
                             color="person", color_discrete_map=cmap, labels={"month": "", "saldo": "", "person": ""})
                fig.add_scatter(x=tl_total["month"], y=tl_total["emprestado"], mode="lines+markers", name="Total emprestado (acum.)",
                                line=dict(color=SERIES[6], width=2), marker=dict(size=7))
                fig.update_layout(barmode="stack")
                st.plotly_chart(style(fig, 340), use_container_width=True)
                visual.notes("Como ler o gráfico", [
                    "**Barras**: quanto cada pessoa ainda deve naquele mês, com juros.",
                    "**Linha**: total já emprestado. Barra acima da linha = juros a receber; abaixo = parte já paga.",
                    "Empréstimos sem data de retorno não entram. O último mês usa a data escolhida em *Posição em*.",
                ], expanded=False)
            with st.expander(f"Todos os empréstimos ({len(loans)}) — tabela para conferir", icon=":material/table_rows:"):
                show = loans.assign(taxa=[rate_txt(r.rate, r.rate_period, r.compounding) for r in loans.itertuples()],
                                    tipo=["parcelado" if s else "sem data combinada" for s in loans["scheduled"]],
                                    installments=[f"{int(v)}x" if pd.notna(v) else "—" for v in loans["installments"]])
                visual.table(show[["person", "date", "principal", "installments", "taxa", "tipo", "paid", "interest",
                                   "remaining", "overdue", "next_due", "note", "closed"]]
                             .rename(columns={"person": "pessoa", "date": "data", "principal": "valor",
                                              "installments": "parcelas", "paid": "recebido", "interest": "juros",
                                              "remaining": "falta", "overdue": "atrasado", "next_due": "próx. venc.",
                                              "note": "obs", "closed": "quitado"})
                             .style.format({"valor": brl, "recebido": brl, "juros": brl, "falta": brl,
                                            "atrasado": brl}), use_container_width=True, hide_index=True)
            if not pays.empty:
                with st.expander(f"Recebimentos registrados ({len(pays)})", icon=":material/receipt_long:"):
                    pays["como"] = pays.apply(lambda r: "direto no empréstimo" if r["directed"] else
                                              f"baixa {'dos mais recentes' if r['order_mode'] == 'recentes' else 'dos mais antigos'} primeiro", axis=1)
                    visual.listing(pays[["person", "date", "amount", "como", "note"]]
                                 .rename(columns={"person": "pessoa", "date": "data", "amount": "valor", "note": "obs"})
                                 .style.format({"valor": brl}), title="{pessoa}", value="{valor}", sub=["{data}", "{como}", "{obs}"], icon=("icon", "person"), use_container_width=True, hide_index=True)
        else:
            st.info("Nenhum empréstimo registrado.")

        st.subheader("Cadastrar e ajustar")
        # ---------------- memória de cálculo
        free_all = loans[(~loans["scheduled"]) & (loans["kind"] == "emprestimo")] if not loans.empty else loans
        if not free_all.empty:
            with st.expander("Memória de cálculo (para conferir na HP 12C)", icon=":material/calculate:"):
                lab = {f"{r.person} · {r.date} · {brl(r.principal)} · {rate_txt(r.rate, r.rate_period, r.compounding)}": r.id
                       for r in free_all.itertuples()}
                pick_l = lab[st.selectbox("Empréstimo", list(lab), key="memo_loan")]
                with session() as conn:
                    memo = analytics.loan_statement(conn, pick_l, asof)
                visual.notes("Como os juros são calculados", [
                    "**Juros simples**: principal em aberto × taxa × períodos.",
                    "**Juros compostos**: saldo × ((1 + taxa)^períodos − 1).",
                    "**Períodos**: meses de calendário completos + dias que sobram ÷ 30,4375 (taxa ao ano: meses ÷ 12).",
                    "Cada recebimento paga primeiro os juros, depois o principal.",
                ], expanded=False)
                visual.table(memo.style.format({"períodos": "{:.6f}", "juros": brl, "pago": brl, "saldo": brl}),
                             use_container_width=True, hide_index=True)

        # ---------------- simulador: nada é gravado
        with st.expander("Simular antes de emprestar (nada é gravado)", icon=":material/science:"):
            a, b = st.columns(2)
            sim_val = a.number_input("Valor a emprestar (R$)", min_value=0.0, step=100.0, value=1000.0, key="sim_val")
            sim_date = b.date_input("Data do empréstimo", value=today, format="DD/MM/YYYY", key="sim_date")
            s_rate, s_per, s_comp = rate_inputs("sim", "composto")
            a, b = st.columns(2)
            sim_n = a.number_input("Nº de parcelas", min_value=1, step=1, value=6, key="sim_n")
            sim_first = b.date_input("1º vencimento", value=(pd.Timestamp(sim_date) + pd.DateOffset(months=1)).date(),
                                     format="DD/MM/YYYY", key=f"sim_first_{sim_date.isoformat()}")
            sim_sched = (lo.make_schedule(sim_val, s_rate, s_per, s_comp, int(sim_n), sim_first, start=sim_date)
                         if sim_val > 0 else [])
            if sim_sched:
                sim_total = sum(x for _, x in sim_sched)
                m1, m2, m3 = st.columns(3)
                m1.metric("Você recebe no total", brl(sim_total))
                m2.metric(f"Parcela ({int(sim_n)}x)", brl(sim_sched[0][1]))
                m3.metric("Juros", brl(sim_total - sim_val))
                visual.scope(("Taxa: " + rate_equiv(s_rate, s_per, s_comp) + ". " if s_rate else "Sem juros. ")
                             + "Regra do painel: juros sobre o valor total pelo prazo todo; parcela = total ÷ nº de parcelas.")
                st.markdown("**Cronograma**")
                visual.rows([visual.row_html(visual.mark("event", "icon", small=True), f"Parcela {k + 1} de {int(sim_n)}",
                                             f"vencimento {due:%d/%m/%Y}", brl(amt))
                             for k, (due, amt) in enumerate(sim_sched)])
                cur_ym = today.strftime("%Y-%m")
                last_ym = sim_sched[-1][0].strftime("%Y-%m")
                span = (int(last_ym[:4]) - today.year) * 12 + int(last_ym[5:]) - today.month
                if span >= 1:
                    with session() as conn:
                        fc_sim = analytics.forecast(conn, months=min(span, 12))
                    delta: dict[str, float] = {}
                    for due, amt in sim_sched:
                        delta[due.strftime("%Y-%m")] = delta.get(due.strftime("%Y-%m"), 0.0) + amt
                    out_ym = sim_date.strftime("%Y-%m")
                    st.markdown("**Efeito na Previsão**")
                    lines = []
                    for ym, base in zip(fc_sim["month"], fc_sim["Saldo previsto"].astype(float)):
                        gain, out = delta.get(ym, 0.0), (sim_val if ym == out_ym else 0.0)
                        how = " · ".join(x for x in (f"sai o empréstimo de {brl(out)}" if out else "",
                                                     f"entra parcela de {brl(gain)}" if gain else "",
                                                     "" if out or gain else "sem efeito neste mês") if x)
                        lines.append(visual.row_html(visual.mark("calendar_month", "icon", small=True), month_name(ym),
                                                     f"sobra prevista hoje {brl(base)} · {how}", brl(base - out + gain),
                                                     "sobra com o empréstimo"))
                    visual.rows(lines)
                    visual.scope("Estimativa: usa a mesma conta da tela Previsão, que começa no mês que vem."
                                 + (f" O valor de {brl(sim_val)} sai neste mês, que não aparece na lista."
                                    if out_ym <= cur_ym else "")
                                 + (" A lista mostra só os próximos 12 meses." if span > 12 else ""))
                def sim_to_form():
                    ss = st.session_state
                    ss["ln_n"], ss["ln_open"] = ss["sim_n"], True
                    ss["ln_how"] = "Em parcelas com data"
                    for k in ("wi", "pct", "per", "comp"):
                        if f"sim_{k}" in ss:
                            ss[f"ln_{k}"] = ss[f"sim_{k}"]
                    ss["emp_msg"] = ("Juros e parcelas da simulação copiados para o novo empréstimo, no topo da página. "
                                     "Nada foi gravado: falta escolher a saída do dinheiro (ela dá o valor) e a pessoa.")

                st.button("Usar estes valores no cadastro", icon=":material/arrow_upward:", key="sim_copy",
                          on_click=sim_to_form, help="Abre o novo empréstimo no topo da página com os juros e as "
                                                     "parcelas desta simulação. "
                                                     "Nada é gravado até você registrar.")

        open_loans = loans[loans["closed"] == 0] if not loans.empty else loans

        # ---------------- recebimento
        if not open_loans.empty:
            with st.expander("Lançar recebimento com prévia (ordem de abatimento ou empréstimo específico)", icon=":material/payments:"):
                st.caption("O valor abate os empréstimos da pessoa na ordem escolhida; se sobrar, passa para o próximo. "
                           "Recebimentos de vendas ficam na aba **Vendas**.")
                who_names = sorted(open_loans["person"].unique(), key=str.lower)
                a, b, c = st.columns(3)
                who = a.selectbox("Quem pagou", who_names, key="rc_who")
                rdate = b.date_input("Data do recebimento", key="rc_date", format="DD/MM/YYYY")
                ramt = c.number_input("Valor recebido (R$)", min_value=0.0, step=50.0, key="rc_amt")
                mine = open_loans[open_loans["person"] == who]
                mode = st.radio("Abater", ["Mais antigos primeiro", "Mais recentes primeiro", "Um empréstimo específico"],
                                horizontal=True, key="rc_mode")
                target = None
                if mode == "Um empréstimo específico":
                    lab = {f"{'Venda ' + (r.item or '') if r.kind == 'venda' else 'Empréstimo'} · {r.date} · {brl(r.principal)} · "
                           f"falta {brl(r.remaining)}": r.id for r in mine.itertuples()}
                    target = lab[st.selectbox("Qual empréstimo", list(lab), key="rc_target")]
                if ramt > 0:
                    with session() as conn:
                        ls, rs = analytics.load_loans(conn)
                    ref = int(mine["id"].iloc[0])
                    mine_item = dict(zip(mine["id"], mine["item"]))
                    hyp = lo.Receipt(10**9, target or ref, rdate, ramt, directed=target is not None,
                                     order="recentes" if mode.startswith("Mais recentes") else "antigas")
                    after = lo.replay(ls, rs + [hyp], max(asof, rdate))
                    before = lo.replay(ls, rs, max(asof, rdate))
                    ref_kind = next(l.kind for l in ls if l.id == (target or ref))
                    prev = pd.DataFrame([{"operação": f"{'Venda ' + (mine_item.get(l.id) or '') if l.kind == 'venda' else 'Empréstimo'}"
                                                       f" · {l.date} · {brl(l.principal)}", "falta hoje": before[l.id].balance(),
                                          "depois do recebimento": after[l.id].balance()}
                                         for l in ls if l.person == who and l.kind == ref_kind
                                         and before[l.id].balance() > lo.EPS])
                    st.markdown("**Como vai ficar**")
                    with st.container(border=True, key="rc_previa"):
                        visual.rows([visual.row_html(visual.mark("handshake", "icon", small=True), r["operação"],
                                                     f"falta hoje {brl(r['falta hoje'])}", brl(r["depois do recebimento"]),
                                                     "depois do recebimento") for r in prev.to_dict("records")])
                    sobra = ramt - sum(after[l.id].paid - before[l.id].paid for l in ls if l.person == who and l.kind == ref_kind)
                    if sobra > 0.01:
                        st.warning(f"Sobram {brl(sobra)} acima do que ela devia — confira o valor.")
                if st.button("Registrar recebimento", type="primary", key="rc_save", disabled=ramt <= 0):
                    with session() as conn:
                        conn.execute(
                            "INSERT INTO loan_payments(loan_id, date, amount, note, directed, order_mode) VALUES (?,?,?,?,?,?)",
                            (target or int(mine["id"].iloc[0]), rdate.isoformat(), ramt, "manual", int(target is not None),
                             "recentes" if mode.startswith("Mais recentes") else "antigas"))
                    for k in [k for k in st.session_state if k.startswith("rc_")]:
                        del st.session_state[k]
                    st.rerun()

            # ---------------- quitar / descobrir a taxa
            free = open_loans[~open_loans["scheduled"]]
            if not free.empty:
                with st.expander("Quitar empréstimo sem data combinada (descobrir a taxa)", icon=":material/task_alt:"):
                    st.caption("Informe quanto ela pagou no total para encerrar. O programa calcula a taxa de juros "
                               "embutida e guarda no empréstimo.")
                    lab = {f"{r.person} · {r.date} · {brl(r.principal)} · falta {brl(r.remaining)}": r.id
                           for r in free.itertuples()}
                    qid = lab[st.selectbox("Empréstimo", list(lab), key="q_loan")]
                    a, b = st.columns(2)
                    qdate = a.date_input("Data da quitação", key="q_date", format="DD/MM/YYYY")
                    qamt = b.number_input("Valor pago para quitar (R$)", min_value=0.0, step=50.0, key="q_amt")
                    c1, c2 = st.columns(2)
                    qper = "mes" if c1.radio("Mostrar taxa", ["ao mês", "ao ano"], horizontal=True, key="q_per") == "ao mês" else "ano"
                    qcomp = c2.radio("Cálculo dos juros", ["simples", "composto"], horizontal=True, key="q_comp")
                    if qamt > 0:
                        with session() as conn:
                            ls, rs = analytics.load_loans(conn)
                        ls = [dc_replace(l, period=qper, compounding=qcomp) if l.id == qid else l for l in ls]
                        try:
                            found = lo.solve_rate(ls, rs, qid, qdate, qamt)
                        except ValueError as e:
                            found = None
                            st.error(str(e))
                        if found is None:
                            st.warning("O valor pago é menor ou igual ao que ela devia sem juros — não há taxa a calcular.")
                        else:
                            st.success(f"Taxa efetiva: **{rate_equiv(found, qper, qcomp)}**")
                            if st.button("Confirmar quitação", type="primary", key="q_save"):
                                with session() as conn:
                                    conn.execute("UPDATE loans SET rate=?, rate_period=?, compounding=? WHERE id=?",
                                                 (found, qper, qcomp, qid))
                                    conn.execute("INSERT INTO loan_payments(loan_id, date, amount, note, directed) "
                                                 "VALUES (?,?,?,?,1)", (qid, qdate.isoformat(), qamt, "quitação"))
                                for k in [k for k in st.session_state if k.startswith("q_")]:
                                    del st.session_state[k]
                                st.rerun()

    # ================================================== VENDAS
    with tab_sales:
        sales_open = sales[sales["closed"] == 0] if not sales.empty else sales
        if not sales.empty:
            c1, c2, c3 = st.columns(3)
            c1.metric("A receber de vendas", brl(sales_open["remaining"].sum()))
            c2.metric("Em atraso", brl(sales_open["overdue"].sum()))
            c3.metric("Vendas em aberto", len(sales_open))
            if not sales_open.empty:
                st.subheader("Vendas em aberto")
                with st.container(border=True, key="emp_vendas"):
                    for i, r in enumerate(sales_open.sort_values("remaining", ascending=False).itertuples()):
                        if i:
                            st.html('<hr class="pf-sep">')
                        nxt = sales_sched[sales_sched["loan_id"] == r.id].sort_values("due_date")
                        sub = (r.item or "sem descrição") + (
                            f" · próximo vencimento {date.fromisoformat(nxt.iloc[0].due_date):%d/%m/%Y}" if not nxt.empty else "")
                        a_, f_, b_ = st.columns([5, 1.7, 1.6], vertical_alignment="center")
                        a_.html(visual.row_html(visual.mark("sell", "icon"), r.person, sub, brl(r.remaining), "falta receber",
                                                badge_html=visual.badge(f"{brl(r.overdue)} em atraso", "late")
                                                if r.overdue > 0.005 else "", badge_below=True))
                        if f_.button("Ver ficha", key=f"emp_fv_{i}", icon=":material/person_search:", use_container_width=True,
                                     help=f"Histórico completo de {r.person}"):
                            person_dialog(r.person, asof)
                        if b_.button("Dar baixa", key=f"emp_sv_{i}", disabled=VIEW is not None, use_container_width=True):
                            receive_dialog({"id": int(r.id), "amount": float(nxt.iloc[0].remaining) if not nxt.empty else 0.0,
                                            "head": f"**{r.person}** · venda: {r.item or 'sem descrição'} · falta {brl(r.remaining)}"})
            if not sales_sched.empty:
                st.subheader("Parcelas a receber")
                item_of = dict(zip(sales["id"], sales["item"]))
                with st.container(border=True, key="emp_vendas_agenda"):
                    visual.rows([visual.row_html(
                        visual.mark("sell", "icon", small=True), r.person,
                        f"vencimento {date.fromisoformat(r.due_date):%d/%m/%Y} · {item_of.get(r.loan_id) or 'venda'} · "
                        f"parcela de {brl(r.amount)}", brl(r.remaining), "em aberto",
                        badge_html=visual.due_badge(date.fromisoformat(r.due_date), asof))
                        for r in sales_sched.sort_values("due_date").itertuples()])
            with st.expander(f"Todas as vendas ({len(sales)}) — tabela para conferir", icon=":material/table_rows:"):
                visual.table(sales.assign(parcelas=[f"{int(v)}x" if pd.notna(v) else "—" for v in sales["installments"]])
                             [["person", "item", "date", "principal", "parcelas", "paid", "remaining", "overdue", "next_due",
                               "note", "closed"]]
                             .rename(columns={"person": "comprador", "item": "o que foi vendido", "date": "data",
                                              "principal": "valor", "paid": "recebido", "remaining": "falta",
                                              "overdue": "atrasado", "next_due": "próx. venc.", "note": "obs",
                                              "closed": "quitada"})
                             .style.format({"valor": brl, "recebido": brl, "falta": brl, "atrasado": brl}),
                             use_container_width=True, hide_index=True)
            if not sales_pays.empty:
                with st.expander(f"Recebimentos de vendas ({len(sales_pays)})", icon=":material/receipt_long:"):
                    visual.listing(sales_pays[["person", "date", "amount", "note"]]
                                 .rename(columns={"person": "comprador", "date": "data", "amount": "valor", "note": "obs"})
                                 .style.format({"valor": brl}), title="{comprador}", value="{valor}", sub=["{data}", "{obs}"], icon=("icon", "person"), use_container_width=True, hide_index=True)
        else:
            st.info("Nenhuma venda registrada.")

        # ---------------- nova venda
        st.subheader("Cadastrar e ajustar")
        with st.expander("Nova venda de produto ou serviço", icon=":material/add_circle:"):
            st.caption("Venda parcelada (ex.: 5x no Pix). As parcelas entram como **previsão de entrada** em 'Quando vou receber' "
                       "e na Previsão. Quando a pessoa fizer o Pix com o **valor de uma parcela**, ela é baixada sozinha.")
            with session() as conn:
                pix_names = {r["name"]: r["match_name"] or "" for r in conn.execute("SELECT name, match_name FROM people")}
            st.session_state.setdefault("sv_n", 1)
            form_, resumo_ = st.columns([3, 2], gap="large")
            with form_:
                visual.step(1, "Quem comprou e o quê")
                sv_who = person_picker("Comprador", "sv_person")
                sv_person = sv_who["name"] if sv_who else ""
                a, b = st.columns(2)
                sv_item = a.text_input("O que foi vendido", key="sv_item", placeholder="ex.: Notebook usado, aula particular")
                sv_total = b.number_input("Valor total da venda (R$)", min_value=0.0, step=50.0, key="sv_total")
                visual.step(2, "Parcelas")
                a, b, c = st.columns(3)
                sv_date = a.date_input("Data da venda", key="sv_date", format="DD/MM/YYYY")
                sv_n = b.number_input("Nº de parcelas", min_value=1, step=1, key="sv_n")
                skey = f"sv_first_{sv_date.isoformat()}"
                if st.session_state.get(skey) is None:
                    st.session_state[skey] = sv_date
                sv_first = c.date_input("1º vencimento", key=skey, format="DD/MM/YYYY",
                                        help="Padrão: o dia da venda (a 1ª parcela é a entrada). Mude se a 1ª parcela for depois.")
                sv_sched = (lo.make_schedule(sv_total, 0.0, "mes", "simples", int(sv_n), sv_first, start=sv_date)
                            if sv_total > 0 else [])
                visual.step(3, "Baixa automática e detalhes (opcional)")
                sv_pix = st.text_input("Nome como aparece no Pix do comprador",
                                       value=pix_names.get(sv_person, ""), key=f"sv_pix_{sv_person}",
                                       help="Em branco = nenhum Pix é casado sozinho; você lança os recebimentos à mão. "
                                            "Só baixa quando o valor do Pix é igual ao de uma parcela em aberto.")
                sv_note = st.text_input("Observação", key="sv_note")
            with resumo_, st.container(border=True, key="sv_resumo"):
                if sv_sched:
                    schedule_summary("Você vai receber no total", sv_sched, sv_total, "Venda sem juros")
                    visual.scope("As parcelas entram em “Parcelas a receber” e na Previsão."
                                 + (" O Pix com o valor exato de uma parcela é baixado sozinho." if sv_pix.strip() else
                                    " Sem nome de Pix, os recebimentos são lançados à mão."))
                else:
                    st.html('<p class="pf-eyebrow">Resumo</p>')
                    visual.scope("Informe o valor da venda para ver aqui a parcela e as datas.")
            missing = (([] if sv_person else ["escolher o comprador"]) + ([] if sv_item.strip() else ["dizer o que foi vendido"])
                       + ([] if sv_total > 0 else ["informar o valor total"]))
            missing_hint(missing)
            if st.button("Registrar venda", type="primary", key="sv_save", disabled=bool(missing) or VIEW is not None):
                with session() as conn:
                    _, sv_person = save_person(conn, sv_who)
                    if sv_pix.strip():
                        conn.execute("UPDATE people SET match_name=? WHERE name=?", (sv_pix.strip(), sv_person))
                    cur = conn.execute(
                        "INSERT INTO loans(person, match_name, date, principal, note, rate, rate_period, compounding, kind, item) "
                        "VALUES (?,?,?,?,?,0,'mes','simples','venda',?)",
                        (sv_person, sv_pix.strip() or None, sv_date.isoformat(), sv_total, sv_note, sv_item.strip()))
                    for due, amt in sv_sched:
                        conn.execute("INSERT INTO loan_schedule(loan_id, due_date, amount) VALUES (?,?,?)",
                                     (cur.lastrowid, due.isoformat(), amt))
                    analytics.match_loan_payments(conn)
                for k in [k for k in st.session_state if k.startswith("sv_")]:
                    del st.session_state[k]
                st.session_state["emp_msg"] = f"Venda de {brl(sv_total)} a {sv_person} registrada."
                st.rerun()

        if not sales_open.empty:
            with st.expander("Lançar recebimento de venda com outro valor", icon=":material/payments:"):
                st.caption("Use quando o valor não é o de uma parcela, ou a pessoa pagou por outro meio. O Pix com o valor "
                           "exato de uma parcela já é baixado sozinho.")
                a, b, c = st.columns(3)
                lab = {f"{r.person} · {r.item} · falta {brl(r.remaining)}": r.id for r in sales_open.itertuples()}
                sale_pick = lab[a.selectbox("Venda", list(lab), key="sr_sale")]
                sr_date = b.date_input("Data do recebimento", key="sr_date", format="DD/MM/YYYY")
                sr_amt = c.number_input("Valor recebido (R$)", min_value=0.0, step=50.0, key="sr_amt")
                if st.button("Registrar recebimento", type="primary", key="sr_save", disabled=sr_amt <= 0):
                    with session() as conn:
                        conn.execute("INSERT INTO loan_payments(loan_id, date, amount, note, directed, order_mode) "
                                     "VALUES (?,?,?,?,1,'antigas')", (sale_pick, sr_date.isoformat(), sr_amt, "manual"))
                    for k in [k for k in st.session_state if k.startswith("sr_")]:
                        del st.session_state[k]
                    st.rerun()

    # ================================================== QUE EU DEVO
    with tab_debt:
        with session() as conn:
            bl, bopen = analytics.bank_loan_status(conn)
        if not bl.empty:
            c1, c2 = st.columns(2)
            c1.metric("Falta pagar ao banco (todos os contratos)", brl(bl["remaining"].sum()))
            c2.metric("Parcelas em aberto", int(bl["installments_left"].sum()))
            if not bopen.empty:
                st.subheader("Próximas parcelas")
                visual.scope("O botão só registra uma parcela que você já pagou no banco: o painel não paga nada.")
                bo = bopen.sort_values("due_date")
                with st.container(border=True, key="emp_banco"):
                    for i, r in enumerate(bo.head(6).itertuples()):
                        if i:
                            st.html('<hr class="pf-sep">')
                        due = date.fromisoformat(r.due_date)
                        a_, b_ = st.columns([6, 1.6], vertical_alignment="center")
                        a_.html(visual.row_html(visual.mark("account_balance", "icon"), r.bank,
                                                f"vencimento {due:%d/%m/%Y} · parcela de {brl(r.amount)}", brl(r.remaining),
                                                "a pagar", badge_html=visual.due_badge(due, today)))
                        if b_.button("Registrar", key=f"emp_bp_{i}", disabled=VIEW is not None, use_container_width=True,
                                     help="Registrar que esta parcela já foi paga"):
                            pay_dialog({"id": int(r.bank_loan_id), "person": r.bank, "due": due, "amount": float(r.remaining)})
                if len(bo) > 6:
                    with st.expander(f"Todas as parcelas em aberto ({len(bo)})", icon=":material/table_rows:"):
                        visual.table(bo[["bank", "due_date", "amount", "remaining"]]
                                     .rename(columns={"bank": "banco", "due_date": "vencimento", "amount": "parcela",
                                                      "remaining": "em aberto"})
                                     .style.format({"parcela": brl, "em aberto": brl}), use_container_width=True,
                                     hide_index=True)
            st.subheader("Contratos")
            show = bl.assign(taxa=[rate_txt(r.rate, r.rate_period, r.compounding) for r in bl.itertuples()])
            visual.listing(show[["bank", "date", "principal", "taxa", "installments", "installments_left", "total", "paid",
                               "remaining", "note"]]
                         .rename(columns={"bank": "banco", "date": "data", "principal": "valor tomado",
                                          "installments": "parcelas", "installments_left": "faltam", "total": "total do contrato",
                                          "paid": "pago", "remaining": "falta pagar", "note": "obs"})
                         .style.format({"valor tomado": brl, "total do contrato": brl, "pago": brl, "falta pagar": brl}),
                         title="{banco}", value="{falta pagar}", value_sub="falta pagar", sub=["contratado em {data}", "tomado {valor tomado}", "{taxa}", "faltam {faltam} de {parcelas} parcelas", "total do contrato {total do contrato}", "pago {pago}", "{obs}"], icon=("icon", "account_balance"), table="os contratos", use_container_width=True, hide_index=True)
        else:
            st.info("Nenhum empréstimo de banco registrado.")

        st.subheader("Cadastrar e ajustar")
        with st.expander("Novo empréstimo no banco", icon=":material/add_circle:"):
            st.session_state.setdefault("bk_n", 12)
            form_, resumo_ = st.columns([3, 2], gap="large")
            with form_:
                visual.step(1, "Contrato")
                a, b = st.columns(2)
                bank = a.text_input("Banco ou financeira", key="bk_bank")
                bdate = b.date_input("Data da contratação", key="bk_date", format="DD/MM/YYYY")
                a, b = st.columns(2)
                bprin = a.number_input("Valor recebido do banco (R$)", min_value=0.0, step=100.0, key="bk_prin")
                bn = b.number_input("Nº de parcelas", min_value=1, step=1, key="bk_n")
                visual.step(2, "Juros")
                brate, bper, bcomp = rate_inputs("bk", "composto")
                visual.step(3, "Parcelas")
                a, b = st.columns(2)
                bkey = f"bk_first_{bdate.isoformat()}"
                if st.session_state.get(bkey) is None:
                    st.session_state[bkey] = (pd.Timestamp(bdate) + pd.DateOffset(months=1)).date()
                bfirst = a.date_input("1º vencimento", key=bkey, format="DD/MM/YYYY")
                binst = b.number_input("Valor da parcela do contrato (opcional)", min_value=0.0, step=10.0, key="bk_inst",
                                       help="Se o contrato diz o valor da parcela, informe: ele vale mais que a taxa. "
                                            "Em branco = calculado pela taxa.")
                bnote = st.text_input("Observação", key="bk_note")
            prev = lo.make_schedule(bprin, brate, bper, bcomp, int(bn), bfirst, binst or None, start=bdate) if bprin > 0 else []
            with resumo_, st.container(border=True, key="bk_resumo"):
                if prev:
                    schedule_summary("Você vai pagar no total", prev, bprin,
                                     "Parcela informada do contrato" if binst else
                                     ("Taxa: " + rate_equiv(brate, bper, bcomp) if brate else "Sem juros informados"),
                                     cost="Juros e custos")
                    visual.scope("O painel só registra o contrato para acompanhar: ele não paga nada ao banco.")
                else:
                    st.html('<p class="pf-eyebrow">Resumo</p>')
                    visual.scope("Informe o valor recebido para ver aqui o total a pagar, a parcela e as datas.")
            missing = ([] if bank.strip() else ["informar o banco"]) + ([] if bprin > 0 else ["informar o valor recebido"])
            missing_hint(missing)
            if st.button("Registrar empréstimo do banco", type="primary", key="bk_save",
                         disabled=bool(missing) or VIEW is not None):
                with session() as conn:
                    conn.execute("INSERT INTO bank_loans(bank, date, principal, rate, rate_period, compounding, installments, "
                                 "first_due, installment_amount, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (bank.strip(), bdate.isoformat(), bprin, brate, bper, bcomp, int(bn), bfirst.isoformat(),
                                  binst or None, bnote))
                for k in [k for k in st.session_state if k.startswith("bk_")]:
                    del st.session_state[k]
                st.session_state["emp_msg"] = f"Empréstimo de {brl(bprin)} no {bank.strip()} registrado."
                st.rerun()

        if not bl.empty and (bl["remaining"] > 0.005).any():
            with st.expander("Registrar pagamento com outro valor ou data", icon=":material/payments:"):
                act = bl[bl["remaining"] > 0.005]
                lab = {f"{r.bank} · {r.date} · falta {brl(r.remaining)}": r.id for r in act.itertuples()}
                a, b, c = st.columns(3)
                pid = lab[a.selectbox("Empréstimo", list(lab), key="bp_loan")]
                pdt = b.date_input("Data do pagamento", key="bp_date", format="DD/MM/YYYY")
                pam = c.number_input("Valor pago (R$)", min_value=0.0, step=10.0, key="bp_amt")
                if st.button("Registrar pagamento", type="primary", key="bp_save", disabled=pam <= 0):
                    with session() as conn:
                        conn.execute("INSERT INTO bank_loan_payments(bank_loan_id, date, amount) VALUES (?,?,?)",
                                     (pid, pdt.isoformat(), pam))
                    for k in [k for k in st.session_state if k.startswith("bp_")]:
                        del st.session_state[k]
                    st.rerun()

# ------------------------------------------------------------------ Carro
elif page == "Carro":
    st.title("Carro")
    with session() as conn:
        car = analytics.car_summary(conn)
    prof = car["profile"]

    # ---- cadastro do carro
    if prof is None:
        st.info("Cadastre o carro para ver o painel dele.")
    with st.expander("Dados do carro" if prof else "Cadastrar o carro", expanded=prof is None):
        with st.form("car_profile"):
            a, b, c = st.columns([2, 2, 1])
            brand = a.text_input("Marca", value=(prof or {}).get("brand", ""))
            model = b.text_input("Modelo", value=(prof or {}).get("model", ""))
            year = c.number_input("Ano", min_value=1980, max_value=date.today().year + 1,
                                  value=(prof or {}).get("year") or date.today().year, step=1)
            if st.form_submit_button("Salvar carro"):
                if not brand.strip() or not model.strip():
                    st.error("Informe marca e modelo.")
                else:
                    with session() as conn:
                        conn.execute(
                            "INSERT INTO car_profile(id, brand, model, year) VALUES (1,?,?,?) "
                            "ON CONFLICT(id) DO UPDATE SET brand=excluded.brand, model=excluded.model, year=excluded.year",
                            (brand.strip(), model.strip(), int(year)))
                    st.rerun()
    if prof is None:
        st.stop()
    st.subheader(f"{prof['brand']} {prof['model']}" + (f" · {prof['year']}" if prof.get("year") else ""))

    # ---- custo por mês: número dominante (soma de partes que o painel já calcula)
    fuel_sp = analytics.spending(df)
    fuel_sp = fuel_sp[fuel_sp["category"] == "Carro - Combustível"] if not fuel_sp.empty else fuel_sp
    fuel_3m = float(fuel_sp[fuel_sp["date"] >= pd.Timestamp.today() - pd.DateOffset(months=3)]["value"].sum()) \
        if not fuel_sp.empty else 0.0
    cost_parts = [("fixos", car.get("fixed_month")), ("depreciação", car.get("depr_month")),
                  ("combustível", fuel_3m / 3 if fuel_3m else None)]
    have = [(n_, float(v_)) for n_, v_ in cost_parts if v_ is not None and not pd.isna(v_) and float(v_) > 0]
    missing = [n_ for n_, _ in cost_parts if n_ not in dict(have)]
    with st.container(border=True, key="car_resumo"):
        visual.hero("Custo por mês (estimativa)", brl(sum(v_ for _, v_ in have)) if have else "—",
                    " + ".join(f"{n_} {brl(v_)}" for n_, v_ in have))
        visual.scope("Fixos: seguro, IPVA e licenciamento do ano ÷ 12. Depreciação: pela tabela FIPE. Combustível: "
                     "média dos últimos 3 meses de gasto em posto. Manutenção e revisão não entram."
                     + (f" Sem dados de: {', '.join(missing)}." if missing else ""))

    # ---- painel: situação atual
    year_now = date.today().year
    ins = car["fixed"][(car["fixed"]["year"] == year_now) & (car["fixed"]["item"] == "seguro")]["amount"] \
        if not car["fixed"].empty else []
    insurance = float(ins.iloc[0]) if len(ins) else None
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Km atual", f"{prof['km_now']:,.0f} km".replace(",", ".") if prof.get("km_now") is not None else "—",
              help=f"Atualizado em {prof['km_now_date']}" if prof.get("km_now_date") else None)
    left = car.get("km_to_service")
    m2.metric("Próxima revisão", f"{prof['next_service_km']:,.0f} km".replace(",", ".") if prof.get("next_service_km") else "—",
              delta=(f"faltam {left:,.0f} km".replace(",", ".") if left is not None and left >= 0
                     else f"passou {-left:,.0f} km".replace(",", ".")) if left is not None else None,
              delta_color="off" if left is None or left >= 0 else "inverse")
    m3.metric("Preço da revisão", brl(prof.get("next_service_price")),
              help=(f"≈ {brl(car['service_per_km'])} por km rodado no intervalo de "
                    f"{car['service_interval']:,.0f} km".replace(",", ".")) if car.get("service_per_km") else
              "O preço por km aparece quando há uma manutenção registrada com odômetro (intervalo entre revisões).")
    m4.metric("Seguro (ano)", brl(insurance), delta=f"{brl(insurance / 12)} / mês" if insurance else None, delta_color="off")
    if car.get("service_per_km"):
        interval_txt = f"{car['service_interval']:,.0f}".replace(",", ".")
        st.caption((f"Revisão custa ≈ **{brl(car['service_per_km'])} / km** "
                    f"({brl(prof['next_service_price'])} ÷ {interval_txt} km desde a última manutenção).").replace("$", "\\$"))

    with st.expander("Atualizar km, revisão e seguro", icon=":material/edit:"):
        with st.form("car_status"):
            a, b = st.columns(2)
            km_now = a.number_input("Km atual (odômetro)", min_value=0.0, step=100.0, value=float(prof.get("km_now") or 0))
            ns_km = b.number_input("Km da próxima revisão", min_value=0.0, step=1000.0,
                                   value=float(prof.get("next_service_km") or 0))
            c, d = st.columns(2)
            ns_price = c.number_input("Preço da próxima revisão (R$)", min_value=0.0, step=50.0,
                                      value=float(prof.get("next_service_price") or 0))
            ins_v = d.number_input(f"Seguro de {year_now} (R$ no ano)", min_value=0.0, step=100.0,
                                   value=float(insurance or 0))
            if st.form_submit_button("Salvar"):
                with session() as conn:
                    conn.execute("UPDATE car_profile SET km_now=?, km_now_date=?, next_service_km=?, next_service_price=? "
                                 "WHERE id=1", (km_now or None, date.today().isoformat() if km_now else None,
                                                ns_km or None, ns_price or None))
                    if ins_v:
                        conn.execute("INSERT OR REPLACE INTO car_fixed(year, item, amount) VALUES (?,?,?)",
                                     (year_now, "seguro", ins_v))
                st.rerun()
    st.divider()
    fuel_card = analytics.spending(df)
    fuel_card = fuel_card[fuel_card["category"] == "Carro - Combustível"] if not fuel_card.empty else fuel_card

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Consumo médio", f"{car['km_l']:.1f} km/L".replace(".", ",") if car.get("km_l") else "—")
    c2.metric("Combustível por km", brl(car.get("fuel_per_km")))
    c3.metric("Fixos por mês", brl(car.get("fixed_month")), help="Seguro + IPVA + licenciamento do ano ÷ 12")
    c4.metric("Depreciação por mês", brl(car.get("depr_month")), help=f"FIPE atual {brl(car.get('fipe_now'))}")
    per_km = sum(v for v in (car.get("fuel_per_km"), car.get("maint_per_km")) if v)
    st.caption((f"Custo variável ≈ **{brl(per_km)} / km** (combustível + manutenção). "
                f"Gasto em posto no cartão (últimos 3 meses): "
                f"{brl(fuel_card[fuel_card['date'] >= pd.Timestamp.today() - pd.DateOffset(months=3)]['value'].sum() if not fuel_card.empty else 0)}.").replace("$", "\\$"))

    ev = car["events"]
    if not ev.empty:
        f = ev[ev["kind"] == "combustivel"].copy()
        if len(f) > 1:
            f["km_l"] = f["odometer"].diff() / f["liters"]
            fig = px.line(f.dropna(subset=["km_l"]), x="date", y="km_l", markers=True,
                          labels={"date": "", "km_l": "km/L"})
            fig.update_traces(line=dict(color=SERIES[0], width=2), marker=dict(size=8))
            fig.update_yaxes(tickprefix="")
            st.subheader("km/L por abastecimento")
            st.plotly_chart(style(fig, 260, month_axis=False, money=False), use_container_width=True)
        st.subheader("Abastecimentos e manutenções")
        evt = ev.sort_values("date", ascending=False)
        evt = evt.assign(kind=evt["kind"].map({"combustivel": "Combustível", "manutencao": "Manutenção",
                                               "outro": "Outro"}).fillna(evt["kind"]),
                         full_tank=[("sim" if f_ == 1 else "não") if pd.notna(l_) else ""
                                    for f_, l_ in zip(evt["full_tank"], evt["liters"])])
        visual.listing(evt.style.format({"amount": brl,
                                       "odometer": lambda v: "" if pd.isna(v) else f"{v:,.0f} km".replace(",", "."),
                                       "liters": lambda v: "" if pd.isna(v) else f"{v:.1f}".replace(".", ",")}, na_rep=""),
                     title="{kind}", value="{amount}", sub=["{date}", "{odometer}", "{liters} L", "tanque cheio: {full_tank}", "{trip}", "{note}"], icon=("icon", "directions_car"), table="os eventos do carro", use_container_width=True, hide_index=True)

    st.subheader("Cadastrar e ajustar")
    with st.expander("Lançar abastecimento, manutenção, custo fixo ou valor da FIPE", icon=":material/add_circle:"):
        a, b, c = st.columns(3)
        with a.form("fuel"):
            st.markdown("**Abastecimento / manutenção**")
            kind = st.selectbox("Tipo", ["combustivel", "manutencao", "outro"],
                                format_func={"combustivel": "Combustível", "manutencao": "Manutenção", "outro": "Outro"}.get)
            d = st.date_input("Data", format="DD/MM/YYYY")
            odo = st.number_input("Odômetro (km)", min_value=0.0, step=1.0)
            liters = st.number_input("Litros", min_value=0.0, step=0.1)
            full = st.checkbox("Tanque cheio", value=True)
            trip = st.selectbox("Uso predominante", ["cidade", "estrada", "misto"])
            amt = st.number_input("Valor (R$)", min_value=0.0, step=1.0)
            note = st.text_input("Obs.")
            if st.form_submit_button("Salvar"):
                with session() as conn:
                    conn.execute("INSERT INTO car_events(date, kind, odometer, liters, full_tank, trip, amount, note) "
                                 "VALUES (?,?,?,?,?,?,?,?)", (d.isoformat(), kind, odo or None, liters or None, int(full),
                                                              trip, amt, note))
                st.rerun()
        with b.form("fixed"):
            st.markdown("**Custos fixos do ano**")
            y = st.number_input("Ano", value=date.today().year, step=1)
            item = st.selectbox("Item", ["seguro", "ipva", "licenciamento", "garagem", "financiamento"])
            v = st.number_input("Valor anual (R$)", min_value=0.0, step=10.0)
            if st.form_submit_button("Salvar"):
                with session() as conn:
                    conn.execute("INSERT OR REPLACE INTO car_fixed(year, item, amount) VALUES (?,?,?)", (int(y), item, v))
                st.rerun()
        with c.form("fipe"):
            st.markdown("**Tabela FIPE**")
            ref = st.text_input("Mês (AAAA-MM)", date.today().strftime("%Y-%m"))
            v = st.number_input("Valor FIPE (R$)", min_value=0.0, step=100.0)
            if st.form_submit_button("Salvar"):
                with session() as conn:
                    conn.execute("INSERT OR REPLACE INTO fipe_history VALUES (?,?)", (ref, v))
                st.rerun()

# ------------------------------------------------------------------ Investimentos
elif page == "Investimentos":
    st.title("Investimentos")
    with session() as conn:
        hold = analytics.latest_holdings(conn)
    if hold.empty:
        st.info("Sem posições. Configure Binance e Pluggy (XP) e sincronize.")
        st.stop()
    ASSET_TYPES = {"CRYPTO": "Cripto", "FIXED_INCOME": "Renda fixa", "MUTUAL_FUND": "Fundos", "EQUITY": "Ações",
                   "STOCK": "Ações", "FUND": "Fundos", "ETF": "ETF", "COE": "COE"}
    TYPE_ICONS = {"Cripto": "currency_bitcoin", "Renda fixa": "lock_clock", "Fundos": "pie_chart", "Ações": "show_chart"}
    hold = hold.assign(classe=hold["asset_type"].map(lambda t: ASSET_TYPES.get(str(t).upper(), "Outros")))
    total = float(hold["value_brl"].sum())
    snaps = sorted(hold["snapshot"].astype(str).unique())
    ref = pd.Timestamp(snaps[-1]).strftime("%d/%m/%Y")

    left, right = st.columns([7, 5], gap="large")
    with left, st.container(border=True, key="inv_total"):
        visual.hero("Total investido", brl(total),
                    f"posição de {ref} · {len(hold)} ativos em {hold['source'].nunique()} instituições")
        st.html('<p class="pf-eyebrow" style="margin-top:.6rem">Alocação por classe</p>')
        by_class = hold.groupby("classe")["value_brl"].sum().sort_values(ascending=False)
        visual.bars([{"label": c, "value": v, "text": brl(v), "sub": f"{100 * v / total:.0f}%",
                      "icon": TYPE_ICONS.get(c, "category"), "kind": "icon"} for c, v in by_class.items()],
                    color=visual.palette()["primary"])
        visual.scope("Valor líquido informado pela corretora (já sem o imposto de um resgate hoje). "
                     "Quanto cada título rendeu está em “Como cada investimento está indo”, abaixo.")
    with right, st.container(border=True, key="inv_inst"):
        st.html('<p class="pf-eyebrow">Por instituição</p>')
        by_src = hold.groupby("source")["value_brl"].agg(["sum", "count"]).sort_values("sum", ascending=False)
        visual.rows([visual.row_html(visual.mark(src), visual.institution_name(src),
                                     f"{int(r['count'])} ativo{'s' if r['count'] > 1 else ''}", brl(r["sum"]),
                                     f"{100 * r['sum'] / total:.0f}% do total") for src, r in by_src.iterrows()])

    investment_details(hold)
    crypto_details()

    st.subheader("Posições")
    for src in by_src.index:
        grp = hold[hold["source"] == src].sort_values("value_brl", ascending=False)
        with st.container(border=True, key=f"inv_pos_{src}"):
            st.html(visual.row_html(visual.mark(src), visual.institution_name(src),
                                    f"posição de {pd.Timestamp(str(grp['snapshot'].iloc[0])).strftime('%d/%m/%Y')}",
                                    brl(grp["value_brl"].sum())))
            lines = []
            for r in grp.itertuples():
                qty = "" if pd.isna(r.quantity) else f" · {r.quantity:,.8g}".replace(",", "X").replace(".", ",").replace("X", ".") + " un."
                lines.append(visual.row_html(visual.mark(TYPE_ICONS.get(r.classe, "category"), "icon", small=True),
                                             r.asset, f"{r.classe}{qty}", brl(r.value_brl),
                                             f"{100 * r.value_brl / total:.1f}% da carteira".replace(".", ",")))
            st.html('<hr class="pf-sep">' + '<hr class="pf-sep">'.join(lines))
    with st.expander("Tabela completa (para conferir)"):
        visual.table(hold[["source", "asset", "classe", "quantity", "price_usd", "value_brl", "snapshot"]]
                     .assign(source=hold["source"].map(visual.institution_name))
                     .rename(columns={"source": "instituição", "asset": "ativo", "quantity": "quantidade",
                                      "price_usd": "preço US$", "value_brl": "valor", "snapshot": "posição de"})
                     .style.format({"valor": brl, "preço US$": "{:,.2f}", "quantidade": "{:,.8g}"}, na_rep="—"),
                     use_container_width=True, hide_index=True)
    fund_links_expander()

# ------------------------------------------------------------------ Sincronizar
elif page == "Sincronizar":
    st.title("Sincronizar")
    st.write("Fontes: **Pluggy** (Inter + XP via Open Finance) · **Binance** (API só leitura) · "
             f"**Contas** (PDF) em `{config.BILLS_DIR / 'entrada'}` · **OFX** em `data/inbox/ofx` (plano B). "
             "A sincronização sempre usa os **dados atuais** e faz o backup automático quando vence.")
    status = {
        "Pluggy": bool(config.PLUGGY_ACCOUNTS),
        "Binance": bool(config.BINANCE_API_KEY),
    }
    st.write(" · ".join(f"{k}: {':material/check_circle: configurado' if v else ':material/radio_button_unchecked: falta no .env'}" for k, v in status.items()))
    a, b = st.columns(2)
    _sjob = syncjob.current()
    if a.button("Sincronizando…" if _sjob and _sjob.running else "Sincronizar tudo", type="primary",
                icon=":material/sync:", disabled=bool(_sjob and _sjob.running)):
        syncjob.start()
        st.rerun()
    if _sjob is not None and _sjob.running:
        _sync_live(detailed=True)
    elif _sjob is not None:
        _secs = int((_sjob.finished - _sjob.started).total_seconds())
        st.caption(f"Última sincronização: terminou às {_sjob.finished:%H:%M} "
                   f"(levou {_secs // 60} min {_secs % 60:02d} s).")
        for name, ok, msg in _sjob.report:
            (st.success if ok else st.error)(f"{name}: {msg}")
        with st.expander("O que aconteceu, passo a passo"):
            _sync_events(_sjob)
    if b.button("Recategorizar tudo (após editar rules.yaml)"):
        with session() as conn:
            st.success(f"{recategorize(conn)} transações recategorizadas")
    ofx_files = st.file_uploader("Extrato/fatura OFX do Inter", type="ofx", accept_multiple_files=True)
    if ofx_files and st.button("Importar OFX"):
        from financas.importers import ofx
        with session() as conn:
            for f in ofx_files:
                p = config.INBOX / "ofx" / f.name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(f.getbuffer())
                st.success(f"{f.name}: {ofx.import_file(conn, p)} transações")
            recategorize(conn, only_missing=True)
            analytics.match_loan_payments(conn)
    with session() as conn:
        logs = pd.read_sql("SELECT at, source, ok, message FROM sync_log ORDER BY id DESC LIMIT 50", conn)
    st.subheader("Histórico")
    visual.listing(logs.assign(at=[f"{t:%d/%m/%Y %H:%M}" if (t := local_time(v)) else str(v) for v in logs["at"]]), title="{source}", sub=["{at}", "{message}"], icon=("icon", "sync"), badge=lambda row: visual.badge("Deu certo", "ok") if row.get("ok") in ("1", "True") else visual.badge("Falhou", "late"), table="o histórico", use_container_width=True, hide_index=True)

# ------------------------------------------------------------------ Configurações
elif page == "Configurações":
    st.title("Configurações")
    with db_session() as conn:  # preferências sempre dos dados atuais, mesmo vendo um backup
        theme = settings.get(conn, "theme")
        hours = backup.interval_h(conn)
        due = backup.next_due(conn)

    checks_setting()
    categories_panel()

    st.subheader("Aparência")
    new_theme = st.radio("Tema", list(settings.THEMES), index=list(settings.THEMES).index(theme),
                         format_func=settings.THEMES.get, horizontal=True)
    st.caption("Vale para todos que usam este painel. \"Seguir o sistema\" usa o tema do computador ou celular.")
    if new_theme != theme:
        with db_session() as conn:
            settings.set_(conn, "theme", new_theme)
        res = apply_theme(new_theme)
        if res is None:
            st.warning(f"O arquivo `{THEME_FILE}` tem configuração própria; o tema não foi alterado.")
        else:
            st.info("Aplicando o tema…")
            reload_page()
            st.stop()

    st.subheader("Atualizações")
    with db_session() as conn:
        chk = settings.get(conn, "update_check") == "1"
    new_chk = st.toggle("Avisar quando houver versão nova", value=chk)
    st.caption("Consulta o GitHub no máximo a cada 6 horas e não envia nenhum dado seu. "
               "Atualizar continua sendo manual: veja \"Como atualizar\" no README.")
    if new_chk != chk:
        with db_session() as conn:
            settings.set_(conn, "update_check", "1" if new_chk else "0")
        st.rerun()

    st.subheader("Conexões")
    from financas import connections
    visual.notes(None, [
        f"As chaves ficam no arquivo `{config.ENV_FILE.name}` desta instalação, nunca no banco nem no backup.",
        "Depois de salvas, elas não são mostradas de novo.",
        "Só é salvo o que passar no teste, que faz apenas consultas de leitura.",
        "**Atenção:** quem abre este painel pode trocar as chaves. Num servidor compartilhado, o painel vai precisar de senha.",
    ])
    for src in connections.SOURCES:
        cur = connections.current(src)
        with st.expander(f"{src.name} · {'conectado' if connections.is_configured(src) else 'não conectado'}", icon=':material/check_circle:' if connections.is_configured(src) else ':material/radio_button_unchecked:'):
            st.markdown(src.how_to)
            with st.form(f"conn_{src.id}"):
                typed = {}
                for f in src.fields:
                    if f.secret:
                        typed[f.key] = st.text_input(f.label, type="password", help=f.help, placeholder=(
                            "•••••• salvo — deixe vazio para manter" if cur[f.key] else "cole aqui"))
                    else:
                        typed[f.key] = st.text_input(f.label, value=cur[f.key], help=f.help)
                c1, c2 = st.columns(2)
                do_test = c1.form_submit_button("Testar conexão")
                do_save = c2.form_submit_button("Testar e salvar", type="primary")
            if do_test or do_save:
                vals = connections.merged(src, typed)
                missing = [f.label for f in src.fields if f.key in src.required and not vals[f.key]]
                if missing:
                    st.error("Falta preencher: " + ", ".join(missing))
                else:
                    try:
                        with st.spinner("Consultando…"):
                            msg = src.test(vals)
                    except Exception as e:  # noqa: BLE001 — mostrar o motivo em vez de quebrar a página
                        st.error(f"Não funcionou: {e}")
                        if do_save:
                            st.warning("Nada foi salvo.")
                    else:
                        st.success(msg.replace("$", "\\$"))
                        if do_save:
                            changed = connections.save(src, typed)
                            labels = {f.key: f.label for f in src.fields}
                            st.success("Salvo: " + ", ".join(labels[k] for k in changed) if changed
                                       else "Nada mudou — as chaves salvas continuam valendo.")

    st.subheader("Backup")
    choices = settings.BACKUP_CHOICES
    new_hours = st.selectbox("Backup automático", list(choices), format_func=choices.get,
                             index=list(choices).index(hours) if hours in choices else list(choices).index(24))
    if new_hours != hours:
        with db_session() as conn:
            settings.set_(conn, "backup_interval_h", new_hours)
        st.rerun()
    if due is None:
        st.caption("Backup automático desligado — use o botão abaixo quando quiser.")
    else:
        when = "na próxima vez que o painel abrir ou a sincronização rodar" if due <= datetime.now() else f"a partir de {due:%d/%m/%Y %H:%M}"
        visual.notes(None, [
            f"O próximo backup automático é feito {when}.",
            "Ele acontece quando o painel abre ou a sincronização roda (no servidor, a cada 6 h).",
            f"Ficam os {backup.KEEP_AUTO} automáticos mais recentes; os manuais nunca são apagados sozinhos.",
        ])
    if st.button("Fazer backup agora", type="primary", icon=":material/save:"):
        made = backup.make("manual")
        st.success(f"Backup criado: {made.name}")

    items = backup.list_backups()
    if not items:
        st.info("Nenhum backup ainda.")
    else:
        visual.table(pd.DataFrame({"Data": [f"{b['created']:%d/%m/%Y %H:%M}" for b in items],
                                   "Tipo": ["Manual" if b["kind"] == "manual" else "Automático" for b in items],
                                   "Tamanho": [f"{b['size'] / 1e6:.1f} MB" if b["size"] >= 1e6 else f"{b['size'] / 1e3:.0f} KB"
                                               for b in items]}),
                     use_container_width=True, hide_index=True, height=min(35 * (len(items) + 1) + 3, 300))
        sel = st.selectbox("Escolha um backup", items, format_func=backup_label)
        c1, c2 = st.columns(2)
        c1.download_button("Baixar (.zip)", icon=":material/download:", data=sel["path"].read_bytes(), file_name=sel["path"].name,
                           mime="application/zip", help="Guarde onde quiser: pendrive, nuvem, e-mail.")
        c2.button("Ver estes dados no painel", icon=":material/visibility:", on_click=lambda: st.session_state.update(view=f"Backup de {backup_label(sel)}"),
                  help="O painel inteiro passa a mostrar os números daquele dia, somente leitura.")
        st.caption(f"Pasta dos backups: `{backup.backup_dir()}`")
