# Перед началом работы необходимо импортировать все нужные библиотеки (готовые
# программы, которые упрощают разработку)
import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BufferedInputFile, KeyboardButton, Message, ReplyKeyboardMarkup

# Создание бэкенда (настройка внешнего вида, какие будут кнопки у бота)
def load_token() -> str:
    path = Path(__file__).with_name("token.txt")
    try:
        token = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise SystemExit("Не найден файл token.txt рядом с программой")
    if not token:
        raise SystemExit("Файл token.txt пуст")
    return token

DB_PATH = "finance.db"
# Версия структуры базы: 1 = суммы в копейках, даты в UTC
SCHEMA_VERSION = 1
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
# Часовой пояс по умолчанию (Москва +4). В нём же записаны операции старой версии бота
DEFAULT_TIMEZONE = "Asia/Novosibirsk"
LEGACY_TIMEZONE = "Asia/Novosibirsk"
# Наибольшая сумма одной операции: 1 миллиард рублей
MAX_KOPECKS = 1_000_000_000 * 100

INCOME, EXPENSE = "Доход", "Расход"
CATEGORIES = {
    EXPENSE: ["Продукты", "Транспорт", "Кафе", "Жилье", "Другое"],
    INCOME: ["Зарплата", "Подработка", "Подарок", "Другое"],
}

BTN_INCOME = "➕ Добавить доход"
BTN_EXPENSE = "➖ Добавить расход"
BTN_BALANCE = "💰 Баланс"
BTN_STATS = "📊 Статистика"
BTN_EXPORT = "📄 Выгрузить в Excel"
BTN_CANCEL = "❌ Отмена"

# Бот ловит команду от пользователя, понимает, какую кнопку тот нажал, и выполняет
# нужную задачу (в противном случае код начнёт считывать несколько операций
# одновременно, что приведёт к путанице в данных. Поэтому сообщения одного пользователя
# обрабатываются по очереди: см. SimpleEventIsolation в функции main)
router = Router()

class AddOperation(StatesGroup):
    amount = State()
    category = State()

# --- База данных ------------------------------------------------------------

