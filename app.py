"""
QueryPilot: AI-powered SQL assistant.

Run with:  streamlit run app.py

This file wires the interface together: session state, the sidebar, saving
and loading chats, live database connections, and the main chat area. The
decisions about each message live in ai_engine/orchestrator.py, database
connections in data/db_connector.py, and visual pieces in ui/.
"""

from pathlib import Path

import streamlit as st

from config import (
    APP_ICON, APP_NAME, DIALECTS, MAX_SAVED_CHATS_SHOWN,
    SAMPLE_DATA_QUESTIONS, SAMPLE_SCHEMA, SCHEMA_QUESTIONS,
)

st.set_page_config(
    page_title=f"{APP_NAME} · AI SQL Assistant",
    page_icon=APP_ICON,
    layout="wide",
    initial_sidebar_state="expanded",
)

from ai_engine.gemini_client import api_key_configured, get_model  # noqa: E402
from ai_engine.orchestrator import handle_message  # noqa: E402
from data import db_connector as db  # noqa: E402
from data.csv_processor import process_csv_files  # noqa: E402
from ui import components as ui  # noqa: E402
from ui.styles import inject_css  # noqa: E402
from utils import chat_store  # noqa: E402
from utils.conversation_manager import ConversationManager  # noqa: E402
from utils.helpers import make_chat_title, time_ago  # noqa: E402

SAMPLE_DIR = Path(__file__).resolve().parent / "sample_data"

# Add the live-database option to the "How it works" guide.
if "Connect a live database" not in ui.GUIDE_MARKDOWN:
    ui.GUIDE_MARKDOWN += """
#### Connect a live database
Click **Connect a database** in the sidebar and pick PostgreSQL, MySQL/MariaDB,
SQL Server, or upload a SQLite file. Enter the host and login, or paste a
connection URL such as `postgresql://user:password@host:5432/dbname`.
QueryPilot reads your tables automatically, writes SQL in your database's
dialect, and **runs it on your database** so you see real results.

- Queries are **read-only** (the database itself refuses changes on PostgreSQL
  and MySQL), time-limited and capped in rows.
- Your **password is never saved**. Reopening a saved chat asks for it again.
- For the strongest protection, connect with a read-only database user.
- Cloud databases may need you to allow this app's IP address.
"""


# =============================================================================
# Session state
# =============================================================================

def fresh_context():
    return db.DatabaseContext(ConversationManager())


