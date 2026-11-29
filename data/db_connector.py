"""
Live database connections for QueryPilot.

Lets a user connect a real database server (PostgreSQL, MySQL/MariaDB,
SQL Server) or upload a SQLite file, then ask questions and see real results.

How it fits the rest of the project:

1. connect()            builds a SQLAlchemy engine and checks the login works.
2. introspect_schema()  reads the tables, columns and keys straight from the
                        database and returns the same schema dictionary the
                        rest of the project already uses (CSV upload and pasted
                        CREATE TABLE produce the same shape).
3. DatabaseContext      a drop-in AssistantContext that also knows about the
                        connected database, so the orchestrator writes SQL in
                        the database's own dialect.
4. run_result_on_database()  runs a validated query on the live database,
                        with one automatic repair if the database rejects it.

Safety, in layers:
- The validator already rejects anything that isn't a single SELECT.
- run_query() checks that again just before running.
- PostgreSQL and MySQL queries run inside a READ ONLY transaction, so the
  database itself refuses writes. SQLite files are opened read-only.
- Every query has a time limit and a row limit, and is rolled back afterwards.
- Passwords are never saved. Only the host, database name and username are
  stored with the chat, so reopening a chat asks for the password again.

Still: connect with a read-only database user. That is the strongest guard.
"""

import datetime
import decimal
import os
import re
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import pandas as pd
import sqlglot

from ai_engine.orchestrator import AssistantContext
from ai_engine.sql_refiner import diagnose_sql_error
from schema.schema_parser import merge_schemas
from schema.schema_processor import validate_schema
from validation.sql_validator import check_statement_type, normalize_dialect

try:
    from config import MAX_RESULT_ROWS
except ImportError:  # pragma: no cover
    MAX_RESULT_ROWS = 1000


# Each supported database: SQLAlchemy driver, default port, SQL dialect used by
# the generator and validator, and the pip package that provides the driver.
DATABASES = {
    "PostgreSQL": {
        "driver": "postgresql+psycopg2", "port": 5432, "dialect": "postgresql",
        "package": "psycopg2-binary", "has_namespace": True,
    },
    "MySQL / MariaDB": {
        "driver": "mysql+pymysql", "port": 3306, "dialect": "mysql",
        "package": "pymysql",
    },
    "SQL Server": {
        "driver": "mssql+pymssql", "port": 1433, "dialect": "tsql",
        "package": "pymssql",
    },
    "SQLite file": {
        "driver": "sqlite", "port": None, "dialect": "sqlite",
        "package": None, "is_file": True,
    },
}

# URL schemes people paste (postgres://, mariadb://, ...) and what they mean.
URL_SCHEMES = {
    "postgresql": "PostgreSQL", "postgres": "PostgreSQL",
    "mysql": "MySQL / MariaDB", "mariadb": "MySQL / MariaDB",
    "mssql": "SQL Server", "sqlserver": "SQL Server",
}

CONNECT_TIMEOUT_SECONDS = 10
QUERY_TIMEOUT_SECONDS = 30
MAX_TABLES = 60
MAX_COLUMNS_PER_TABLE = 80

_NAMESPACE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


class DatabaseConnectionError(ValueError):
    """A connection problem explained in plain English."""


# =============================================================================
# Connection details (what gets saved with a chat: never the password)
# =============================================================================

def details_from_form(db_type, host, port, database, username, namespace=""):
    """Build connection details from the 'Host and login' form."""
    if db_type not in DATABASES or DATABASES[db_type].get("is_file"):
        raise DatabaseConnectionError("Pick a database type.")

    host = (host or "").strip()
    if "://" in host:
        raise DatabaseConnectionError(
            "That looks like a connection URL. Paste it in the 'Connection URL' tab instead."
        )
    if not host:
        raise DatabaseConnectionError("Enter the server's host name or IP address.")
    if not (database or "").strip():
        raise DatabaseConnectionError("Enter the database name.")

    namespace = (namespace or "").strip()
    if namespace and not _NAMESPACE_PATTERN.match(namespace):
        raise DatabaseConnectionError(
            "The schema name can only contain letters, numbers and underscores."
        )

    try:
        port = int(port or DATABASES[db_type]["port"])
    except (TypeError, ValueError):
        raise DatabaseConnectionError("The port must be a number.") from None

    return {
        "db_type": db_type,
        "mode": "form",
        "host": host,
        "port": port,
        "database": database.strip(),
        "username": (username or "").strip(),
        "namespace": namespace if DATABASES[db_type].get("has_namespace") else "",
    }


