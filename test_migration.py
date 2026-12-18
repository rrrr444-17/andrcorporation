import sqlite3
from contextlib import closing

import pytest

import bot

# Структура базы из старой версии бота
OLD_SCHEMA = """
CREATE TABLE transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('Доход', 'Расход')),
    amount REAL NOT NULL CHECK (amount > 0), category TEXT NOT NULL, date TEXT NOT NULL
);
CREATE INDEX idx_transactions_user ON transactions (user_id, date);
"""


def make_old_db(path, rows):
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(OLD_SCHEMA)
        conn.executemany("INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?)", rows)


def read(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


ROWS = [
    (1, 10, "Доход", 0.1, "Другое", "2026-10-31 23:59:59"),
    (2, 10, "Доход", 0.2, "Другое", "2026-11-01 03:00:00"),
    (5, 10, "Расход", 1250.5, "Кафе", "2027-01-01 00:00:00"),
    (9, 20, "Расход", 19.99, "Жилье", "2026-10-10 12:00:00"),
]


def test_old_data_is_preserved(db):
    make_old_db(db, ROWS + [(12, 20, "Расход", 1.0, "Кафе", "2026-10-10 12:00:00")])
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM transactions WHERE id = 12")

    bot.init_db()

    assert read(db, "SELECT id, user_id, type, amount_kopecks, category, date FROM transactions ORDER BY id") == [
        (1, 10, "Доход", 10, "Другое", "2026-10-31 16:59:59"),
        (2, 10, "Доход", 20, "Другое", "2026-10-31 20:00:00"),
        (5, 10, "Расход", 125050, "Кафе", "2026-12-31 17:00:00"),
        (9, 20, "Расход", 1999, "Жилье", "2026-10-10 05:00:00"),
    ]
    assert bot.get_totals(10) == (30, 125050)
    # номер удалённой записи не используется повторно
    bot.add_transaction(10, bot.INCOME, 1, "Другое")
    assert read(db, "SELECT MAX(id) FROM transactions") == [(13,)]


def test_backup_and_second_start(db):
    make_old_db(db, ROWS)
    bot.init_db()
    after_first = read(db, "SELECT * FROM transactions")
    bot.init_db()

    assert read(db, "SELECT * FROM transactions") == after_first
    backups = list(db.parent.glob("finance.db.backup-*"))
    assert len(backups) == 1
    assert read(backups[0], "SELECT * FROM transactions") == ROWS


def test_empty_old_database(db):
    make_old_db(db, [])
    bot.init_db()
    bot.add_transaction(1, bot.INCOME, 100, "Другое")
    assert bot.get_totals(1) == (100, 0)


@pytest.mark.parametrize("bad_row", [
    (99, 10, "Расход", 1e20, "Кафе", "2026-10-10 12:00:00"),
    (99, 10, "Расход", 5.0, "Кафе", "неизвестно"),
])
def test_failed_migration_changes_nothing(db, bad_row):
    make_old_db(db, ROWS + [bad_row])
    with pytest.raises(RuntimeError, match="id=99"):
        bot.init_db()
    assert read(db, "SELECT * FROM transactions") == ROWS + [bad_row]
    assert read(db, "PRAGMA user_version") == [(0,)]
    assert read(db, "SELECT name FROM sqlite_master WHERE name = 'transactions_new'") == []
