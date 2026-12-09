"""Local web application for managing transactions and account balances."""

import calendar
import json
import re
import threading
import uuid
import webbrowser
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


APP_DIR = Path(__file__).resolve().parent
DATA_FILE = APP_DIR / "uang_data.json"
SETTINGS_FILE = APP_DIR / "money_manager_settings.json"
HTML_FILE = APP_DIR / "index.html"
HOST = "127.0.0.1"
PORT = 8765
DEFAULT_CATEGORIES = ["Uang saku", "Makan", "Transportasi", "Kos", "Kuliah", "Jajan", "Kebutuhan"]
DEFAULT_ACCOUNTS = ["Cash", "Rekening Bank", "DANA", "Saldo lama"]
LEGACY_ACCOUNT = "Saldo lama"
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
AUTO_EXPENSE_LOCK = threading.Lock()


class RequestError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def read_transactions():
    if not DATA_FILE.exists():
        return []
    with DATA_FILE.open("r", encoding="utf-8") as data_file:
        transactions = json.load(data_file)
    if not isinstance(transactions, list):
        raise ValueError("Format file transaksi harus berupa daftar.")
    for transaction in transactions:
        if isinstance(transaction, dict) and transaction.get("type") in ("income", "expense"):
            transaction.setdefault("account", LEGACY_ACCOUNT)
        if (
            not isinstance(transaction, dict)
            or transaction.get("type") not in ("income", "expense", "transfer")
            or isinstance(transaction.get("amount"), bool)
            or not isinstance(transaction.get("amount"), int)
            or transaction["amount"] <= 0
            or not isinstance(transaction.get("note", ""), str)
            or (
                transaction["type"] in ("income", "expense")
                and (
                    not isinstance(transaction.get("category"), str)
                    or not isinstance(transaction.get("account"), str)
                    or not transaction["account"].strip()
                )
            )
            or (
                transaction["type"] == "transfer"
                and (
                    not isinstance(transaction.get("from_account"), str)
                    or not transaction["from_account"].strip()
                    or not isinstance(transaction.get("to_account"), str)
                    or not transaction["to_account"].strip()
                    or transaction["from_account"] == transaction["to_account"]
                )
            )
        ):
            raise ValueError("Ada transaksi dengan format yang tidak valid.")
    return transactions


def write_json(file_path, content):
    temporary_path = file_path.with_suffix(file_path.suffix + ".tmp")
    with temporary_path.open("w", encoding="utf-8") as data_file:
        json.dump(content, data_file, ensure_ascii=False, indent=2)
        data_file.write("\n")
    temporary_path.replace(file_path)


def read_settings(transactions):
    if not SETTINGS_FILE.exists():
        existing = [
            item.get("category", "").strip()
            for item in transactions
            if item.get("type") in ("income", "expense")
            and item.get("category", "").strip()
            and item.get("category", "").strip() != "-"
        ]
        return {
            "categories": list(dict.fromkeys(DEFAULT_CATEGORIES + existing)),
            "budgets": {},
            "savings_target": 0,
            "accounts": list(DEFAULT_ACCOUNTS),
            "recurring_expenses": [],
        }
    with SETTINGS_FILE.open("r", encoding="utf-8") as settings_file:
        settings = json.load(settings_file)
    if (
        not isinstance(settings, dict)
        or not isinstance(settings.get("categories"), list)
        or not isinstance(settings.get("budgets"), dict)
    ):
        raise ValueError("Format file pengaturan tidak valid.")
    try:
        return validate_settings(
            {
                **settings,
                "savings_target": settings.get("savings_target", 0),
                "accounts": settings.get("accounts", DEFAULT_ACCOUNTS),
                "recurring_expenses": settings.get("recurring_expenses", []),
            }
        )
    except RequestError as error:
        raise ValueError("Format file pengaturan tidak valid.") from error