def details_from_url(url_text, namespace=""):
    """
    Build connection details from a pasted URL such as
    postgresql://user:password@host:5432/dbname?sslmode=require

    Returns (details, password). The password is kept out of the details.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    url_text = (url_text or "").strip()
    if not url_text:
        raise DatabaseConnectionError("Paste a connection URL.")

    try:
        url = make_url(url_text)
    except ArgumentError:
        raise DatabaseConnectionError(
            "That connection URL isn't valid. It should look like "
            "postgresql://user:password@host:5432/dbname"
        ) from None

    scheme = url.drivername.split("+")[0].lower()
    db_type = URL_SCHEMES.get(scheme)
    if db_type is None:
        raise DatabaseConnectionError(
            f"'{scheme}' databases aren't supported. Use PostgreSQL, MySQL/MariaDB or SQL Server."
        )
    if not url.host:
        raise DatabaseConnectionError("The connection URL needs a host name.")
    if not url.database:
        raise DatabaseConnectionError("The connection URL needs a database name at the end.")

    namespace = (namespace or "").strip()
    if namespace and not _NAMESPACE_PATTERN.match(namespace):
        raise DatabaseConnectionError(
            "The schema name can only contain letters, numbers and underscores."
        )

    password = url.password
    # url.set(password=None) means "leave unchanged", so replace it explicitly.
    safe_url = url.set(drivername=DATABASES[db_type]["driver"])._replace(password=None)

    details = {
        "db_type": db_type,
        "mode": "url",
        "url": safe_url.render_as_string(hide_password=False),
        "host": url.host,
        "port": url.port or DATABASES[db_type]["port"],
        "database": url.database,
        "username": url.username or "",
        "namespace": namespace if DATABASES[db_type].get("has_namespace") else "",
    }
    return details, password


def details_for_sqlite_file(filename):
    return {
        "db_type": "SQLite file", "mode": "file", "host": "", "port": None,
        "database": filename or "database.sqlite", "username": "", "namespace": "",
    }


def describe(details):
    """Short human label, e.g. 'PostgreSQL · shop on db.example.com'."""
    if not details:
        return ""
    if details.get("mode") == "file":
        return f"SQLite · {details.get('database')}"
    text = f"{details['db_type'].split(' /')[0]} · {details.get('database')}"
    if details.get("namespace"):
        text += f".{details['namespace']}"
    if details.get("host"):
        text += f" on {details['host']}"
    return text


def dialect_for(details):
    return DATABASES.get((details or {}).get("db_type"), {}).get("dialect", "sqlite")


def build_url(details, password=None):
    """Turn saved details plus a password into a SQLAlchemy URL."""
    from sqlalchemy.engine import URL, make_url

    config = DATABASES[details["db_type"]]
    password = password or None

    if details.get("mode") == "url":
        url = make_url(details["url"]).set(drivername=config["driver"])
        return url.set(password=password) if password else url

    query = {"charset": "utf8mb4"} if config["driver"].startswith("mysql") else {}
    return URL.create(
        config["driver"],
        username=details.get("username") or None,
        password=password,
        host=details.get("host"),
        port=details.get("port"),
        database=details.get("database"),
        query=query,
    )


# =============================================================================
# Connecting
# =============================================================================

def save_uploaded_sqlite(raw_bytes):
    """
    Write an uploaded SQLite file to a temporary file and return its path.
    The caller deletes it with remove_temp_file() when disconnecting.
    """
    if not raw_bytes or not raw_bytes.startswith(b"SQLite format 3\x00"):
        raise DatabaseConnectionError(
            "That file isn't a SQLite database. Upload a .db, .sqlite or .sqlite3 file."
        )
    handle = tempfile.NamedTemporaryFile(prefix="querypilot_", suffix=".sqlite", delete=False)
    with handle:
        handle.write(raw_bytes)
    return handle.name


def remove_temp_file(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def connect(details, password=None, sqlite_path=None):
    """
    Create an engine and make sure we can actually log in.
    Returns the SQLAlchemy engine, or raises DatabaseConnectionError.
    """
    from sqlalchemy import create_engine, text

    config = DATABASES.get((details or {}).get("db_type"))
    if config is None:
        raise DatabaseConnectionError("Pick a database type.")

    if config.get("is_file"):
        if not sqlite_path:
            raise DatabaseConnectionError("Upload the SQLite file again to reconnect.")
        uri = Path(sqlite_path).resolve().as_uri() + "?mode=ro"

        def open_read_only():
            connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
            connection.execute("PRAGMA query_only = ON")
            return connection

        engine = create_engine("sqlite://", creator=open_read_only)
    else:
        connect_args = {
            "postgresql+psycopg2": {"connect_timeout": CONNECT_TIMEOUT_SECONDS},
            "mysql+pymysql": {"connect_timeout": CONNECT_TIMEOUT_SECONDS},
            "mssql+pymssql": {"login_timeout": CONNECT_TIMEOUT_SECONDS,
                              "timeout": QUERY_TIMEOUT_SECONDS},
        }[config["driver"]]
        try:
            engine = create_engine(
                build_url(details, password),
                connect_args=connect_args,
                pool_pre_ping=True,
                pool_recycle=1800,
                pool_size=2,
                max_overflow=2,
            )
        except (ImportError, ModuleNotFoundError):
            raise DatabaseConnectionError(
                f"The {details['db_type']} driver isn't installed. "
                f"Run:  pip install {config['package']}"
            ) from None

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as error:
        engine.dispose()
        raise DatabaseConnectionError(_friendly_connect_error(error, details)) from None

    return engine


def _error_text(error):
    """The useful part of a database driver error."""
    original = getattr(error, "orig", None) or error
    args = getattr(original, "args", ())
    # PyMySQL / pymssql errors look like (1054, "Unknown column ...")
    if len(args) >= 2 and isinstance(args[0], int):
        message = args[1]
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        text = str(message)
    else:
        text = str(original)
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    # Drop pymssql's "DB-Lib error message ..." trailers.
    lines = [line for line in lines if not line.startswith("DB-Lib error")]
    return lines[0] if lines else "Unknown database error."


def _friendly_connect_error(error, details):
    raw = _error_text(error)
    low = str(getattr(error, "orig", error)).lower()
    where = f"{details.get('host')}:{details.get('port')}"

    if isinstance(error, (ImportError, ModuleNotFoundError)) or "no module named" in low:
        package = DATABASES[details["db_type"]]["package"]
        return f"The {details['db_type']} driver isn't installed. Run:  pip install {package}"
    if "password authentication failed" in low or "access denied" in low or "login failed" in low:
        return "The database rejected that username or password."
    if "no password supplied" in low or "password is required" in low:
        return "This database needs a password."
    if ("could not translate host name" in low or "name or service not known" in low
            or "nodename nor servname" in low or "getaddrinfo failed" in low
            or "unknown mysql server host" in low or "unknown host" in low):
        return f"Couldn't find a server called '{details.get('host')}'. Check the host name."
    if "connection refused" in low or "can't connect to" in low:
        return (f"Nothing answered at {where}. Check the host and port, and that the server "
                "accepts connections from outside (firewall / allowed IPs).")
    if "timeout" in low or "timed out" in low:
        return (f"Timed out connecting to {where}. The server may be blocking this machine. "
                "Cloud databases often need you to allow this app's IP address.")
    if "does not exist" in low and "database" in low or "unknown database" in low:
        return f"There's no database called '{details.get('database')}' on that server."
    if "ssl" in low:
        return f"SSL problem: {raw}. For cloud databases, add ?sslmode=require to the URL."
    return f"Couldn't connect: {raw}"


# =============================================================================
# Reading the schema
# =============================================================================

def _type_name(column_type):
    try:
        name = str(column_type).strip()
    except Exception:
        name = type(column_type).__name__
    return name if name and name.upper() != "NULL" else "UNKNOWN"


def introspect_schema(engine, details):
    """
    Read tables, views, columns, primary keys and foreign keys from the
    database. Returns (schema, notes): the project's schema dictionary and a
    list of short notes about anything that was skipped.
    """
    from sqlalchemy import inspect

    namespace = (details or {}).get("namespace") or None
    notes = []

    try:
        inspector = inspect(engine)
        table_names = inspector.get_table_names(schema=namespace)
        try:
            view_names = inspector.get_view_names(schema=namespace)
        except NotImplementedError:
            view_names = []
    except Exception as error:
        raise DatabaseConnectionError(f"Couldn't read the tables: {_error_text(error)}") from None

    names = [n for n in sorted(table_names) if not n.lower().startswith("sqlite_")]
    views = [n for n in sorted(view_names) if n not in names]

    if not names and not views:
        where = f" in schema '{namespace}'" if namespace else ""
        raise DatabaseConnectionError(
            f"Connected, but there are no tables{where} that this user can see."
        )

    everything = [(n, False) for n in names] + [(n, True) for n in views]
    if len(everything) > MAX_TABLES:
        notes.append(
            f"The database has {len(everything)} tables and views; I loaded the first {MAX_TABLES}. "
            "For a specific area, reconnect with a schema name."
        )
        everything = everything[:MAX_TABLES]

    tables, foreign_keys, seen_tables = [], [], set()

    for name, is_view in everything:
        if name.lower() in seen_tables:
            notes.append(f"Skipped '{name}' (another table differs only by letter case).")
            continue
        try:
            columns_info = inspector.get_columns(name, schema=namespace)
            primary = set() if is_view else set(
                (inspector.get_pk_constraint(name, schema=namespace) or {}).get("constrained_columns") or []
            )
            fks = [] if is_view else inspector.get_foreign_keys(name, schema=namespace)
        except Exception as error:
            notes.append(f"Skipped '{name}': {_error_text(error)}")
            continue

        columns, seen_columns = [], set()
        for info in columns_info[:MAX_COLUMNS_PER_TABLE]:
            column_name = info["name"]
            if column_name.lower() in seen_columns:
                continue
            seen_columns.add(column_name.lower())
            columns.append({
                "name": column_name,
                "type": _type_name(info.get("type")),
                "primary_key": column_name in primary,
            })
        if len(columns_info) > MAX_COLUMNS_PER_TABLE:
            notes.append(f"'{name}' has {len(columns_info)} columns; I loaded the first {MAX_COLUMNS_PER_TABLE}.")
        if not columns:
            continue

        seen_tables.add(name.lower())
        tables.append({"name": name, "columns": columns})

        for fk in fks:
            local, remote = fk.get("constrained_columns") or [], fk.get("referred_columns") or []
            if len(local) == 1 and len(remote) == 1 and fk.get("referred_table"):
                foreign_keys.append((name, local[0], fk["referred_table"], remote[0]))

    if not tables:
        raise DatabaseConnectionError("Connected, but couldn't read any table definitions.")

    _attach_foreign_keys(tables, foreign_keys)

    schema = {"tables": tables}
    if validate_schema(schema):
        # Something unusual about the keys: keep the tables, drop the links.
        for table in tables:
            for column in table["columns"]:
                column.pop("foreign_key", None)
        errors = validate_schema(schema)
        if errors:
            raise DatabaseConnectionError("Couldn't use this database's structure: " + errors[0])

    return schema, notes


def _attach_foreign_keys(tables, foreign_keys):
    """Add foreign keys that point at a primary key of a loaded table."""
    by_name = {t["name"].lower(): t for t in tables}
    for table_name, column_name, ref_table, ref_column in foreign_keys:
        source, target = by_name.get(table_name.lower()), by_name.get(ref_table.lower())
        if not source or not target:
            continue
        target_column = next((c for c in target["columns"]
                              if c["name"].lower() == ref_column.lower()), None)
        if not target_column or not target_column["primary_key"]:
            continue
        for column in source["columns"]:
            if column["name"].lower() == column_name.lower():
                column["foreign_key"] = {"table": target["name"], "column": target_column["name"]}


# =============================================================================
# Running queries
# =============================================================================

def _assert_single_select(sql, dialect):
    """Last check before touching a real database: one read-only statement."""
    try:
        statements = [s for s in sqlglot.parse(sql, read=normalize_dialect(dialect)) if s is not None]
    except Exception as error:
        raise DatabaseConnectionError(f"The SQL couldn't be parsed: {error}") from None
    if len(statements) != 1:
        raise DatabaseConnectionError("Only one statement can run at a time.")
    if not check_statement_type(statements[0]):
        raise DatabaseConnectionError("Only read-only SELECT queries can run on your database.")


def _guard_statements(details, timeout_seconds):
    """
    Statements run before every query, inside the same transaction.
    They make the database itself refuse writes and stop slow queries.
    """
    db_type = details["db_type"]
    milliseconds = int(timeout_seconds * 1000)

    if db_type == "PostgreSQL":
        statements = ["SET TRANSACTION READ ONLY",
                      f"SET LOCAL statement_timeout = {milliseconds}"]
        if details.get("namespace"):
            statements.append(f'SET LOCAL search_path TO "{details["namespace"]}", public')
        return statements, []
    if db_type == "MySQL / MariaDB":
        # Timeout settings differ between MySQL and MariaDB; try both quietly.
        optional = [f"SET SESSION MAX_EXECUTION_TIME = {milliseconds}",
                    f"SET SESSION max_statement_time = {timeout_seconds}"]
        return ["START TRANSACTION READ ONLY"], optional
    if db_type == "SQL Server":
        return ["SET LOCK_TIMEOUT 10000"], []
    return [], []


def _clean_value(value):
    """Make driver-specific values display and save nicely."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        return f"<{len(data)} bytes>"
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)) and not isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return str(value)
    if isinstance(value, (dict, list, tuple, set)):
        return str(value)
    return value