TRANSACTIONS_SQL = """
CREATE TABLE {name} (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    type           TEXT NOT NULL CHECK (type IN ('Доход', 'Расход')),
    amount_kopecks INTEGER NOT NULL
                   CHECK (typeof(amount_kopecks) = 'integer' AND amount_kopecks > 0),
    category       TEXT NOT NULL,
    date           TEXT NOT NULL,
    chat_id        INTEGER,
    message_id     INTEGER
)
"""


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def backup_database(conn: sqlite3.Connection) -> Path:
    """Копия базы перед переходом на копейки."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_path = Path(f"{DB_PATH}.backup-{stamp}")
    with closing(sqlite3.connect(backup_path)) as copy:
        conn.backup(copy)
    return backup_path


def convert_legacy_row(row: tuple) -> tuple:
    """Старая запись (рубли REAL, местное время) -> новая (копейки, UTC)."""
    row_id, user_id, op_type, amount, category, date = row
    try:
        kopecks = int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        local = datetime.strptime(date, DATE_FORMAT).replace(tzinfo=ZoneInfo(LEGACY_TIMEZONE))
        if not 0 < kopecks < 2**63:
            raise ValueError("сумма вне допустимого диапазона")
    except (ArithmeticError, ValueError, TypeError) as error:
        raise RuntimeError(f"Не удалось перенести запись id={row_id}: {error!r}") from error
    utc = local.astimezone(timezone.utc).strftime(DATE_FORMAT)
    return row_id, user_id, op_type, kopecks, category, utc


def migrate_transactions(conn: sqlite3.Connection) -> None:
    """Переносит старую таблицу в новую. Вызывается только внутри транзакции."""
    old_rows = conn.execute(
        "SELECT id, user_id, type, amount, category, date FROM transactions"
    ).fetchall()
    sequence = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'transactions'"
    ).fetchone()

    conn.execute(TRANSACTIONS_SQL.format(name="transactions_new"))
    conn.executemany(
        "INSERT INTO transactions_new (id, user_id, type, amount_kopecks, category, date) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [convert_legacy_row(row) for row in old_rows],
    )

    # Проверка: количество записей и суммы каждого пользователя должны совпасть
    totals_sql = "SELECT user_id, type, COUNT(*), SUM({value}) FROM {table} GROUP BY 1, 2 ORDER BY 1, 2"
    before = conn.execute(
        totals_sql.format(value="CAST(ROUND(amount * 100) AS INTEGER)", table="transactions")
    ).fetchall()
    after = conn.execute(
        totals_sql.format(value="amount_kopecks", table="transactions_new")
    ).fetchall()
    if before != after:
        raise RuntimeError("Суммы после переноса не совпали, база оставлена без изменений")

    conn.execute("DROP TABLE transactions")
    conn.execute("ALTER TABLE transactions_new RENAME TO transactions")
    # Сохраняем счётчик номеров, чтобы id удалённых записей не выдавались повторно
    if sequence:
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'transactions'")
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('transactions', ?)", sequence)


def init_db() -> None:
    with closing(sqlite3.connect(DB_PATH, isolation_level=None)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("База создана более новой версией бота")

        if "amount" in table_columns(conn, "transactions"):
            logging.info("Старая база. Резервная копия: %s", backup_database(conn))

        # Всё изменение структуры выполняется одной транзакцией: либо целиком, либо никак
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = table_columns(conn, "transactions")
            if not columns:
                conn.execute(TRANSACTIONS_SQL.format(name="transactions"))
            elif "amount" in columns:
                migrate_transactions(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user ON transactions (user_id, date)")
            # Одно сообщение Telegram не может записаться дважды
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_message ON transactions (chat_id, message_id)")
            conn.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, timezone TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS fsm (key TEXT PRIMARY KEY, state TEXT, data TEXT NOT NULL DEFAULT '{}')")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def to_utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(DATE_FORMAT)


def add_transaction(
    user_id: int,
    op_type: str,
    amount_kopecks: int,
    category: str,
    moment: datetime | None = None,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> None:
    date = to_utc_text(moment or datetime.now(timezone.utc))
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "INSERT INTO transactions (user_id, type, amount_kopecks, category, date, chat_id, message_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (chat_id, message_id) DO NOTHING",
            (user_id, op_type, amount_kopecks, category, date, chat_id, message_id),
        )


def get_timezone(user_id: int) -> ZoneInfo:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute("SELECT timezone FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return ZoneInfo(row[0] if row else DEFAULT_TIMEZONE)


def set_timezone(user_id: int, name: str) -> bool:
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return False
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "INSERT INTO users (user_id, timezone) VALUES (?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET timezone = excluded.timezone",
            (user_id, name),
        )
    return True


def get_totals(user_id: int) -> tuple[int, int]:
    """Все доходы и расходы пользователя в копейках."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        totals = dict(conn.execute(
            "SELECT type, SUM(amount_kopecks) FROM transactions WHERE user_id = ? GROUP BY type",
            (user_id,),
        ))
    return totals.get(INCOME, 0), totals.get(EXPENSE, 0)


def month_bounds(moment: datetime, tz: ZoneInfo) -> tuple[str, str]:
    """Начало месяца пользователя и начало следующего месяца, переведённые в UTC."""
    local = moment.astimezone(tz)
    start = datetime(local.year, local.month, 1, tzinfo=tz)
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    end = datetime(year, month, 1, tzinfo=tz)
    return to_utc_text(start), to_utc_text(end)


def get_month_expenses(user_id: int, moment: datetime) -> list[tuple[str, int]]:
    """Расходы за месяц по категориям в копейках, от больших к меньшим."""
    start, end = month_bounds(moment, get_timezone(user_id))
    with closing(sqlite3.connect(DB_PATH)) as conn:
        return conn.execute(
            "SELECT category, SUM(amount_kopecks) FROM transactions "
            "WHERE user_id = ? AND type = ? AND date >= ? AND date < ? "
            "GROUP BY category ORDER BY 2 DESC, 1",
            (user_id, EXPENSE, start, end),
        ).fetchall()


# --- Хранение состояния диалога (FSM) в той же базе ----------------------

