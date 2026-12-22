"""Orquestra todas as coletas. Cada fonte falha sozinha sem derrubar as outras.

No painel a sincronização roda em segundo plano (`start`): dá para trocar de tela enquanto ela trabalha,
e o andamento (inclusive "a Pluggy está instável, tentando de novo") fica em `current().events`.
"""
from __future__ import annotations

import logging
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from . import analytics, backup, config
from .categorize import propagate_installment_tags, recategorize
from .db import log_sync, session

LOG = logging.getLogger("financas.sync")

Notify = Callable[[str, str], None]  # (mensagem, nível: info | warn | ok)


def run_all(notify: Notify | None = None) -> list[tuple[str, bool, str]]:
    # aqui dentro: o leitor de PDF/OFX é pesado e o painel importa este módulo ao abrir
    from .connectors import binance, pluggy
    from .importers import bills_folder, ofx

    say = notify or (lambda msg, level="info": None)
    report = []
    # autocommit: cada gravação solta o banco na hora; as telas não ficam esperando enquanto a coleta
    # aguarda a resposta da Pluggy/Binance pela internet
    with session(autocommit=True) as conn:
        for name, fn in (("pluggy", lambda c: pluggy.sync_all(c, notify=notify)),
                         ("binance", lambda c: [("binance", True, binance.sync(c))])):
            if name == "binance":
                say("Binance: buscando saldos e histórico…", "info")
            try:
                report.extend(fn(conn))
            except Exception as e:  # noqa: BLE001 — registrar e seguir
                LOG.exception("Falha ao sincronizar %s", name)
                log_sync(conn, name, False, str(e))
                report.append((name, False, str(e)))
            conn.commit()

        ofx_dir = config.INBOX / "ofx"
        done = ofx_dir / "processados"
        for f in sorted(ofx_dir.glob("*.ofx")):
            say(f"Importando o OFX {f.name}…", "info")
            try:
                n = ofx.import_file(conn, f)
                done.mkdir(exist_ok=True)
                shutil.move(str(f), done / f.name)
                report.append(("ofx", True, f"{f.name}: {n}"))
            except Exception as e:  # noqa: BLE001
                LOG.exception("Falha ao importar o OFX %s", f.name)
                report.append(("ofx", False, f"{f.name}: {e}"))

        say("Lendo as contas de consumo (PDF)…", "info")
        for r in bills_folder.import_folder(conn, config.BILLS_DIR):
            report.append((r["provider"] or "contas", r["ok"], f"{r['file']}: {r['message']}"))

        say("Organizando categorias e empréstimos…", "info")
        recategorize(conn, only_missing=True)
        propagate_installment_tags(conn)
        n = analytics.match_loan_payments(conn)
        if n:
            report.append(("empréstimos", True, f"{n} pagamento(s) casado(s) por Pix"))
    try:  # depois de gravar tudo: o backup do dia já pega a coleta de hoje
        made = backup.auto()
        if made:
            report.append(("backup", True, made.name))
    except Exception as e:  # noqa: BLE001
        LOG.exception("Falha no backup automático")
        report.append(("backup", False, str(e)))
    return report


# ------------------------------------------------------------------ em segundo plano (painel)
@dataclass
class Job:
    id: int
    started: datetime = field(default_factory=datetime.now)
    finished: datetime | None = None
    events: list[tuple[datetime, str, str]] = field(default_factory=list)  # (quando, nível, mensagem)
    report: list[tuple[str, bool, str]] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return self.finished is None

    def add(self, msg: str, level: str = "info") -> None:
        self.events.append((datetime.now(), level, msg))

    @property
    def last(self) -> tuple[datetime, str, str] | None:
        return self.events[-1] if self.events else None


_lock = threading.Lock()
_job: Job | None = None


def current() -> Job | None:
    """A sincronização em andamento ou a última que terminou (desde que o app abriu)."""
    return _job


def start() -> Job:
    """Começa a sincronizar em segundo plano. Se já houver uma rodando, devolve essa (não duplica)."""
    global _job
    with _lock:
        if _job is not None and _job.running:
            return _job
        job = Job(id=(_job.id + 1) if _job else 1)
        _job = job
    job.add("Começando a sincronização…")

    def work() -> None:
        try:
            job.report = run_all(notify=job.add)
        except Exception as e:  # noqa: BLE001 — a tela precisa saber que acabou, mesmo com erro
            LOG.exception("Falha inesperada na sincronização")
            job.report = [("sincronização", False, str(e))]
        finally:
            ok = all(r[1] for r in job.report)
            job.add("Sincronização concluída." if ok else "Sincronização concluída, com avisos.", "ok" if ok else "warn")
            job.finished = datetime.now()

    threading.Thread(target=work, name="sincronizar", daemon=True).start()
    return job