def _unique_columns(names):
    seen, result = {}, []
    for name in names:
        name = str(name) if name not in (None, "") else "column"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        result.append(name)
    return result


def run_query(engine, details, sql, max_rows=MAX_RESULT_ROWS, timeout_seconds=QUERY_TIMEOUT_SECONDS):
    """
    Run one validated SELECT on the live database and return the same result
    dictionary as data/query_executor.execute_query():
    {success, dataframe, row_count, truncated, execution_time, error}
    """
    try:
        _assert_single_select(sql, dialect_for(details))
    except DatabaseConnectionError as error:
        return {"success": False, "error": str(error), "dataframe": None, "blocked": True}

    required, optional = _guard_statements(details, timeout_seconds)
    start = time.monotonic()

    try:
        with engine.connect() as connection:
            # Use the driver's own cursor with no parameters, so characters
            # like % in LIKE '%abc%' are sent exactly as written.
            dbapi = connection.connection
            cursor = dbapi.cursor()
            sqlite_raw = None
            try:
                for statement in optional:
                    try:
                        cursor.execute(statement)
                    except Exception:
                        dbapi.rollback()
                for statement in required:
                    cursor.execute(statement)

                if details["db_type"] == "SQLite file":
                    sqlite_raw = dbapi.driver_connection
                    deadline = start + timeout_seconds
                    sqlite_raw.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)

                cursor.execute(sql)
                if cursor.description is None:
                    raise DatabaseConnectionError("The query didn't return a result table.")
                columns = _unique_columns([column[0] for column in cursor.description])
                rows = cursor.fetchmany(max_rows + 1)
            finally:
                if sqlite_raw is not None:
                    sqlite_raw.set_progress_handler(None, 0)
                try:
                    cursor.close()
                finally:
                    dbapi.rollback()  # never keep anything, even by accident

        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        dataframe = pd.DataFrame(
            [[_clean_value(v) for v in row] for row in rows], columns=columns,
        )
        return {
            "success": True,
            "dataframe": dataframe,
            "row_count": len(dataframe),
            "truncated": truncated,
            "execution_time": round(time.monotonic() - start, 4),
            "error": None,
        }

    except DatabaseConnectionError as error:
        return {"success": False, "error": str(error), "dataframe": None}
    except Exception as error:
        return {"success": False, "error": _friendly_query_error(error, timeout_seconds),
                "dataframe": None, "timed_out": _is_timeout(error)}


