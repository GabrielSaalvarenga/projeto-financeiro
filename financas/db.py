"""Banco SQLite local — fonte única dos dados consumidos.

Tudo aqui é leitura/registro. Nenhuma tabela representa uma ordem de pagamento.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            TEXT PRIMARY KEY,          -- id externo (Pluggy) ou 'ofx:<conta>'
    source        TEXT NOT NULL,             -- pluggy | ofx | manual
    institution   TEXT,
    name          TEXT,
    type          TEXT,                      -- BANK | CREDIT | INVESTMENT
    balance       REAL,
    balance_date  TEXT,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS transactions (
    id                 TEXT PRIMARY KEY,     -- id externo estável (dedupe)
    account_id         TEXT REFERENCES accounts(id),
    source             TEXT NOT NULL,
    date               TEXT NOT NULL,        -- AAAA-MM-DD
    description        TEXT,
    amount             REAL NOT NULL,        -- negativo = saída, positivo = entrada
    category           TEXT,                 -- categoria final (regras > origem)
    source_category    TEXT,                 -- categoria que veio da origem
    counterparty       TEXT,                 -- pagador/recebedor (Pix)
    counterparty_ispb  TEXT,                 -- código (ISPB) do banco do outro lado do Pix/TED
    payment_method     TEXT,                 -- PIX | TED | BOLETO | CARD ...
    installment_number INTEGER,
    total_installments INTEGER,
    raw                TEXT,                 -- JSON original, para reprocessar
    manual_category    TEXT,                 -- correção do usuário só para este lançamento (vence tudo)
    tag                TEXT,                 -- subdivisão livre (ex.: viagem 'Capitólio 2025')
    product            TEXT,                 -- produto comprado, vindo de product_links (ex.: 'Projetor XGIMI')
    comment            TEXT,                 -- comentário escrito pelo dono (observação livre; o sync não mexe)
    person_id          INTEGER               -- ficha da pessoa (people.id): de quem recebi / a quem paguei em dinheiro
);
CREATE INDEX IF NOT EXISTS ix_tx_date ON transactions(date);

CREATE TABLE IF NOT EXISTS card_bills (
    id          TEXT PRIMARY KEY,
    account_id  TEXT,
    due_date    TEXT,
    total       REAL,
    minimum     REAL,
    raw         TEXT
);

CREATE TABLE IF NOT EXISTS utility_bills (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    provider     TEXT NOT NULL,              -- cemig | cesama | ...
    ref_month    TEXT NOT NULL,              -- AAAA-MM
    due_date     TEXT,
    amount       REAL,
    consumption  REAL,
    unit         TEXT,                       -- kWh | m3
    file         TEXT,
    issue_date   TEXT,
    paid_date    TEXT,
    days         INTEGER,                    -- dias de leitura
    tariff_untaxed REAL,                     -- R$/unidade sem impostos
    energy_value REAL,                       -- valor do consumo com impostos (sem iluminação/taxas)
    icms         REAL,
    pis          REAL,
    cofins       REAL,
    taxes_total  REAL,
    public_lighting REAL,
    flag         TEXT,                       -- bandeira tarifária
    flag_value   REAL,
    other_fees   REAL,                       -- multa, juros, créditos (negativo = crédito)
    note         TEXT,
    details      TEXT,                       -- JSON com tudo que foi lido da fatura
    UNIQUE(provider, ref_month)
);

CREATE TABLE IF NOT EXISTS holdings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot    TEXT NOT NULL,               -- AAAA-MM-DD
    source      TEXT NOT NULL,               -- binance | xp | ...
    asset       TEXT NOT NULL,
    asset_type  TEXT,                        -- CRYPTO | FIXED_INCOME | STOCK | FUND ...
    quantity    REAL,
    price_usd   REAL,
    value_brl   REAL NOT NULL,
    raw         TEXT,                        -- registro da corretora (Pluggy): taxa, aplicado, impostos…
    UNIQUE(snapshot, source, asset)
);

CREATE TABLE IF NOT EXISTS loans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    person      TEXT NOT NULL,
    match_name  TEXT,                        -- trecho do nome no Pix recebido
    date        TEXT NOT NULL,
    principal   REAL NOT NULL,
    note        TEXT,
    transaction_id TEXT,                     -- Pix de saída que originou o empréstimo
    closed      INTEGER DEFAULT 0,
    rate        REAL DEFAULT 0,              -- taxa por período, em fração (0.013 = 1,3%); 0 = sem juros
    rate_period TEXT DEFAULT 'mes',          -- mes | ano
    compounding TEXT DEFAULT 'simples',      -- simples | composto
    kind        TEXT DEFAULT 'emprestimo',   -- emprestimo | venda (venda parcelada de produto/serviço, sem juros)
    item        TEXT                         -- o que foi vendido (só kind='venda')
);

CREATE TABLE IF NOT EXISTS people (          -- ficha única de pessoas: entradas, saídas, vendas e empréstimos (pessoas.py)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    match_name  TEXT                         -- trecho do nome no Pix (opcional)
);

CREATE TABLE IF NOT EXISTS cheques (          -- cheques recebidos (cheques.py); opcional, ver settings.cheques_on
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_id       TEXT NOT NULL UNIQUE,        -- a entrada, em transactions
    amount      REAL NOT NULL,
    received    TEXT NOT NULL,
    person_id   INTEGER NOT NULL,            -- quem me deu
    issuer_id   INTEGER,                     -- quem emitiu (NULL = a mesma pessoa)
    bank        TEXT,
    number      TEXT,                        -- número do cheque; nunca o da conta
    issued      TEXT NOT NULL,               -- data de emissão escrita no cheque: dela contam os prazos
    good_for    TEXT,                        -- "bom para" combinado
    same_place  INTEGER,                     -- 1 = mesma praça do banco (30 dias) | 0 = outra (60) | NULL = não sei
    can_pass    INTEGER NOT NULL DEFAULT 1,  -- 0 = "não à ordem" ou só para quem está no cheque
    endorsed    INTEGER NOT NULL DEFAULT 0,  -- já veio assinado no verso
    note        TEXT,
    status      TEXT NOT NULL,               -- guardado | repassado | depositado | devolvido | encerrado
    payment_id  TEXT,                        -- repassado: o gasto, em transactions
    deposited   TEXT,
    cleared     INTEGER NOT NULL DEFAULT 0,  -- 1 = depositado em conta que não está no app
    bank_tx_id  TEXT,                        -- crédito do depósito no extrato do banco
    returned    TEXT,
    reason      TEXT,
    return_tx_id TEXT,                       -- débito da devolução no extrato do banco
    income_category TEXT                     -- categoria da entrada antes da devolução
);

CREATE TABLE IF NOT EXISTS cheque_payments (  -- gasto pago com cheque
    tx_id TEXT PRIMARY KEY,
    cash  REAL NOT NULL                      -- parte em dinheiro: negativo = completei; positivo = troco que recebi
);

CREATE TABLE IF NOT EXISTS cheque_events (    -- por quem o cheque passou
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    cheque_id INTEGER NOT NULL,
    date      TEXT NOT NULL,
    kind      TEXT NOT NULL,                 -- recebido | repassado | depositado | devolvido | voltou | encerrado
    person_id INTEGER,
    tx_id     TEXT,
    note      TEXT,
    before    TEXT                           -- JSON: estado do cheque antes deste passo, para desfazer
);

CREATE TABLE IF NOT EXISTS bank_loans (      -- empréstimos que EU devo (banco/financeira)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bank        TEXT NOT NULL,
    date        TEXT NOT NULL,
    principal   REAL NOT NULL,
    rate        REAL DEFAULT 0,
    rate_period TEXT DEFAULT 'mes',
    compounding TEXT DEFAULT 'composto',
    installments INTEGER NOT NULL,
    first_due   TEXT NOT NULL,
    installment_amount REAL,                 -- parcela do contrato (vazio = calculada pela taxa)
    note        TEXT
);

CREATE TABLE IF NOT EXISTS bank_loan_payments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_loan_id INTEGER NOT NULL REFERENCES bank_loans(id) ON DELETE CASCADE,
    date        TEXT NOT NULL,
    amount      REAL NOT NULL,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS loan_schedule (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id   INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    due_date  TEXT NOT NULL,
    amount    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS loan_payments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id         INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    date            TEXT NOT NULL,
    amount          REAL NOT NULL,
    transaction_id  TEXT UNIQUE,             -- Pix casado automaticamente
    note            TEXT,
    directed        INTEGER DEFAULT 1,       -- 1: abate só o loan_id; 0: baixa os empréstimos da pessoa (loan_id = referência)
    order_mode      TEXT DEFAULT 'antigas'   -- antigas | recentes (só quando directed=0)
);

CREATE TABLE IF NOT EXISTS car_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    date      TEXT NOT NULL,
    kind      TEXT NOT NULL,                 -- combustivel | manutencao | outro
    odometer  REAL,
    liters    REAL,
    full_tank INTEGER DEFAULT 1,
    trip      TEXT,                          -- cidade | estrada | misto
    amount    REAL NOT NULL,
    note      TEXT
);

CREATE TABLE IF NOT EXISTS car_fixed (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    year      INTEGER NOT NULL,
    item      TEXT NOT NULL,                 -- seguro | ipva | licenciamento | ...
    amount    REAL NOT NULL,
    UNIQUE(year, item)
);

CREATE TABLE IF NOT EXISTS car_profile (        -- o carro (uma linha só, id=1) e a situação atual dele
    id                 INTEGER PRIMARY KEY CHECK (id = 1),
    brand              TEXT NOT NULL,
    model              TEXT NOT NULL,
    year               INTEGER,
    km_now             REAL,                     -- odômetro atual
    km_now_date        TEXT,
    next_service_km    REAL,                     -- odômetro em que a próxima revisão vence
    next_service_price REAL                      -- preço previsto da próxima revisão
);

CREATE TABLE IF NOT EXISTS fipe_history (
    ref_month TEXT PRIMARY KEY,              -- AAAA-MM
    value     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS other_income (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,          -- ex.: 'Vale-alimentação (Flash)'
    amount    REAL NOT NULL,                 -- valor mensal fixo
    day       INTEGER,                       -- dia do mês em que cai
    category  TEXT NOT NULL DEFAULT 'Salário',
    active    INTEGER NOT NULL DEFAULT 1,
    note      TEXT
);

CREATE TABLE IF NOT EXISTS product_links (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product    TEXT NOT NULL,                -- nome do produto
    pattern    TEXT,                         -- loja (nome normalizado); com amount, vale para toda parcela igual
    amount     REAL,                         -- valor da compra/parcela (positivo)
    tx_id      TEXT,                         -- ou um lançamento específico
    category   TEXT DEFAULT 'Compra de produtos',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    purchase_key TEXT,                       -- uma compra inteira (todas as parcelas); ver categorize.purchase_key
    store      TEXT,                         -- loja/local, como o dono quer ler ("Mercado Livre", "FNAC Lisboa")
    channel    TEXT,                         -- Online | Loja física | Particular
    cancelled  INTEGER DEFAULT 0             -- 1 = compra cancelada e estornada: fora dos gastos
);

CREATE TABLE IF NOT EXISTS category_changes (   -- histórico das correções de categoria (ver correcoes.py)
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT DEFAULT CURRENT_TIMESTAMP, kind TEXT NOT NULL, tx_id TEXT,
    label TEXT, pattern TEXT, old_category TEXT, old_manual TEXT, old_rule TEXT, new_category TEXT, extra TEXT,
    undone_at TEXT
);

CREATE TABLE IF NOT EXISTS categories (       -- só as criadas pelo dono e as já desativadas (ver categorias.py)
    name       TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,                -- saida | entrada | neutra
    active     INTEGER NOT NULL DEFAULT 1,
    custom     INTEGER NOT NULL DEFAULT 0,   -- 1 = criada pelo dono
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS category_keep (    -- lançamentos que já existiam quando a categoria foi desativada
    category TEXT NOT NULL,
    tx_id    TEXT NOT NULL,
    PRIMARY KEY (category, tx_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS user_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern    TEXT NOT NULL UNIQUE,         -- nome normalizado (sem acento, minúsculo)
    category   TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (           -- preferências do painel (tema, recorrência do backup)
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT DEFAULT CURRENT_TIMESTAMP,
    source    TEXT,
    ok        INTEGER,
    message   TEXT
);

-- Binance (só leitura): histórico para preço médio, lucro, aportes e imposto de renda
CREATE TABLE IF NOT EXISTS crypto_trades (       -- compras e vendas no spot (GET /api/v3/myTrades)
    id               TEXT PRIMARY KEY,           -- "<par>:<tradeId>"
    symbol           TEXT NOT NULL,              -- BTCUSDT
    base             TEXT NOT NULL,              -- BTC
    quote            TEXT NOT NULL,              -- USDT
    trade_id         INTEGER NOT NULL,
    time             TEXT NOT NULL,              -- AAAA-MM-DD HH:MM:SS (UTC)
    is_buyer         INTEGER NOT NULL,           -- 1 = comprou a moeda base
    qty              REAL NOT NULL,
    price            REAL NOT NULL,
    quote_qty        REAL NOT NULL,
    commission       REAL,
    commission_asset TEXT
);
CREATE TABLE IF NOT EXISTS crypto_fiat (          -- depósitos e saques em reais (GET /sapi/v1/fiat/orders)
    order_no  TEXT PRIMARY KEY,
    kind      TEXT NOT NULL,                      -- deposito | saque
    time      TEXT NOT NULL,
    amount    REAL NOT NULL,                      -- valor do pedido
    fee       REAL,
    currency  TEXT,
    method    TEXT,
    status    TEXT
);
CREATE TABLE IF NOT EXISTS crypto_prices (        -- fechamento diário (público: /api/v3/klines)
    symbol TEXT NOT NULL,
    day    TEXT NOT NULL,                         -- AAAA-MM-DD (UTC)
    close  REAL NOT NULL,
    PRIMARY KEY (symbol, day)
);
"""