class SQLiteStorage(BaseStorage):
    """Незаконченный ввод сохраняется после перезапуска бота."""

    @staticmethod
    def _key(key: StorageKey) -> str:
        return json.dumps([
            key.bot_id, key.chat_id, key.user_id, key.thread_id,
            getattr(key, "business_connection_id", None), key.destiny,
        ])

    def _write(self, key: StorageKey, column: str, value: str | None) -> None:
        # column задаётся только в этом классе: "state" или "data"
        with closing(sqlite3.connect(DB_PATH)) as conn, conn:
            conn.execute(
                f"INSERT INTO fsm (key, {column}) VALUES (?, ?) "
                f"ON CONFLICT (key) DO UPDATE SET {column} = excluded.{column}",
                (self._key(key), value),
            )
            conn.execute("DELETE FROM fsm WHERE state IS NULL AND data = '{}'")

    def _read(self, key: StorageKey) -> tuple:
        with closing(sqlite3.connect(DB_PATH)) as conn:
            row = conn.execute("SELECT state, data FROM fsm WHERE key = ?", (self._key(key),)).fetchone()
        return row or (None, "{}")

    async def set_state(self, key: StorageKey, state=None) -> None:
        self._write(key, "state", state.state if isinstance(state, State) else state)

    async def get_state(self, key: StorageKey) -> str | None:
        return self._read(key)[0]

    async def set_data(self, key: StorageKey, data) -> None:
        self._write(key, "data", json.dumps(dict(data), ensure_ascii=False))

    async def get_data(self, key: StorageKey) -> dict:
        return json.loads(self._read(key)[1])

    async def close(self) -> None:
        pass  # соединения закрываются после каждого запроса


# Запись данных из базы данных в таблицу Excel
def load_dataframe(sql: str, params: tuple) -> pd.DataFrame:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        return pd.read_sql_query(sql, conn, params=params)

# ---модуль вспомогательных утилит(делает бота удобнее для пользования и более приятного глазу ) ---------------------------------------------------------------

def fmt_money(kopecks: int) -> str:
    rubles, rest = divmod(abs(kopecks), 100)
    sign = "-" if kopecks < 0 else ""
    return f"{sign}{rubles:,}".replace(",", " ") + f".{rest:02d}"

# Форматирование числа
def parse_amount(text: str | None) -> int | None:
    """Сумма в копейках или None, если введено не положительное число."""
    try:
        amount = Decimal((text or "").replace(",", ".").replace(" ", ""))
    except InvalidOperation:
        return None
    if not amount.is_finite() or not 0 < amount <= MAX_KOPECKS // 100:
        return None
    kopecks = int(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)
    return kopecks or None

# Создание кнопок
def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_INCOME), KeyboardButton(text=BTN_EXPENSE)],
            [KeyboardButton(text=BTN_BALANCE), KeyboardButton(text=BTN_STATS)],
            [KeyboardButton(text=BTN_EXPORT)],
        ],
        resize_keyboard=True,
    )