def _is_timeout(error):
    low = str(getattr(error, "orig", error)).lower()
    return any(marker in low for marker in (
        "statement timeout", "max_statement_time", "maximum statement execution time",
        "execution was interrupted", "interrupted", "timeout expired", "query timeout",
    ))


def _friendly_query_error(error, timeout_seconds):
    low = str(getattr(error, "orig", error)).lower()
    if _is_timeout(error):
        return (f"The query took longer than {timeout_seconds} seconds and was stopped. "
                "Try adding filters or a LIMIT.")
    if "read-only transaction" in low or "read only transaction" in low or "readonly" in low:
        return "Blocked: the connection is read-only, so the database refused to change anything."
    if "server closed the connection" in low or "lost connection" in low or "gone away" in low:
        return "The database connection dropped. Disconnect and connect again."
    return _error_text(error)


# =============================================================================
# Context that knows about the connected database
# =============================================================================

class DatabaseContext(AssistantContext):
    """
    AssistantContext plus a live database. The orchestrator uses
    combined_schema and active_dialect, so it automatically writes SQL for the
    connected database without any changes to the orchestrator itself.
    """

    def __init__(self, manager):
        super().__init__(manager)
        self.db_schema = None
        self.db_details = None

    @property
    def has_database(self):
        return bool(self.db_details and self.db_schema)

    @property
    def combined_schema(self):
        return merge_schemas(self.user_schema, self.csv_schema, self.db_schema)

    @property
    def active_dialect(self):
        if self.has_csv:
            return "sqlite"
        if self.has_database:
            return dialect_for(self.db_details)
        return self.dialect

    def attach_database(self, details, schema):
        """Connected: the database replaces any CSV data in this chat."""
        self.db_details = details
        self.db_schema = schema
        self.csv_data = None
        self.sync_manager()

    def detach_database(self):
        self.db_details = None
        self.db_schema = None
        self.sync_manager()

    def to_memory(self):
        memory = super().to_memory()
        memory["db_schema"] = self.db_schema
        memory["db_details"] = self.db_details  # no password in here
        return memory

    @classmethod
    def from_memory(cls, memory, csv_data=None):
        context = super().from_memory(memory, csv_data)
        memory = memory or {}
        context.db_schema = memory.get("db_schema")
        context.db_details = memory.get("db_details")
        context.sync_manager()
        return context


