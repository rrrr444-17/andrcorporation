import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

import bot

NSK = ZoneInfo("Asia/Novosibirsk")


def nsk(*args):
    return datetime(*args, tzinfo=NSK)


def query(sql):
    with closing(sqlite3.connect(bot.DB_PATH)) as conn:
        return conn.execute(sql).fetchall()


class FakeMessage:
    """Только то, что используют обработчики."""

    def __init__(self, text, message_id=1, date=None, user_id=1):
        self.text = text
        self.message_id = message_id
        self.date = date or datetime.now(timezone.utc)
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=user_id)
        self.answers, self.documents = [], []

    async def answer(self, text, reply_markup=None):
        self.answers.append(text)

    async def answer_document(self, document):
        self.documents.append(document)


def new_state():
    return FSMContext(storage=bot.SQLiteStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


def run(handler, message, *args):
    asyncio.run(handler(message, *args))
    return message


@pytest.mark.parametrize("text, expected", [
    ("1250,50", 125050), ("1 000", 100000), ("0.01", 1), ("1.005", 101),
    ("1000000000", bot.MAX_KOPECKS),
    ("0", None), ("-5", None), ("0.004", None), ("сто", None), (None, None),
    ("nan", None), ("inf", None), ("1e20", None), ("1e999999999", None),
])
def test_parse_amount(text, expected):
    assert bot.parse_amount(text) == expected


def test_fmt_money():
    assert bot.fmt_money(0) == "0.00"
    assert bot.fmt_money(5) == "0.05"
    assert bot.fmt_money(123456750) == "1 234 567.50"
    assert bot.fmt_money(-50) == "-0.50"


def test_balance_after_series_of_operations():
    for amount in ["0,10", "0,20", "1000"]:
        bot.add_transaction(1, bot.INCOME, bot.parse_amount(amount), "Другое")
    for _ in range(100):
        bot.add_transaction(1, bot.EXPENSE, bot.parse_amount("0.10"), "Кафе")
    bot.add_transaction(2, bot.INCOME, 999, "Другое")  # чужая операция

    assert bot.get_totals(1) == (100030, 1000)
    message = run(bot.show_balance, FakeMessage(bot.BTN_BALANCE), new_state())
    assert message.answers == ["💰 Баланс: 990.30\nДоходы: 1 000.30\nРасходы: 10.00"]


def test_empty_balance():
    message = run(bot.show_balance, FakeMessage(bot.BTN_BALANCE), new_state())
    assert message.answers[0].startswith("💰 Баланс: 0.00")


@pytest.mark.parametrize("year, month, next_year, next_month", [
    (2026, 10, 2026, 11), (2026, 12, 2027, 1), (2028, 2, 2028, 3),
])
def test_month_boundary(year, month, next_year, next_month):
    last_day = {10: 31, 12: 31, 2: 29}[month]
    previous = nsk(year, month, 1).timestamp() - 1
    bot.add_transaction(1, bot.EXPENSE, 1, "Кафе", moment=datetime.fromtimestamp(previous, NSK))
    bot.add_transaction(1, bot.EXPENSE, 20, "Кафе", moment=nsk(year, month, 1, 0, 0, 0))
    bot.add_transaction(1, bot.EXPENSE, 300, "Кафе", moment=nsk(year, month, last_day, 23, 59, 59))
    bot.add_transaction(1, bot.EXPENSE, 4000, "Кафе", moment=nsk(next_year, next_month, 1))

    assert bot.get_month_expenses(1, nsk(year, month, 15)) == [("Кафе", 320)]
    assert bot.get_month_expenses(1, nsk(next_year, next_month, 1))[0] == ("Кафе", 4000)


def test_month_depends_on_user_timezone():
    # 1 ноября 02:00 в Новосибирске = 31 октября 22:00 в Москве
    moment = nsk(2026, 11, 1, 2, 0)
    bot.add_transaction(1, bot.EXPENSE, 500, "Кафе", moment=moment)
    assert bot.get_month_expenses(1, nsk(2026, 10, 15)) == []
    assert bot.set_timezone(1, "Europe/Moscow")
    assert bot.get_month_expenses(1, nsk(2026, 10, 15)) == [("Кафе", 500)]


@pytest.mark.parametrize("name", ["Mars/Base", "../etc/passwd", "Europe", "x" * 500])
def test_wrong_timezone_is_rejected(name):
    assert not bot.set_timezone(1, name)
    assert bot.get_timezone(1).key == bot.DEFAULT_TIMEZONE


def test_timezone_command():
    message = run(bot.cmd_timezone, FakeMessage("/timezone"), SimpleNamespace(args="Europe/Moscow"))
    assert "Europe/Moscow" in message.answers[0]
    assert bot.get_timezone(1).key == "Europe/Moscow"


def test_dialog_survives_restart_and_is_not_saved_twice():
    run(bot.start_add, FakeMessage(bot.BTN_EXPENSE), new_state())
    run(bot.process_amount, FakeMessage("12,30"), new_state())  # новый объект = перезапуск
    bot.init_db()

    assert asyncio.run(new_state().get_state()) == bot.AddOperation.category.state
    final = FakeMessage("Кафе", message_id=7, date=nsk(2026, 10, 31, 23, 59))
    data = asyncio.run(new_state().get_data())
    run(bot.process_category, final, new_state())

    assert final.answers == ["✅ Расход 12.30 (Кафе) сохранён."]
    assert asyncio.run(new_state().get_state()) is None
    assert query("SELECT COUNT(*) FROM fsm") == [(0,)]
    # повторная доставка того же сообщения после сбоя
    bot.add_transaction(1, data["op_type"], data["amount_kopecks"], "Кафе", chat_id=1, message_id=7)
    assert query("SELECT amount_kopecks, date FROM transactions") == [(1230, "2026-10-31 16:59:00")]


def test_cancel_clears_state():
    run(bot.start_add, FakeMessage(bot.BTN_INCOME), new_state())
    run(bot.cancel, FakeMessage(bot.BTN_CANCEL), new_state())
    assert asyncio.run(new_state().get_state()) is None
    assert asyncio.run(new_state().get_data()) == {}


def test_statistics_message():
    moment = nsk(2026, 10, 10, 12)
    bot.add_transaction(1, bot.EXPENSE, 100000, "Жилье", moment=moment)
    bot.add_transaction(1, bot.EXPENSE, 100000, "Транспорт", moment=moment)
    message = run(bot.show_stats, FakeMessage(bot.BTN_STATS, date=moment), new_state())
    assert message.answers == [
        "📊 Расходы за 10.2026\n\n• Жилье: 1 000.00 (50.0%)\n"
        "• Транспорт: 1 000.00 (50.0%)\n\nИтого: 2 000.00"
    ]


def test_excel_is_built_in_memory(db):
    assert bot.build_report(1) is None
    bot.add_transaction(1, bot.EXPENSE, 125050, "Кафе", moment=nsk(2026, 11, 1, 0, 30))
    bot.add_transaction(2, bot.EXPENSE, 1, "Другое")

    sheet = openpyxl.load_workbook(BytesIO(bot.build_report(1))).active
    assert [list(row) for row in sheet.values] == [
        ["Тип", "Сумма", "Категория", "Дата"],
        ["Расход", 1250.5, "Кафе", "2026-11-01 00:30:00"],
    ]
    assert not list(db.parent.glob("*.xlsx"))