def init_state():
    chat_store.init_db()
    defaults = {
        "context": None,
        "messages": [],
        "chat_id": None,          # None until the chat has something worth saving
        "chat_title": "New chat",
        "pending_prompt": None,
        "csv_signature": None,
        "uploader_key": 0,
        "flash": None,            # one-off message shown after a rerun
        "db_engine": None,        # live connection: kept in memory only, never saved
        "db_temp_file": None,     # path of an uploaded SQLite file
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value
    if st.session_state.context is None:
        st.session_state.context = fresh_context()


def ctx():
    return st.session_state.context


def db_connected():
    return ctx().has_database and st.session_state.db_engine is not None


# =============================================================================
# Saving and loading chats
# =============================================================================

def persist(save_datasets=False):
    """Save the current chat (creating it on first save)."""
    state = st.session_state
    if not state.messages:
        return
    if state.chat_id is None:
        state.chat_id = chat_store.new_chat_id()
        first_user = next((m["content"] for m in state.messages if m["role"] == "user"), None)
        if first_user:
            state.chat_title = make_chat_title(first_user)
        elif ctx().has_database:
            state.chat_title = make_chat_title("Database: " + ctx().db_details["database"])
        elif ctx().has_csv:
            state.chat_title = make_chat_title("Data: " + ", ".join(ctx().csv_data["dataframes"]))
        save_datasets = True
    elif (state.chat_title in ("New chat", "Schema setup")
          or state.chat_title.startswith(("Data: ", "Database: "))):
        # Upgrade a placeholder title once the user asks a real question.
        questions = [m["content"] for m in state.messages if m["role"] == "user"]
        real = [q for q in questions if "create table" not in q.lower()]
        if real:
            state.chat_title = make_chat_title(real[0])

    chat_store.save_chat(
        state.chat_id, state.chat_title, ctx().to_memory(), state.messages,
        csv_data=ctx().csv_data, save_datasets=save_datasets,
    )


def start_new_chat():
    close_database()
    state = st.session_state
    state.context = fresh_context()
    state.messages = []
    state.chat_id = None
    state.chat_title = "New chat"
    state.csv_signature = None
    state.uploader_key += 1


def open_chat(chat_id):
    saved = chat_store.load_chat(chat_id)
    if saved is None:
        st.session_state.flash = "That chat no longer exists."
        return
    close_database()
    state = st.session_state
    state.context = db.DatabaseContext.from_memory(saved["memory"], saved["csv_data"])
    state.messages = saved["messages"]
    state.chat_id = saved["id"]
    state.chat_title = saved["title"]
    state.csv_signature = None
    state.uploader_key += 1


def rename_current_chat(new_title):
    if st.session_state.chat_id:
        chat_store.rename_chat(st.session_state.chat_id, new_title)
        st.session_state.chat_title = (new_title or "").strip()[:80] or "Untitled chat"


def delete_current_chat():
    if st.session_state.chat_id:
        chat_store.delete_chat(st.session_state.chat_id)
    start_new_chat()
    st.session_state.flash = "Chat deleted."


# =============================================================================
# Data actions: CSV files
# =============================================================================

def announce_csv(prefix):
    data = ctx().csv_data
    names = ", ".join(f"`{name}`" for name in data["dataframes"])
    rows = sum(len(df) for df in data["dataframes"].values())
    st.session_state.messages.append({
        "role": "assistant",
        "result": {
            "kind": "schema",
            "text": f"{prefix} {names} ({rows:,} rows in total). "
                    "Here's what I found. Ask me anything about it.",
            "schema": data["schema"],
        },
    })


def load_sample_data():
    files = sorted(SAMPLE_DIR.glob("*.csv"))
    try:
        data = process_csv_files(files)
    except ValueError as error:
        st.session_state.flash = str(error)
        return
    if ctx().has_database:
        close_database()
        ctx().detach_database()
    ctx().csv_data = data
    ctx().sync_manager()
    announce_csv("Loaded the sample sales data:")
    persist(save_datasets=True)


def use_sample_schema():
    st.session_state.pending_prompt = SAMPLE_SCHEMA


def ask(question):
    st.session_state.pending_prompt = question


def remove_csv_data():
    ctx().csv_data = None
    ctx().sync_manager()
    st.session_state.csv_signature = None
    st.session_state.uploader_key += 1
    persist(save_datasets=True)


def handle_uploads(files):
    """Process uploaded CSVs only when the selection actually changes."""
    signature = tuple(sorted((f.name, f.size) for f in files)) if files else None
    if signature == st.session_state.csv_signature:
        return
    st.session_state.csv_signature = signature

    if not files:
        # The user removed the files from the uploader.
        if ctx().has_csv:
            ctx().csv_data = None
            ctx().sync_manager()
            persist(save_datasets=True)
        return

    try:
        ctx().csv_data = process_csv_files(files)
    except ValueError as error:
        st.sidebar.error(str(error))
        return

    ctx().sync_manager()
    announce_csv("Loaded your data as")
    persist(save_datasets=True)


# =============================================================================
# Data actions: live database
# =============================================================================

def close_database():
    """Close the live connection (if any) and delete a temporary SQLite copy."""
    state = st.session_state
    if state.get("db_engine") is not None:
        try:
            state.db_engine.dispose()
        except Exception:
            pass
    db.remove_temp_file(state.get("db_temp_file"))
    state.db_engine = None
    state.db_temp_file = None


def _same_target(a, b):
    keys = ("db_type", "host", "port", "database", "namespace")
    return bool(a and b) and all(a.get(k) == b.get(k) for k in keys)


def connect_database(details, password=None, sqlite_bytes=None):
    """
    Connect, read the schema and attach it to this chat.
    Returns an error message, or None on success.
    """
    state = st.session_state
    temp_path = None
    try:
        if details["db_type"] == "SQLite file":
            temp_path = db.save_uploaded_sqlite(sqlite_bytes)
        engine = db.connect(details, password, sqlite_path=temp_path)
        try:
            schema, notes = db.introspect_schema(engine, details)
        except db.DatabaseConnectionError:
            engine.dispose()
            raise
    except db.DatabaseConnectionError as error:
        db.remove_temp_file(temp_path)
        return str(error)

    reconnecting = _same_target(ctx().db_details, details) and ctx().db_schema == schema
    had_csv = ctx().has_csv

    close_database()
    state.db_engine, state.db_temp_file = engine, temp_path
    ctx().attach_database(details, schema)
    state.csv_signature = None
    state.uploader_key += 1

    label = db.describe(details)
    if reconnecting:
        state.flash = f"Reconnected to {label}."
    else:
        text = (f"Connected to **{label}**. I found {len(schema['tables'])} table(s). "
                "Queries run read-only on your database. Ask me anything about it.")
        if had_csv:
            text += "\n\nThis replaced the CSV data in this chat."
        if notes:
            text += "\n\n" + "\n".join(f"- {note}" for note in notes)
        state.messages.append({
            "role": "assistant",
            "result": {"kind": "schema", "text": text, "schema": schema},
        })
        state.flash = f"Connected to {label}."

    persist(save_datasets=had_csv)
    return None


def disconnect_database():
    label = db.describe(ctx().db_details)
    close_database()
    ctx().detach_database()
    persist()
    st.session_state.flash = f"Disconnected from {label}."


def refresh_database_schema():
    try:
        schema, _ = db.introspect_schema(st.session_state.db_engine, ctx().db_details)
    except db.DatabaseConnectionError as error:
        st.session_state.flash = str(error)
        return
    changed = schema != ctx().db_schema
    ctx().db_schema = schema
    ctx().sync_manager()
    persist()
    st.session_state.flash = ("Tables refreshed: the structure changed." if changed
                              else "Tables refreshed: no changes.")


@st.dialog("Connect a database", width="medium")
def connect_dialog():
    saved = ctx().db_details if (ctx().has_database and st.session_state.db_engine is None) else None
    outcome = {}  # holds 'error' once a connection was attempted

    if saved:
        # Reconnecting a saved chat: everything is known except the password.
        st.markdown(f"Reconnect to **{ui.esc(db.describe(saved))}**"
                    + (f" as `{ui.esc(saved['username'])}`" if saved.get("username") else ""))
        if saved["db_type"] == "SQLite file":
            file = st.file_uploader("Upload the SQLite file again", type=["db", "sqlite", "sqlite3"])
            if st.button("Reconnect", type="primary", width="stretch", disabled=file is None):
                with st.spinner("Opening…"):
                    outcome["error"] = connect_database(db.details_for_sqlite_file(file.name),
                                             sqlite_bytes=file.getvalue())
        else:
            password = st.text_input("Password", type="password", key="db_reconnect_pw")
            if st.button("Reconnect", type="primary", width="stretch"):
                with st.spinner("Connecting…"):
                    outcome["error"] = connect_database(saved, password)
        st.caption("To connect somewhere else, close this and use Disconnect in the sidebar first.")
    else:
        types = list(db.DATABASES)
        db_type = st.selectbox("Database type", types, key="db_type")
        config = db.DATABASES[db_type]

        if config.get("is_file"):
            file = st.file_uploader("SQLite database file", type=["db", "sqlite", "sqlite3"])
            st.caption("The file is opened read-only.")
            if st.button("Connect", type="primary", width="stretch", disabled=file is None):
                with st.spinner("Opening…"):
                    outcome["error"] = connect_database(db.details_for_sqlite_file(file.name),
                                             sqlite_bytes=file.getvalue())
        else:
            method = st.segmented_control(
                "Connect with", ["Host and login", "Connection URL"],
                default="Host and login", key="db_method",
            ) or "Host and login"

            if method == "Host and login":
                left, right = st.columns([3, 1])
                host = left.text_input("Host", placeholder="db.example.com or 12.34.56.78", key="db_host")
                port = right.number_input("Port", min_value=1, max_value=65535, step=1,
                                          value=config["port"], key=f"db_port_{db_type}")
                database = st.text_input("Database name", key="db_name")
                left, right = st.columns(2)
                username = left.text_input("Username", key="db_user")
                password = right.text_input("Password", type="password", key="db_password")
                namespace = ""
                if config.get("has_namespace"):
                    namespace = st.text_input("Schema (optional)", placeholder="public", key="db_namespace",
                                              help="Leave empty for the default schema.")
                if st.button("Connect", type="primary", width="stretch"):
                    try:
                        details = db.details_from_form(db_type, host, port, database, username, namespace)
                    except db.DatabaseConnectionError as problem:
                        outcome["error"] = str(problem)
                    else:
                        with st.spinner("Connecting and reading your tables…"):
                            outcome["error"] = connect_database(details, password)
            else:
                url = st.text_input(
                    "Connection URL", type="password", key="db_url",
                    placeholder="postgresql://user:password@host:5432/dbname",
                    help="Most cloud providers (Neon, Supabase, Railway, AWS RDS…) show this on "
                         "their dashboard. The database type is read from the URL.",
                )
                st.caption("Examples: `postgresql://…`, `mysql://…`, `mssql://…`. "
                           "Add `?sslmode=require` if your provider needs SSL.")
                namespace = ""
                if config.get("has_namespace"):
                    namespace = st.text_input("Schema (optional)", placeholder="public", key="db_url_namespace")
                if st.button("Connect", type="primary", width="stretch"):
                    try:
                        details, password = db.details_from_url(url, namespace)
                    except db.DatabaseConnectionError as problem:
                        outcome["error"] = str(problem)
                    else:
                        with st.spinner("Connecting and reading your tables…"):
                            outcome["error"] = connect_database(details, password)

        st.caption("🔒 Queries are read-only, time-limited and capped at 1,000 rows. "
                   "Your password is never saved. For the strongest protection, "
                   "use a read-only database user.")

    if outcome.get("error"):
        st.error(outcome["error"], icon=":material/error:")
    elif "error" in outcome:
        st.rerun()  # connected: close the dialog and refresh the whole app


# =============================================================================
# Sidebar
# =============================================================================

def render_sidebar():
    with st.sidebar:
        st.markdown(f"""
        <div class="qp-brand">
            <div class="qp-logo">{ui.ICON_LOGO}</div>
            <div><div class="qp-brand-name">{APP_NAME}</div>
            <div class="qp-brand-sub">AI SQL assistant</div></div>
        </div>
        """, unsafe_allow_html=True)

        st.button("New chat", icon=":material/add:", type="primary",
                  width="stretch", on_click=start_new_chat)

        render_chat_list()
        render_database_section()
        render_data_section()
        render_dialect_section()
        render_tables_section()

        st.markdown('<div class="qp-section">Help</div>', unsafe_allow_html=True)
        if st.button("How it works", icon=":material/help:", width="stretch"):
            ui.show_guide()

        if api_key_configured():
            status = f'<div class="qp-dot ok"></div>Gemini connected · {ui.esc(get_model())}'
        else:
            status = '<div class="qp-dot bad"></div>API key missing: see the .env file'
        st.markdown(f'<div class="qp-status" style="margin-top:.6rem">{status}</div>',
                    unsafe_allow_html=True)


def render_chat_list():
    chats = chat_store.list_chats(limit=MAX_SAVED_CHATS_SHOWN)
    st.markdown('<div class="qp-section">Recent chats</div>', unsafe_allow_html=True)
    if not chats:
        st.caption("Your chats will appear here, saved automatically.")
        return
    with st.container(height=min(46 * len(chats) + 10, 280), border=False, key="chat_list"):
        for chat in chats:
            active = chat["id"] == st.session_state.chat_id
            st.button(
                chat["title"],
                key=f"chat_{chat['id']}",
                icon=":material/chat_bubble:" if active else ":material/chat_bubble_outline:",
                type="secondary" if active else "tertiary",
                width="stretch",
                help=f"Last active {time_ago(chat['updated_at'])}",
                on_click=open_chat, args=(chat["id"],),
            )


def render_database_section():
    st.markdown('<div class="qp-section">Live database</div>', unsafe_allow_html=True)
    label = ui.esc(db.describe(ctx().db_details))

    if db_connected():
        tables = len(ctx().db_schema["tables"])
        st.markdown(f'<div class="qp-status"><div class="qp-dot ok"></div>{label}</div>',
                    unsafe_allow_html=True)
        st.caption(f"{tables} table(s) · read-only")
        left, right = st.columns([1, 2.6])
        left.button(":material/refresh:", width="stretch", key="db_refresh",
                    on_click=refresh_database_schema, help="Read the tables again")
        right.button("Disconnect", icon=":material/link_off:", width="stretch",
                     on_click=disconnect_database, key="db_disconnect")
    elif ctx().has_database:
        st.markdown(f'<div class="qp-status"><div class="qp-dot" style="background:#F2B54B"></div>'
                    f'{label} · not connected</div>', unsafe_allow_html=True)
        st.caption("Saved with this chat. Reconnect to run queries.")
        if st.button("Reconnect", icon=":material/link:", width="stretch", type="primary",
                     key="db_reconnect"):
            connect_dialog()
        st.button("Remove from this chat", icon=":material/link_off:", width="stretch",
                  type="tertiary", on_click=disconnect_database, key="db_forget")
    else:
        if st.button("Connect a database", icon=":material/database:", width="stretch",
                     key="sidebar_connect"):
            connect_dialog()
        st.caption("PostgreSQL, MySQL/MariaDB, SQL Server or a SQLite file.")


def render_data_section():
    st.markdown('<div class="qp-section">Upload data</div>', unsafe_allow_html=True)
    if ctx().has_database:
        st.caption("CSV upload is off while a database is connected to this chat. "
                   "Disconnect it, or start a new chat, to upload CSVs.")
        return
    files = st.file_uploader(
        "CSV files", type=["csv"], accept_multiple_files=True,
        key=f"uploader_{st.session_state.uploader_key}", label_visibility="collapsed",
    )
    st.caption("Each CSV becomes a table. A new upload replaces this chat's CSV data.")
    handle_uploads(files)


def render_dialect_section():
    st.markdown('<div class="qp-section">SQL dialect</div>', unsafe_allow_html=True)
    if ctx().has_csv:
        st.selectbox("Dialect", ["SQLite"], disabled=True, label_visibility="collapsed",
                     help="CSV data runs on SQLite, so queries are written for SQLite.")
        return
    if ctx().has_database:
        name = next((label for label, value in DIALECTS.items()
                     if value == ctx().active_dialect), ctx().active_dialect)
        st.selectbox("Dialect", [name], disabled=True, label_visibility="collapsed",
                     help="Queries are written for your connected database.",
                     key="dialect_db")
        return
    labels = list(DIALECTS)
    current = next((label for label, value in DIALECTS.items() if value == ctx().dialect), "SQLite")
    choice = st.selectbox("Dialect", labels, index=labels.index(current),
                          label_visibility="collapsed", key=f"dialect_{st.session_state.uploader_key}")
    if DIALECTS[choice] != ctx().dialect:
        ctx().dialect = DIALECTS[choice]
        ctx().sync_manager()
        persist()


def render_tables_section():
    schema = ctx().combined_schema
    st.markdown('<div class="qp-section">Your tables</div>', unsafe_allow_html=True)
    if not schema:
        st.caption("No tables yet. Connect a database, upload CSVs, or paste a schema into the chat.")
        return

    csv_tables = set(ctx().csv_data["dataframes"]) if ctx().has_csv else set()
    db_tables = {t["name"] for t in ctx().db_schema["tables"]} if ctx().has_database else set()
    for table in schema["tables"]:
        if table["name"] in csv_tables:
            rows = len(ctx().csv_data["dataframes"][table["name"]])
            label = f"{table['name']} · {rows:,} rows"
            icon = ":material/table_chart:"
        elif table["name"] in db_tables:
            label = f"{table['name']} · live"
            icon = ":material/database:"
        else:
            label = f"{table['name']} · schema"
            icon = ":material/schema:"
        with st.expander(label, icon=icon):
            ui.render_schema_table(table)
            if table["name"] in csv_tables:
                original = ctx().csv_data["file_mapping"].get(table["name"], {}).get("original_filename")
                if original:
                    st.caption(f"From {original}")

    if csv_tables:
        st.button("Remove CSV data", icon=":material/delete_sweep:", width="stretch",
                  on_click=remove_csv_data)


# =============================================================================
# Main area
# =============================================================================

def render_landing():
    ui.render_hero()
    ui.render_steps()
    if not api_key_configured():
        ui.render_setup_warning()
    ui.render_path_cards(on_sample_schema=use_sample_schema, on_sample_data=load_sample_data)

    st.write("")
    with st.container(border=True, key="db_cta"):
        text_col, button_col = st.columns([0.68, 0.32], vertical_alignment="center")
        text_col.markdown(
            "**Have a live database?** Connect PostgreSQL, MySQL/MariaDB, SQL Server or a "
            "SQLite file. QueryPilot reads your tables and runs read-only queries on it."
        )
        if button_col.button("Connect a database", icon=":material/database:",
                             width="stretch", key="cta_db"):
            connect_dialog()


def render_conversation():
    state = st.session_state
    ui.render_chat_header(state.chat_title, ctx(), rename_current_chat,
                          delete_current_chat, state.chat_id)
    if db_connected():
        st.caption(f"🟢 Live: {db.describe(ctx().db_details)} · read-only")
    elif ctx().has_database:
        st.caption(f"🟠 Saved connection: {db.describe(ctx().db_details)}. "
                   "Reconnect in the sidebar to run queries.")
    st.write("")

    for index, message in enumerate(state.messages):
        if message["role"] == "user":
            with st.chat_message("user", avatar=":material/person:"):
                st.markdown(message["content"])
        else:
            with st.chat_message("assistant", avatar=":material/auto_awesome:"):
                ui.render_result(message["result"], key=f"{state.chat_id}_{index}")

    # Suggest questions until the user has asked one.
    has_question = any(
        m["role"] == "user" and "create table" not in m["content"].lower()
        for m in state.messages
    )
    if state.messages and not has_question and ctx().combined_schema:
        sample_loaded = ctx().has_csv and set(ctx().csv_data["dataframes"]) == {"customers", "orders", "products"}
        questions = SAMPLE_DATA_QUESTIONS if sample_loaded else SCHEMA_QUESTIONS
        if ctx().has_database:
            names = [t["name"] for t in ctx().db_schema["tables"]]
            questions = [f"Show the first 10 rows of {names[0]}",
                         f"How many rows are in {names[0]}?",
                         f"Show the first 10 rows of {names[1]}" if len(names) > 1
                         else f"Summarise the numeric columns of {names[0]}"]
        elif ctx().has_csv and not sample_loaded:
            first = next(iter(ctx().csv_data["dataframes"]))
            questions = [f"Show the first 10 rows of {first}",
                         f"How many rows are in {first}?",
                         "Summarise the numeric columns"]
        ui.render_suggestions(questions, on_pick=ask, key_prefix=f"sugg_{state.chat_id}")


def process_prompt(prompt):
    state = st.session_state
    state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user", avatar=":material/person:"):
        st.markdown(prompt)

    with st.chat_message("assistant", avatar=":material/auto_awesome:"):
        with st.spinner("Thinking…"):
            result = handle_message(prompt, ctx())
            if ctx().has_database:
                result = db.run_result_on_database(result, ctx(), state.db_engine)
        ui.render_result(result, key=f"live_{len(state.messages)}")

    state.messages.append({"role": "assistant", "result": result})
    persist()


def main():
    init_state()
    inject_css()
    render_sidebar()

    if st.session_state.flash:
        st.toast(st.session_state.flash)
        st.session_state.flash = None

    if st.session_state.messages or st.session_state.pending_prompt:
        render_conversation()
    else:
        render_landing()

    typed = st.chat_input("Ask a question, paste a schema, or paste an SQL error…")
    prompt = typed or st.session_state.pending_prompt
    st.session_state.pending_prompt = None

    if prompt and prompt.strip():
        process_prompt(prompt.strip())
        st.rerun()


main()