def validate_settings(payload):
    if not isinstance(payload, dict):
        raise RequestError("Data pengaturan tidak valid.")
    categories, budgets = payload.get("categories"), payload.get("budgets")
    savings_target = payload.get("savings_target", 0)
    accounts = payload.get("accounts", DEFAULT_ACCOUNTS)
    recurring_expenses = payload.get("recurring_expenses", [])
    if (
        not isinstance(categories, list)
        or not isinstance(budgets, dict)
        or not isinstance(accounts, list)
        or not isinstance(recurring_expenses, list)
    ):
        raise RequestError("Kategori, rekening, dan anggaran harus diisi dengan format yang benar.")
    if (
        isinstance(savings_target, bool)
        or not isinstance(savings_target, int)
        or not 0 <= savings_target <= 1_000_000_000_000
    ):
        raise RequestError("Target tabungan harus berupa angka rupiah yang valid.")
    cleaned_categories = []
    for category in categories:
        if not isinstance(category, str):
            raise RequestError("Nama kategori harus berupa teks.")
        category = category.strip()
        if not category or len(category) > 60:
            raise RequestError("Nama kategori harus terdiri dari 1 sampai 60 karakter.")
        if category.casefold() not in {item.casefold() for item in cleaned_categories}:
            cleaned_categories.append(category)
    if not cleaned_categories or len(cleaned_categories) > 40:
        raise RequestError("Simpan antara 1 dan 40 kategori.")
    cleaned_accounts = []
    for account in accounts:
        if not isinstance(account, str):
            raise RequestError("Nama rekening/dompet harus berupa teks.")
        account = account.strip()
        if not account or len(account) > 60:
            raise RequestError("Nama rekening/dompet harus terdiri dari 1 sampai 60 karakter.")
        if account.casefold() not in {item.casefold() for item in cleaned_accounts}:
            cleaned_accounts.append(account)
    if not cleaned_accounts or len(cleaned_accounts) > 40:
        raise RequestError("Simpan antara 1 dan 40 rekening/dompet.")
    if len(recurring_expenses) > 50:
        raise RequestError("Maksimal 50 pengeluaran otomatis.")
    cleaned_recurring_expenses = []
    recurring_ids = set()
    for expense in recurring_expenses:
        if not isinstance(expense, dict):
            raise RequestError("Format pengeluaran otomatis tidak valid.")
        expense_id = expense.get("id")
        amount = expense.get("amount")
        category = expense.get("category")
        account = expense.get("account")
        note = expense.get("note", "")
        frequency = expense.get("frequency")
        start_date = expense.get("start_date")
        next_date = expense.get("next_date")
        active = expense.get("active")
        try:
            parsed_start_date = date.fromisoformat(start_date) if isinstance(start_date, str) else None
            parsed_next_date = date.fromisoformat(next_date) if isinstance(next_date, str) else None
        except ValueError:
            parsed_start_date = parsed_next_date = None
        if isinstance(category, str) and category not in cleaned_categories:
            raise RequestError("Kategori yang dipakai pengeluaran otomatis harus tetap tersedia.")
        if isinstance(account, str) and account not in cleaned_accounts:
            raise RequestError("Rekening/dompet yang dipakai pengeluaran otomatis harus tetap tersedia.")
        if (
            not isinstance(expense_id, str)
            or not expense_id
            or len(expense_id) > 64
            or expense_id in recurring_ids
            or isinstance(amount, bool)
            or not isinstance(amount, int)
            or not 0 < amount <= 1_000_000_000_000
            or not isinstance(category, str)
            or not isinstance(account, str)
            or not isinstance(note, str)
            or len(note) > 240
            or frequency not in ("daily", "weekly", "monthly", "yearly")
            or parsed_start_date is None
            or parsed_next_date is None
            or parsed_next_date < parsed_start_date
            or not isinstance(active, bool)
        ):
            raise RequestError("Data pengeluaran otomatis tidak valid. Periksa jumlah, kategori, rekening, dan jadwalnya.")
        recurring_ids.add(expense_id)
        cleaned_recurring_expenses.append(
            {
                "id": expense_id,
                "amount": amount,
                "category": category,
                "account": account,
                "note": note.strip(),
                "frequency": frequency,
                "start_date": parsed_start_date.isoformat(),
                "next_date": parsed_next_date.isoformat(),
                "active": active,
            }
        )
    cleaned_budgets = {}
    for month, amount in budgets.items():
        if (
            not isinstance(month, str)
            or not MONTH_PATTERN.fullmatch(month)
            or isinstance(amount, bool)
            or not isinstance(amount, int)
            or amount < 0
        ):
            raise RequestError("Data anggaran bulanan tidak valid.")
        cleaned_budgets[month] = amount
    return {
        "categories": cleaned_categories,
        "budgets": cleaned_budgets,
        "savings_target": savings_target,
        "accounts": cleaned_accounts,
        "recurring_expenses": cleaned_recurring_expenses,
    }


