"""
Tests for live database connections.

The SQLite-file tests always run. To also test real servers, set:
  QUERYPILOT_TEST_PG_URL     e.g. postgresql://writer:pw@127.0.0.1:5432/shop
  QUERYPILOT_TEST_MYSQL_URL  e.g. mysql://writer:pw@127.0.0.1:3306/shop
Use a user that CAN write, so the tests prove the read-only guard works.
Each database needs a function zap() that deletes rows from orders.
"""
import json
import os
import sqlite3
from unittest import mock

import pytest

pytest.importorskip("sqlalchemy")

from ai_engine import orchestrator as o  # noqa: E402
from data import db_connector as db  # noqa: E402
from utils.conversation_manager import ConversationManager  # noqa: E402

SEED = """
CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT, city TEXT);
CREATE TABLE orders (order_id INTEGER PRIMARY KEY,
                     customer_id INTEGER REFERENCES customers(customer_id), amount REAL);
INSERT INTO customers VALUES (1,'Ann','Paris'),(2,'Bob','Rome'),(3,'Cara','Paris');
INSERT INTO orders VALUES (1,1,50),(2,1,20),(3,2,99);
"""
TOP = ("SELECT c.name, SUM(o.amount) AS total FROM customers c "
       "JOIN orders o ON c.customer_id = o.customer_id GROUP BY c.name ORDER BY total DESC")


@pytest.fixture
def sqlite_bytes(tmp_path):
    path = tmp_path / "shop.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(SEED)
    connection.commit()
    connection.close()
    return path.read_bytes()


@pytest.fixture
def live(sqlite_bytes):
    """An uploaded SQLite file, connected the same way the app does it."""
    path = db.save_uploaded_sqlite(sqlite_bytes)
    details = db.details_for_sqlite_file("shop.sqlite")
    engine = db.connect(details, sqlite_path=path)
    schema, _ = db.introspect_schema(engine, details)
    yield details, engine, schema
    engine.dispose()
    db.remove_temp_file(path)


# --- connection details ------------------------------------------------------

def test_form_details_and_label():
    details = db.details_from_form("PostgreSQL", " db.example.com ", "", "shop", "me", "sales")
    assert details["port"] == 5432 and details["host"] == "db.example.com"
    assert db.describe(details) == "PostgreSQL · shop.sales on db.example.com"
    assert db.dialect_for(details) == "postgresql"


@pytest.mark.parametrize("args, message", [
    (("PostgreSQL", "", 5432, "shop", "u"), "host"),
    (("PostgreSQL", "h", 5432, "", "u"), "database name"),
    (("PostgreSQL", "postgresql://u:p@h/db", 5432, "shop", "u"), "URL"),
    (("PostgreSQL", "h", "abc", "shop", "u"), "number"),
])
def test_form_details_errors(args, message):
    with pytest.raises(db.DatabaseConnectionError, match=message):
        db.details_from_form(*args)


def test_bad_schema_name_rejected():
    with pytest.raises(db.DatabaseConnectionError, match="schema name"):
        db.details_from_form("PostgreSQL", "h", 5432, "shop", "u", 'x"; DROP')


def test_url_details_never_keep_the_password():
    details, password = db.details_from_url("postgres://reader:s3cret@db.host:6543/app?sslmode=require")
    assert password == "s3cret"
    assert "s3cret" not in json.dumps(details)
    assert details["db_type"] == "PostgreSQL" and details["port"] == 6543
    url = db.build_url(details, password)
    assert url.password == "s3cret" and url.query["sslmode"] == "require"
    assert url.drivername == "postgresql+psycopg2"


def test_url_errors():
    with pytest.raises(db.DatabaseConnectionError, match="aren't supported"):
        db.details_from_url("oracle://u:p@h/db")
    with pytest.raises(db.DatabaseConnectionError, match="database name"):
        db.details_from_url("mysql://u:p@h")


def test_non_sqlite_upload_rejected():
    with pytest.raises(db.DatabaseConnectionError, match="isn't a SQLite"):
        db.save_uploaded_sqlite(b"name,city\nAnn,Paris\n")


def test_unreachable_server_is_friendly():
    details = db.details_from_form("PostgreSQL", "127.0.0.1", 1, "shop", "u")
    with pytest.raises(db.DatabaseConnectionError) as error:
        db.connect(details, "pw")
    assert "127.0.0.1:1" in str(error.value) or "driver" in str(error.value)


# --- schema ------------------------------------------------------------------

def test_introspection_matches_project_schema_format(live):
    _, _, schema = live
    tables = {t["name"]: t for t in schema["tables"]}
    assert set(tables) == {"customers", "orders"}
    customer_id = tables["orders"]["columns"][1]
    assert customer_id["foreign_key"] == {"table": "customers", "column": "customer_id"}
    assert tables["customers"]["columns"][0]["primary_key"] is True


# --- running queries -----------------------------------------------------------

