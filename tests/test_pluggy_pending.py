"""Pendente substituído pela versão confirmada (outro id) não pode ficar duplicado. Sem rede: API falsa."""
import json

import pytest

from financas import config
from financas.connectors import pluggy
from financas.db import session


def _tx(id_, status, desc, date="2026-11-08", amount=90.01):
    return {"id": id_, "date": f"{date}T03:00:00.000Z", "description": desc, "amount": amount, "type": "DEBIT",
            "status": status, "creditCardMetadata": {"installmentNumber": 3, "totalInstallments": 3}}


class FakeApi:
    TXS: list = []

    def __init__(self, *_):
        pass

    def get(self, path, **params):
        if path.startswith("/items/"):
            return {"connector": {"name": "Inter"}}
        if path == "/accounts":
            return {"results": [{"id": "card", "name": "Cartão", "type": "CREDIT"}]}
        return {"results": []}

    def transactions(self, account_id, date_from):
        yield from self.TXS


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    for k in config.CONNECTION_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PLUGGY_CLIENT_ID", "id")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "s")
    monkeypatch.setenv("PLUGGY_ITEM_IDS", "i1")
    monkeypatch.setattr(pluggy, "Pluggy", FakeApi)
    config.load_connections()
    yield FakeApi
    config.load_connections()


def _ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM transactions")}


def test_pending_replaced_by_posted_is_removed_and_keeps_user_edits(api, tmp_path):
    with session(tmp_path / "t.db") as conn:
        api.TXS = [_tx("pend", "PENDING", "FARMACIA EXEMPLO")]
        pluggy.sync_all(conn)
        conn.execute("UPDATE transactions SET manual_category='Presentes', comment='Natal' WHERE id='pend'")
        # fatura fechou: a Pluggy devolve só a versão confirmada, com outro id e em minúsculas
        api.TXS = [_tx("post", "POSTED", "farmacia exemplo")]
        pluggy.sync_all(conn)
        assert _ids(conn) == {"post"}
        row = conn.execute("SELECT manual_category, comment FROM transactions WHERE id='post'").fetchone()
        assert (row["manual_category"], row["comment"]) == ("Presentes", "Natal")


def test_pending_still_returned_is_kept(api, tmp_path):
    with session(tmp_path / "t.db") as conn:
        api.TXS = [_tx("pend", "PENDING", "RESTAURANTE EXEMPLO", amount=70.5)]
        pluggy.sync_all(conn)
        pluggy.sync_all(conn)
        assert _ids(conn) == {"pend"}


def test_empty_response_does_not_wipe_pending(api, tmp_path):
    with session(tmp_path / "t.db") as conn:
        api.TXS = [_tx("pend", "PENDING", "RESTAURANTE EXEMPLO", amount=70.5)]
        pluggy.sync_all(conn)
        api.TXS = []
        pluggy.sync_all(conn)
        assert _ids(conn) == {"pend"}


def test_cleanup_without_seen_only_removes_pending_with_twin(api, tmp_path):
    with session(tmp_path / "t.db") as conn:
        api.TXS = [_tx("pend", "PENDING", "FARMACIA"), _tx("post", "POSTED", "farmacia"),
                   _tx("solo", "PENDING", "TRANSFERENCIA", amount=5000)]
        pluggy.sync_all(conn)
        assert _ids(conn) == {"pend", "post", "solo"}
        assert pluggy.drop_replaced_pending(conn, "card", "2000-01-01") == 1
        assert _ids(conn) == {"post", "solo"}