def next_recurring_date(current_date, frequency, anchor_date):
    if frequency == "daily":
        return current_date + timedelta(days=1)
    if frequency == "weekly":
        return current_date + timedelta(days=7)
    if frequency == "monthly":
        year, month = current_date.year, current_date.month + 1
        if month > 12:
            year, month = year + 1, 1
    elif frequency == "yearly":
        year, month = current_date.year + 1, anchor_date.month
    else:
        raise ValueError("Frekuensi pengeluaran otomatis tidak valid.")
    day = min(anchor_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def apply_due_recurring_expenses(settings, transactions, today):
    updated_settings = {
        **settings,
        "recurring_expenses": [dict(item) for item in settings["recurring_expenses"]],
    }
    updated_transactions = list(transactions)
    recorded_occurrences = {
        (item.get("recurring_id"), item.get("recurring_date"))
        for item in transactions
        if item.get("recurring_id") and item.get("recurring_date")
    }
    created_count = 0
    settings_changed = False
    for expense in updated_settings["recurring_expenses"]:
        if not expense["active"]:
            continue
        due_date = date.fromisoformat(expense["next_date"])
        anchor_date = date.fromisoformat(expense["start_date"])
        while due_date <= today:
            occurrence = (expense["id"], due_date.isoformat())
            if occurrence not in recorded_occurrences:
                updated_transactions.append(
                    {
                        "id": uuid.uuid4().hex,
                        "type": "expense",
                        "amount": expense["amount"],
                        "category": expense["category"],
                        "account": expense["account"],
                        "note": expense["note"],
                        "date": due_date.isoformat(),
                        "recurring_id": expense["id"],
                        "recurring_date": due_date.isoformat(),
                    }
                )
                recorded_occurrences.add(occurrence)
                created_count += 1
            due_date = next_recurring_date(due_date, expense["frequency"], anchor_date)
            expense["next_date"] = due_date.isoformat()
            settings_changed = True
    return updated_settings, updated_transactions, created_count, settings_changed


def account_balances(accounts, transactions):
    balances = {account: 0 for account in accounts}
    for transaction in transactions:
        transaction_type = transaction["type"]
        if transaction_type in ("income", "expense"):
            account = transaction.get("account", LEGACY_ACCOUNT)
            if account not in balances:
                balances[account] = 0
            amount = transaction["amount"]
            balances[account] += amount if transaction_type == "income" else -amount
        elif transaction_type == "transfer":
            source = transaction["from_account"]
            destination = transaction["to_account"]
            balances.setdefault(source, 0)
            balances.setdefault(destination, 0)
            balances[source] -= transaction["amount"]
            balances[destination] += transaction["amount"]
    return balances


def is_allowed_origin(origin, tailscale_user):
    if not origin:
        return True
    try:
        parsed_origin = urlparse(origin)
        hostname = parsed_origin.hostname
        port = parsed_origin.port
    except ValueError:
        return False
    if (
        parsed_origin.username
        or parsed_origin.password
        or parsed_origin.path
        or parsed_origin.params
        or parsed_origin.query
        or parsed_origin.fragment
    ):
        return False
    if (
        parsed_origin.scheme == "http"
        and hostname in ("127.0.0.1", "localhost")
        and port == PORT
    ):
        return True
    return (
        bool(tailscale_user)
        and parsed_origin.scheme == "https"
        and port in (None, 443)
        and hostname is not None
        and hostname.endswith(".ts.net")
    )


def build_transfer(accounts, transactions, payload):
    if not isinstance(payload, dict):
        raise RequestError("Data transfer tidak valid.")
    amount = payload.get("amount")
    from_account = payload.get("from_account")
    to_account = payload.get("to_account")
    note = payload.get("note", "")
    transfer_date = payload.get("date")
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= 1_000_000_000_000:
        raise RequestError("Jumlah transfer harus lebih dari Rp0 dan maksimal Rp1 triliun.")
    if not isinstance(note, str) or len(note) > 240:
        raise RequestError("Catatan maksimal 240 karakter.")
    if not isinstance(transfer_date, str):
        raise RequestError("Tanggal transfer tidak valid.")
    try:
        date.fromisoformat(transfer_date)
    except ValueError as error:
        raise RequestError("Tanggal transfer tidak valid.") from error
    if (
        not isinstance(from_account, str)
        or from_account not in accounts
        or not isinstance(to_account, str)
        or to_account not in accounts
    ):
        raise RequestError("Pilih rekening asal dan tujuan yang valid.")
    if from_account == to_account:
        raise RequestError("Rekening asal dan tujuan harus berbeda.")
    if amount > account_balances(accounts, transactions).get(from_account, 0):
        raise RequestError("Saldo rekening asal tidak mencukupi.")
    return {
        "id": uuid.uuid4().hex,
        "type": "transfer",
        "amount": amount,
        "from_account": from_account,
        "to_account": to_account,
        "note": note.strip(),
        "date": transfer_date,
    }


def build_transaction(accounts, payload):
    if not isinstance(payload, dict):
        raise RequestError("Data transaksi tidak valid.")
    transaction_type = payload.get("type")
    amount = payload.get("amount")
    category = payload.get("category")
    account = payload.get("account")
    note = payload.get("note", "")
    transaction_date = payload.get("date")
    if transaction_type not in ("income", "expense"):
        raise RequestError("Pilih jenis pemasukan atau pengeluaran.")
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= 1_000_000_000_000:
        raise RequestError("Jumlah harus lebih dari Rp0 dan maksimal Rp1 triliun.")
    if not isinstance(category, str) or not category.strip() or len(category.strip()) > 60:
        raise RequestError("Pilih kategori yang valid.")
    if not isinstance(account, str) or account not in accounts:
        raise RequestError("Pilih rekening/dompet yang valid.")
    if not isinstance(note, str) or len(note) > 240:
        raise RequestError("Catatan maksimal 240 karakter.")
    if not isinstance(transaction_date, str):
        raise RequestError("Tanggal transaksi tidak valid.")
    try:
        date.fromisoformat(transaction_date)
    except ValueError as error:
        raise RequestError("Tanggal transaksi tidak valid.") from error
    return {
        "id": uuid.uuid4().hex,
        "type": transaction_type,
        "amount": amount,
        "category": category.strip(),
        "account": account,
        "note": note.strip(),
        "date": transaction_date,
    }


def build_transaction_batch(settings, transactions, payload):
    if not isinstance(payload, dict):
        raise RequestError("Data transaksi tidak valid.")
    transaction_date = payload.get("date")
    if not isinstance(transaction_date, str):
        raise RequestError("Tanggal transaksi tidak valid.")
    try:
        date.fromisoformat(transaction_date)
    except ValueError as error:
        raise RequestError("Tanggal transaksi tidak valid.") from error
    entries = payload.get("transactions")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 50:
        raise RequestError("Tambahkan antara 1 dan 50 transaksi.")

    created = []
    projected_transactions = list(transactions)
    for entry in entries:
        if not isinstance(entry, dict):
            raise RequestError("Data transaksi tidak valid.")
        if entry.get("type") == "transfer":
            transaction = build_transfer(
                settings["accounts"],
                projected_transactions,
                {**entry, "date": transaction_date},
            )
        else:
            transaction = build_transaction(
                settings["accounts"],
                {**entry, "date": transaction_date},
            )
        created.append(transaction)
        projected_transactions.append(transaction)
    return created


def rename_category(settings, transactions, old_name, new_name):
    if not isinstance(old_name, str) or not isinstance(new_name, str):
        raise RequestError("Nama kategori harus berupa teks.")
    old_name = old_name.strip()
    new_name = new_name.strip()
    if not new_name or len(new_name) > 60:
        raise RequestError("Nama kategori harus terdiri dari 1 sampai 60 karakter.")

    category_index = next(
        (
            index
            for index, category in enumerate(settings["categories"])
            if category.casefold() == old_name.casefold()
        ),
        None,
    )
    if category_index is None:
        raise RequestError("Kategori yang akan diubah tidak ditemukan.", 404)
    if any(
        category.casefold() == new_name.casefold()
        for index, category in enumerate(settings["categories"])
        if index != category_index
    ):
        raise RequestError("Nama kategori tersebut sudah digunakan.")

    previous_name = settings["categories"][category_index]
    updated_settings = {
        **settings,
        "categories": list(settings["categories"]),
        "recurring_expenses": [dict(item) for item in settings["recurring_expenses"]],
    }
    updated_settings["categories"][category_index] = new_name

    updated_transactions = []
    for transaction in transactions:
        updated_transaction = dict(transaction)
        if updated_transaction.get("category", "").casefold() == previous_name.casefold():
            updated_transaction["category"] = new_name
        updated_transactions.append(updated_transaction)
    for expense in updated_settings["recurring_expenses"]:
        if expense["category"].casefold() == previous_name.casefold():
            expense["category"] = new_name

    return updated_settings, updated_transactions


def rename_account(settings, transactions, old_name, new_name):
    if not isinstance(old_name, str) or not isinstance(new_name, str):
        raise RequestError("Nama rekening/dompet harus berupa teks.")
    old_name = old_name.strip()
    new_name = new_name.strip()
    if not new_name or len(new_name) > 60:
        raise RequestError("Nama rekening/dompet harus terdiri dari 1 sampai 60 karakter.")
    account_index = next(
        (
            index
            for index, account in enumerate(settings["accounts"])
            if account.casefold() == old_name.casefold()
        ),
        None,
    )
    if account_index is None:
        raise RequestError("Rekening/dompet yang akan diubah tidak ditemukan.", 404)
    if any(
        account.casefold() == new_name.casefold()
        for index, account in enumerate(settings["accounts"])
        if index != account_index
    ):
        raise RequestError("Nama rekening/dompet tersebut sudah digunakan.")
    previous_name = settings["accounts"][account_index]
    updated_settings = {
        **settings,
        "accounts": list(settings["accounts"]),
        "recurring_expenses": [dict(item) for item in settings["recurring_expenses"]],
    }
    updated_settings["accounts"][account_index] = new_name
    updated_transactions = []
    for transaction in transactions:
        updated_transaction = dict(transaction)
        for key in ("account", "from_account", "to_account"):
            if updated_transaction.get(key, "").casefold() == previous_name.casefold():
                updated_transaction[key] = new_name
        updated_transactions.append(updated_transaction)
    for expense in updated_settings["recurring_expenses"]:
        if expense["account"].casefold() == previous_name.casefold():
            expense["account"] = new_name
    return updated_settings, updated_transactions


class MoneyManagerHandler(BaseHTTPRequestHandler):
    def send_json(self, payload, status=200):
        response = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(response)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise RequestError("Ukuran permintaan tidak valid.") from error
        if length < 1 or length > 65_536:
            raise RequestError("Ukuran data harus antara 1 byte dan 64 KB.")
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RequestError("Isi permintaan harus berupa JSON yang valid.") from error

    def require_trusted_origin(self):
        origin = self.headers.get("Origin")
        tailscale_user = self.headers.get("Tailscale-User-Login")
        if is_allowed_origin(origin, tailscale_user):
            return True
        self.send_json({"error": "Permintaan lintas situs tidak diizinkan."}, 403)
        return False

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                page = HTML_FILE.read_bytes()
            except OSError as error:
                self.send_json({"error": f"Halaman web tidak dapat dibaca: {error}"}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
            return
        if path != "/api/state":
            self.send_json({"error": "Halaman tidak ditemukan."}, 404)
            return
        try:
            with AUTO_EXPENSE_LOCK:
                transactions = read_transactions()
                settings = read_settings(transactions)
                settings, transactions, auto_expenses_created, settings_changed = (
                    apply_due_recurring_expenses(settings, transactions, date.today())
                )
                if auto_expenses_created:
                    write_json(DATA_FILE, transactions)
                if settings_changed:
                    write_json(SETTINGS_FILE, settings)
            rows = [
                {
                    "id": item.get("id") or f"legacy-{index}",
                    "type": item["type"],
                    "amount": item["amount"],
                    "category": item.get("category", ""),
                    "note": item.get("note", ""),
                    "date": item.get("date", ""),
                    "account": item.get("account", LEGACY_ACCOUNT),
                    "from_account": item.get("from_account", ""),
                    "to_account": item.get("to_account", ""),
                    "recurring_id": item.get("recurring_id", ""),
                }
                for index, item in enumerate(transactions)
            ]
            self.send_json(
                {
                    "transactions": rows,
                    "settings": settings,
                    "account_balances": account_balances(settings["accounts"], rows),
                    "auto_expenses_created": auto_expenses_created,
                }
            )
        except (OSError, json.JSONDecodeError, ValueError) as error:
            self.send_json({"error": f"Data aplikasi tidak dapat dibaca: {error}"}, 500)

    def do_POST(self):
        if not self.require_trusted_origin():
            return
        path = urlparse(self.path).path
        try:
            payload = self.read_json_body()
            if path == "/api/transactions":
                self.create_transaction(payload)
            elif path == "/api/transactions/batch":
                self.create_transaction_batch(payload)
            elif path == "/api/transfers":
                self.create_transfer(payload)
            elif path == "/api/settings":
                settings = validate_settings(payload)
                transactions = read_transactions()
                used_accounts = {
                    account
                    for transaction in transactions
                    for account in (
                        (transaction.get("account", LEGACY_ACCOUNT),)
                        if transaction["type"] in ("income", "expense")
                        else (transaction["from_account"], transaction["to_account"])
                    )
                }
                used_accounts.update(
                    expense["account"] for expense in settings["recurring_expenses"]
                )
                if not used_accounts.issubset(set(settings["accounts"])):
                    raise RequestError("Rekening yang sudah memiliki transaksi tidak dapat dihapus.")
                write_json(SETTINGS_FILE, settings)
                self.send_json({"settings": settings})
            elif path == "/api/categories/rename":
                if not isinstance(payload, dict):
                    raise RequestError("Data perubahan kategori tidak valid.")
                transactions = read_transactions()
                settings = read_settings(transactions)
                settings, transactions = rename_category(
                    settings,
                    transactions,
                    payload.get("old_name"),
                    payload.get("new_name"),
                )
                write_json(DATA_FILE, transactions)
                write_json(SETTINGS_FILE, settings)
                self.send_json({"settings": settings})
            elif path == "/api/accounts/rename":
                if not isinstance(payload, dict):
                    raise RequestError("Data perubahan rekening/dompet tidak valid.")
                transactions = read_transactions()
                settings = read_settings(transactions)
                settings, transactions = rename_account(
                    settings,
                    transactions,
                    payload.get("old_name"),
                    payload.get("new_name"),
                )
                write_json(DATA_FILE, transactions)
                write_json(SETTINGS_FILE, settings)
                self.send_json({"settings": settings})
            else:
                self.send_json({"error": "Endpoint tidak ditemukan."}, 404)
        except RequestError as error:
            self.send_json({"error": str(error)}, error.status)
        except (OSError, json.JSONDecodeError, ValueError) as error:
            self.send_json({"error": f"Data tidak dapat disimpan: {error}"}, 500)

    def create_transaction(self, payload):
        transactions = read_transactions()
        settings = read_settings(transactions)
        transactions.append(
            build_transaction(settings["accounts"], payload)
        )
        write_json(DATA_FILE, transactions)
        self.send_json({"success": True})

    def create_transaction_batch(self, payload):
        transactions = read_transactions()
        settings = read_settings(transactions)
        created = build_transaction_batch(settings, transactions, payload)
        transactions.extend(created)
        write_json(DATA_FILE, transactions)
        self.send_json({"success": True, "count": len(created)})

    def create_transfer(self, payload):
        transactions = read_transactions()
        accounts = read_settings(transactions)["accounts"]
        transactions.append(build_transfer(accounts, transactions, payload))
        write_json(DATA_FILE, transactions)
        self.send_json({"success": True})

    def do_DELETE(self):
        if not self.require_trusted_origin():
            return
        path = urlparse(self.path).path
        prefix = "/api/transactions/"
        if not path.startswith(prefix):
            self.send_json({"error": "Endpoint tidak ditemukan."}, 404)
            return
        transaction_id = unquote(path[len(prefix):])
        try:
            transactions = read_transactions()
            index = next(
                (
                    position
                    for position, item in enumerate(transactions)
                    if item.get("id") == transaction_id
                    or (not item.get("id") and f"legacy-{position}" == transaction_id)
                ),
                None,
            )
            if index is None:
                self.send_json({"error": "Transaksi tidak ditemukan."}, 404)
                return
            transactions.pop(index)
            write_json(DATA_FILE, transactions)
            self.send_json({"success": True})
        except (OSError, json.JSONDecodeError, ValueError) as error:
            self.send_json({"error": f"Transaksi tidak dapat dihapus: {error}"}, 500)

    def log_message(self, format_string, *args):
        print(f"[{self.log_date_time_string()}] {format_string % args}")


def main():
    server = ThreadingHTTPServer((HOST, PORT), MoneyManagerHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"Money Management berjalan di {url}")
    print("Tekan Ctrl+C untuk menghentikan server.")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer dihentikan.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()