def test_select_runs_with_percent_signs(live):
    details, engine, _ = live
    result = db.run_query(engine, details, "SELECT name FROM customers WHERE city LIKE '%ar%'")
    assert result["success"] and list(result["dataframe"]["name"]) == ["Ann", "Cara"]


def test_writes_and_multiple_statements_blocked(live):
    details, engine, _ = live
    assert "read-only" in db.run_query(engine, details, "DELETE FROM orders")["error"]
    assert "one statement" in db.run_query(engine, details, "SELECT 1; DROP TABLE orders")["error"]
    assert db.run_query(engine, details, "SELECT COUNT(*) AS n FROM orders")["dataframe"]["n"][0] == 3


def test_row_limit_and_timeout(live):
    details, engine, _ = live
    capped = db.run_query(engine, details, "SELECT * FROM orders", max_rows=2)
    assert capped["truncated"] and capped["row_count"] == 2
    slow = ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
            "SELECT COUNT(*) FROM r")
    result = db.run_query(engine, details, slow, timeout_seconds=1)
    assert not result["success"] and "longer than" in result["error"]


# --- context and the full chat flow -------------------------------------------

def make_context(details, schema):
    context = db.DatabaseContext(ConversationManager())
    context.attach_database(details, schema)
    return context


def test_context_memory_roundtrip(live):
    details, _, schema = live
    context = make_context(details, schema)
    assert context.active_dialect == "sqlite" and context.combined_schema == schema
    restored = db.DatabaseContext.from_memory(json.loads(json.dumps(context.to_memory())))
    assert restored.has_database and restored.db_details == details

    pg = make_context(db.details_from_form("PostgreSQL", "h", 5432, "shop", "u"), schema)
    assert pg.active_dialect == "postgresql"
    assert "password" not in json.dumps(pg.to_memory()).lower()


def test_question_runs_on_database(live):
    details, engine, schema = live
    context = make_context(details, schema)
    with mock.patch.object(o, "generate_sql", return_value=TOP):
        result = o.handle_message("who spent most?", context)
    result = db.run_result_on_database(result, context, engine)
    assert result["execution"]["success"]
    assert result["execution"]["dataframe"].iloc[0]["name"] == "Bob"
    assert "from SQLite · shop.sqlite" in result["text"]
    assert "returned **2** row(s)" in context.manager.get_history()[-1]["content"]


def test_database_error_is_repaired_once(live):
    details, engine, schema = live
    context = make_context(details, schema)
    broken = "SELECT name FROM customers ORDER BY nosuchfunc(name)"
    fixed = {"success": True, "corrected_sql": "SELECT name FROM customers ORDER BY name",
             "validation": {"valid": True, "errors": []}, "explanation": "removed bad function",
             "diagnosis": "x", "message": ""}
    with mock.patch.object(o, "generate_sql", return_value=broken), \
         mock.patch.object(db, "diagnose_sql_error", return_value=fixed) as repair:
        result = o.handle_message("list names", context)
        result = db.run_result_on_database(result, context, engine)
    assert repair.called and result["execution"]["success"]
    assert context.manager.get_latest_sql() == fixed["corrected_sql"]
    assert "fixed it" in result["explanation"]


def test_saved_chat_without_connection_asks_to_reconnect(live):
    details, _, schema = live
    context = make_context(details, schema)
    with mock.patch.object(o, "generate_sql", return_value=TOP):
        result = o.handle_message("who spent most?", context)
    result = db.run_result_on_database(result, context, None)
    assert result["execution"] is None and "Reconnect" in result["text"]


# --- real servers (optional) ----------------------------------------------------

@pytest.mark.parametrize("env", ["QUERYPILOT_TEST_PG_URL", "QUERYPILOT_TEST_MYSQL_URL"])
def test_real_server_is_read_only(env):
    url = os.getenv(env)
    if not url:
        pytest.skip(f"{env} not set")
    details, password = db.details_from_url(url)
    engine = db.connect(details, password)
    try:
        schema, _ = db.introspect_schema(engine, details)
        assert {"customers", "orders"} <= {t["name"] for t in schema["tables"]}
        ok = db.run_query(engine, details, "SELECT name FROM customers WHERE name LIKE '%a%'")
        assert ok["success"]
        before = db.run_query(engine, details, "SELECT COUNT(*) AS n FROM orders")["dataframe"].iloc[0, 0]
        # zap() deletes rows but looks like a harmless SELECT to the validator.
        hidden_write = db.run_query(engine, details, "SELECT zap()")
        assert not hidden_write["success"] and "read-only" in hidden_write["error"]
        after = db.run_query(engine, details, "SELECT COUNT(*) AS n FROM orders")["dataframe"].iloc[0, 0]
        assert before == after
        sleep = "SELECT pg_sleep(3)" if "PG" in env else "SELECT SLEEP(3)"
        timed = db.run_query(engine, details, sleep, timeout_seconds=1)
        assert not timed["success"] and "longer than" in timed["error"]
    finally:
        engine.dispose()