BUSY_TIMEOUT_S = 30  # quanto uma gravação espera outra terminar antes de dar "database is locked"


def connect(path: Path | str = DB_PATH, autocommit: bool = False) -> sqlite3.Connection:
    """`autocommit`: cada comando grava na hora e solta o banco (a sincronização usa, para não segurar
    o banco enquanto espera a internet)."""
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None if autocommit else "")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL: as telas leem enquanto a sincronização grava (fica gravado no arquivo; vale para as próximas aberturas)
    if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")  # seguro com WAL, e não força o disco a cada lançamento
    return conn


@contextmanager
def session(path: Path | str = DB_PATH, readonly: bool = False, autocommit: bool = False):
    """Conexão com o banco. `readonly` (visualizar um backup): sem criar tabelas e sem gravar nada."""
    if readonly:
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    else:
        conn = connect(path, autocommit)
    try:
        if not readonly:
            conn.executescript(SCHEMA)
            _migrate(conn)
        yield conn
        if not readonly:
            conn.commit()
    finally:
        conn.close()


UTILITY_EXTRA = ("issue_date TEXT", "paid_date TEXT", "days INTEGER", "tariff_untaxed REAL", "energy_value REAL",
                 "icms REAL", "pis REAL", "cofins REAL", "taxes_total REAL", "public_lighting REAL", "flag TEXT",
                 "flag_value REAL", "other_fees REAL", "note TEXT", "details TEXT")


