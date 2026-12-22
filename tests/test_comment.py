"""Comentário livre num lançamento: grava, apaga, sobrevive à sincronização e entra em banco antigo. Sem rede."""
import sqlite3

from financas import analytics, db
from financas.categorize import set_comment


def _tx(conn, tx_id="t1", amount=-50.0):
    conn.execute("INSERT INTO transactions(id, source, date, description, amount, category) VALUES (?,?,?,?,?,?)",
                 (tx_id, "pluggy", "2026-11-20", "PADARIA", amount, "Alimentação"))


def test_set_and_clear_comment(tmp_path):
    with db.session(tmp_path / "f.db") as conn:
        _tx(conn)
        set_comment(conn, "t1", "  dividido com o João  ")
        assert analytics.transactions(conn).iloc[0]["comment"] == "dividido com o João"
        set_comment(conn, "t1", "   ")
        assert conn.execute("SELECT comment FROM transactions").fetchone()[0] is None


def test_resync_keeps_comment(tmp_path):
    with db.session(tmp_path / "f.db") as conn:
        _tx(conn)
        set_comment(conn, "t1", "presente da Ana")
        # o mesmo upsert do conector Pluggy: só valores do banco mudam
        conn.execute("""INSERT INTO transactions(id, source, date, description, amount) VALUES ('t1','pluggy',
                        '2026-11-20','PADARIA X',-55) ON CONFLICT(id) DO UPDATE SET amount=excluded.amount,
                        description=excluded.description""")
        assert tuple(conn.execute("SELECT amount, comment FROM transactions").fetchone()) == (-55, "presente da Ana")


def test_old_database_gets_the_column(tmp_path):
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE transactions (id TEXT PRIMARY KEY, account_id TEXT, source TEXT NOT NULL, "
                "date TEXT NOT NULL, description TEXT, amount REAL NOT NULL, category TEXT, raw TEXT)")
    old.commit()
    old.close()
    with db.session(p) as conn:
        assert "comment" in {r["name"] for r in conn.execute("PRAGMA table_info(transactions)")}
