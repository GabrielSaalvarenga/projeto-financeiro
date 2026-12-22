"""Sincronização: trocar de tela no meio não trava o banco; Pluggy instável é tentada de novo, avisando a tela."""
import sqlite3
import threading
import time

import pytest
import requests

from financas import config, db
from financas import sync as syncjob
from financas.connectors import pluggy


def test_opening_a_screen_does_not_wait_for_a_sync_that_is_writing(tmp_path, monkeypatch):
    path = tmp_path / "f.db"
    with db.session(path) as conn:
        conn.execute("INSERT INTO loans(person, principal, date) VALUES ('Ana', 100, '2026-01-01')")
    with db.session(path):  # a próxima abertura cadastra a pessoa (aí já não falta ninguém)
        pass
    writer = db.connect(path)
    writer.execute("INSERT INTO sync_log(source, ok, message) VALUES ('pluggy', 1, 'gravando')")  # segura o banco
    monkeypatch.setattr(db, "BUSY_TIMEOUT_S", 0.2)
    try:
        with db.session(path) as conn:  # o que toda tela faz ao abrir
            assert conn.execute("SELECT name FROM people").fetchall()[0][0] == "Ana"
    finally:
        writer.rollback()
        writer.close()


def test_database_uses_wal(tmp_path):
    with db.session(tmp_path / "f.db") as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error", response=self)


@pytest.fixture
def no_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(pluggy.time, "sleep", waits.append)
    return waits


def test_pluggy_502_is_retried_and_the_screen_is_told(no_sleep):
    answers = iter([FakeResp(502), FakeResp(200, {"ok": 1})])
    said = []
    pluggy._ctx.notify = lambda msg, level: said.append((level, msg))
    try:
        assert pluggy._request(lambda: next(answers)).json() == {"ok": 1}
    finally:
        pluggy._ctx.notify = None
    assert no_sleep == [5]
    assert said[0][0] == "warn" and "erro 502" in said[0][1] and "tentativa 2 de 3" in said[0][1]
    assert said[-1][0] == "ok"


def test_timeout_is_retried(no_sleep):
    calls = []

    def send():
        calls.append(1)
        if len(calls) == 1:
            raise requests.Timeout("lento")
        return FakeResp(200)

    pluggy._request(send)
    assert len(calls) == 2


def test_client_errors_are_not_retried(no_sleep):
    with pytest.raises(requests.HTTPError):
        pluggy._request(lambda: FakeResp(401))
    assert no_sleep == []


def test_gives_up_after_three_tries_with_a_clear_message(no_sleep, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    for k in ("PLUGGY_2_CLIENT_ID", "PLUGGY_2_CLIENT_SECRET", "PLUGGY_2_ITEM_IDS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PLUGGY_CLIENT_ID", "id")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "s")
    monkeypatch.setenv("PLUGGY_ITEM_IDS", "i1")
    monkeypatch.setattr(config, "PLUGGY_ACCOUNTS", [])  # volta ao que era no fim do teste
    config.load_connections()
    calls = []
    monkeypatch.setattr(pluggy.requests, "post", lambda *a, **k: calls.append(1) or FakeResp(502))
    said = []
    with db.session(tmp_path / "f.db") as conn:
        report = pluggy.sync_all(conn, notify=lambda m, lvl: said.append(m))
    assert len(calls) == 3 and no_sleep == [5, 15]
    name, ok, msg = report[0]
    assert not ok and "instável (erro 502)" in msg and "tentei 3 vezes" in msg
    assert sum("Tentando de novo" in m for m in said) == 2


def test_background_job_reports_progress_and_does_not_run_twice(monkeypatch):
    gate = threading.Event()

    def fake_run_all(notify):
        notify("Pluggy: lendo Inter…", "info")
        gate.wait(5)
        return [("pluggy", True, "10 transações")]

    monkeypatch.setattr(syncjob, "run_all", fake_run_all)
    monkeypatch.setattr(syncjob, "_job", None)
    job = syncjob.start()
    assert syncjob.start() is job  # segundo clique não começa outra
    for _ in range(100):
        if job.last and "Inter" in job.last[2]:
            break
        time.sleep(0.01)
    assert job.running and job.last[2] == "Pluggy: lendo Inter…"
    gate.set()
    for _ in range(500):
        if not job.running:
            break
        time.sleep(0.01)
    assert not job.running and job.report == [("pluggy", True, "10 transações")]
    assert job.last == (job.last[0], "ok", "Sincronização concluída.")
    assert syncjob.start().id == job.id + 1  # depois de terminar, pode sincronizar de novo


def test_sync_connection_releases_the_database_between_writes(tmp_path):
    path = tmp_path / "f.db"
    with db.session(path, autocommit=True) as conn:
        conn.execute("INSERT INTO sync_log(source, ok, message) VALUES ('x', 1, 'y')")
        other = sqlite3.connect(path, timeout=0.1)
        other.execute("INSERT INTO sync_log(source, ok, message) VALUES ('tela', 1, 'z')")  # não espera
        other.commit()
        other.close()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="o Windows não deixa trocar o fuso do processo")
def test_times_from_the_database_are_shown_in_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "America/Sao_Paulo")
    time.tzset()
    try:
        assert db.local_time("2026-11-29 14:10:05").strftime("%d/%m/%Y %H:%M") == "29/11/2026 11:10"
        assert db.local_time("2026-11-30 01:30:00").strftime("%d/%m/%Y %H:%M") == "29/11/2026 22:30"  # muda o dia
        assert db.local_time(None) is None and db.local_time("lixo") is None
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