def _migrate(conn: sqlite3.Connection) -> None:
    """Adiciona colunas novas em bancos criados por versões anteriores."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(transactions)")}
    if "manual_category" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN manual_category TEXT")
    if "counterparty_ispb" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN counterparty_ispb TEXT")
    if "tag" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN tag TEXT")
    if "product" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN product TEXT")
    if "comment" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN comment TEXT")
    for col in ("product_link_id INTEGER", "purchase_key TEXT", "person_id INTEGER"):
        if col.split()[0] not in cols:
            conn.execute(f"ALTER TABLE transactions ADD COLUMN {col}")
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(product_links)")}
    for col in ("purchase_key TEXT", "store TEXT", "channel TEXT", "cancelled INTEGER DEFAULT 0"):
        if col.split()[0] not in pcols:
            conn.execute(f"ALTER TABLE product_links ADD COLUMN {col}")
    acols = {r["name"] for r in conn.execute("PRAGMA table_info(accounts)")}
    for col in ("credit_limit REAL", "available_limit REAL", "bill_due_date TEXT", "force_category TEXT", "owner TEXT"):
        if col.split()[0] not in acols:
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {col}")
    for table, new in (("loans", ("rate REAL DEFAULT 0", "rate_period TEXT DEFAULT 'mes'",
                                  "compounding TEXT DEFAULT 'simples'", "kind TEXT DEFAULT 'emprestimo'", "item TEXT")),
                       ("loan_payments", ("directed INTEGER DEFAULT 1", "order_mode TEXT DEFAULT 'antigas'"))):
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in new:
            if col.split()[0] not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    # só grava se faltar alguém: um INSERT, mesmo sem inserir nada, pede o banco para gravação e esperava
    # a sincronização terminar (abrir outra aba durante a sincronização dava "database is locked")
    if conn.execute("SELECT 1 FROM loans WHERE person NOT IN (SELECT name FROM people) LIMIT 1").fetchone():
        conn.execute("INSERT OR IGNORE INTO people(name, match_name) "
                     "SELECT person, MAX(match_name) FROM loans GROUP BY person")
    if "raw" not in {r["name"] for r in conn.execute("PRAGMA table_info(holdings)")}:
        conn.execute("ALTER TABLE holdings ADD COLUMN raw TEXT")
    ucols = {r["name"] for r in conn.execute("PRAGMA table_info(utility_bills)")}
    for col in UTILITY_EXTRA:
        if col.split()[0] not in ucols:
            conn.execute(f"ALTER TABLE utility_bills ADD COLUMN {col}")
    from . import produtos  # aqui para não criar import circular
    produtos.migrate(conn)
    # 0.15.0, uma vez só: os saques que já estavam no banco (em "Outros") passam a ser reconhecidos
    if not conn.execute("SELECT 1 FROM settings WHERE key='saques_v1'").fetchone():
        if conn.execute("SELECT 1 FROM transactions LIMIT 1").fetchone():
            from .categorize import recategorize
            recategorize(conn)
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('saques_v1', '1')")
        # o controle começa no mês corrente: um ano de extrato não vira uma fila de saques antigos a explicar
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('cash_since', ?)",
                     (datetime.now().date().replace(day=1).isoformat(),))


def local_time(value) -> datetime | None:
    """Hora gravada pelo banco (CURRENT_TIMESTAMP é sempre UTC) no horário deste computador.
    Sem isso, uma sincronização às 11:10 em Brasília aparecia como 14:10."""
    if value is None or str(value).strip() == "":
        return None
    try:
        t = datetime.fromisoformat(str(value).strip().replace(" ", "T"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone().replace(tzinfo=None)


def log_sync(conn: sqlite3.Connection, source: str, ok: bool, message: str) -> None:
    conn.execute("INSERT INTO sync_log(source, ok, message) VALUES (?,?,?)", (source, int(ok), message))