# =============================================================================
# Running an orchestrator result on the database
# =============================================================================

def run_result_on_database(result, context, engine):
    """
    Take a result from orchestrator.handle_message(). If it holds a validated
    query, run it on the live database (repairing it once if the database
    rejects it) and return the updated result.
    """
    if not context.has_database or result.get("kind") != "sql":
        return result
    if not (result.get("validation") or {}).get("valid") or result.get("execution"):
        return result

    from ai_engine.orchestrator import pretty_sql

    label = describe(context.db_details)

    if engine is None:
        result["text"] = ("Here's your query. It passed validation. "
                          "Reconnect your database in the sidebar to run it.")
        _update_history(context, result)
        return result

    sql = context.manager.get_latest_sql() or result["sql"]
    execution = run_query(engine, context.db_details, sql)

    can_repair = not execution["success"] and not execution.get("blocked") and not execution.get("timed_out")
    if can_repair:
        try:
            outcome = diagnose_sql_error(
                schema=context.combined_schema,
                previous_sql=sql,
                error_message=f"{context.db_details['db_type']} error: {execution['error']}",
                sql_dialect=context.active_dialect,
                conversation_history=context.manager.get_recent_history(limit=10),
            )
        except (ValueError, RuntimeError):
            outcome = None
        if (outcome and outcome.get("success") and outcome.get("corrected_sql")
                and (outcome.get("validation") or {}).get("valid")):
            retry = run_query(engine, context.db_details, outcome["corrected_sql"])
            if retry["success"]:
                sql, execution = outcome["corrected_sql"], retry
                context.manager.set_latest_sql(sql)
                result["sql"] = pretty_sql(sql, context.active_dialect)
                result["validation"] = outcome["validation"]
                result["explanation"] = ("The first version failed on your database, so I fixed it: "
                                         + (outcome.get("explanation") or ""))

    result["execution"] = execution
    if execution["success"]:
        result["text"] = f"Here's your query. It returned **{execution['row_count']}** row(s) from {label}."
    else:
        result["text"] = "Here's your query, but your database rejected it."
    _update_history(context, result)
    return result


def _update_history(context, result):
    """Keep the conversation memory in step with what the user actually saw."""
    history = context.manager.history
    if history and history[-1]["role"] == "assistant":
        summary = result["text"]
        if result.get("sql"):
            summary += f"\n\nSQL:\n{result['sql']}"
        execution = result.get("execution") or {}
        if execution.get("error"):
            summary += f"\n\nDatabase error: {execution['error']}"
        history[-1]["content"] = summary