# Главное меню бота
def category_menu(categories: list[str]) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=name) for name in categories[i:i + 2]]
        for i in range(0, len(categories), 2)
    ]
    rows.append([KeyboardButton(text=BTN_CANCEL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

# Добавление кнопки отмены
def cancel_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)

# Экспорт данных в табличный формат
def build_report(user_id: int) -> bytes | None:
    """Excel-файл в памяти или None, если операций нет."""
    df = load_dataframe(
        "SELECT type, amount_kopecks, category, date FROM transactions WHERE user_id = ? ORDER BY date, id",
        (user_id,),
    )
    if df.empty:
        return None
    df.columns = ["Тип", "Сумма", "Категория", "Дата"]
    df["Сумма"] = df["Сумма"] / 100  # в ячейке Excel рубли; расчёты в боте идут в копейках
    tz = get_timezone(user_id)
    df["Дата"] = [
        datetime.strptime(value, DATE_FORMAT).replace(tzinfo=timezone.utc).astimezone(tz).strftime(DATE_FORMAT)
        for value in df["Дата"]
    ]
    buffer = BytesIO()
    df.to_excel(buffer, index=False, engine="openpyxl")
    return buffer.getvalue()

# --- Блок обработчика событий --------------------------------------------------
# Сообщение при первом запуске бота
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Привет! Я помогу вести учёт личных финансов.", reply_markup=main_menu())

# Аварийный сброс
@router.message(F.text == BTN_CANCEL)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_menu())

# Выбор часового пояса: /timezone Europe/Moscow
@router.message(Command("timezone"))
async def cmd_timezone(message: Message, command: CommandObject) -> None:
    name = (command.args or "").strip()
    if name and set_timezone(message.from_user.id, name):
        await message.answer(f"Часовой пояс сохранён: {name}")
        return
    await message.answer(
        f"Сейчас ваш часовой пояс: {get_timezone(message.from_user.id).key}\n"
        "Чтобы изменить, отправьте, например: /timezone Europe/Moscow\n"
        "Другие варианты: Europe/Samara, Asia/Yekaterinburg, Asia/Novosibirsk, Asia/Vladivostok"
    )

# Вычисление и показ баланса
@router.message(F.text == BTN_BALANCE)
async def show_balance(message: Message, state: FSMContext) -> None:
    await state.clear()
    income, expense = get_totals(message.from_user.id)
    await message.answer(
        f"💰 Баланс: {fmt_money(income - expense)}\n"
        f"Доходы: {fmt_money(income)}\n"
        f"Расходы: {fmt_money(expense)}"
    )

# Расходы строго за текущий месяц
@router.message(F.text == BTN_STATS)
async def show_stats(message: Message, state: FSMContext) -> None:
    await state.clear()
    now = message.date.astimezone(get_timezone(message.from_user.id))
    rows = get_month_expenses(message.from_user.id, now)
    if not rows:
        await message.answer("В этом месяце расходов пока нет.")
        return
    total = sum(amount for _, amount in rows)
    lines = [f"📊 Расходы за {now:%m.%Y}", ""]
    lines += [
        f"• {category}: {fmt_money(amount)} ({amount / total * 100:.1f}%)"
        for category, amount in rows
    ]
    lines += ["", f"Итого: {fmt_money(total)}"]
    await message.answer("\n".join(lines))

# Выгрузка Excel-файла
@router.message(F.text == BTN_EXPORT)
async def export_excel(message: Message, state: FSMContext) -> None:
    await state.clear()
    report = await asyncio.to_thread(build_report, message.from_user.id)
    if report is None:
        await message.answer("История операций пуста.")
        return
    await message.answer_document(BufferedInputFile(report, filename="report.xlsx"))

# --- FSM-контроллер транзакций -------------------------------------------------

# Запись дохода или расхода
@router.message(F.text.in_({BTN_INCOME, BTN_EXPENSE}))
async def start_add(message: Message, state: FSMContext) -> None:
    op_type = INCOME if message.text == BTN_INCOME else EXPENSE
    await state.clear()
    await state.update_data(op_type=op_type)
    await state.set_state(AddOperation.amount)
    await message.answer(f"Введите сумму ({op_type.lower()}а):", reply_markup=cancel_menu())

# Контроль и проверка числовых данных (обработка введённых доходов и расходов)
@router.message(AddOperation.amount)
async def process_amount(message: Message, state: FSMContext) -> None:
    amount = parse_amount(message.text)
    if amount is None:
        await message.answer("Введите корректное число больше нуля, например 1250.50")
        return

    data = await state.update_data(amount_kopecks=amount)
    await state.set_state(AddOperation.category)
    await message.answer("Выберите категорию:", reply_markup=category_menu(CATEGORIES[data["op_type"]]))

# Принимает на вход категорию, проверяет её правильность и отправляет в базу данных
@router.message(AddOperation.category)
async def process_category(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if message.text not in CATEGORIES[data["op_type"]]:
        await message.answer("Выберите категорию с помощью кнопок ниже.")
        return

    add_transaction(
        message.from_user.id, data["op_type"], data["amount_kopecks"], message.text,
        moment=message.date, chat_id=message.chat.id, message_id=message.message_id,
    )
    await state.clear()
    await message.answer(
        f"✅ {data['op_type']} {fmt_money(data['amount_kopecks'])} ({message.text}) сохранён.",
        reply_markup=main_menu(),
    )

# --- Точка входа в приложение --------------------------------------------------

async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    token = load_token()
    init_db()

    # Создаем объекты бота и диспетчера локально
    bot = Bot(token=token)
    dp = Dispatcher(storage=SQLiteStorage(), events_isolation=SimpleEventIsolation())
    dp.include_router(router)

    print("Бот успешно запущен и начинает опрос серверов Telegram...")

    # Повторяем попытки только после ошибки. Накопившиеся сообщения не удаляются
    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
            await dp.start_polling(bot)
            break  # штатная остановка (Ctrl+C или сигнал завершения)
        except Exception as e:
            print(f"Произошла непредвиденная ошибка: {e}. Перезапуск через 5 секунд...")
            await asyncio.sleep(5)
    print("\nБот остановлен.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nБот остановлен пользователем.")