# 🧭 QueryPilot: AI-Powered SQL Assistant
Ask questions about your data in plain English and get SQL you can trust.
Live demo: https://querypilot-ai-sql.streamlit.app/

⚠️ You'll need your own free Gemini API key to use this. Get one at aistudio.google.com/apikey, then paste it into the `.env` file as `GEMINI_API_KEY=your-key-here`.


## Features

* Chat with your data: upload CSV files and get real answers, not just SQL
* Connect a live database: PostgreSQL, MySQL, MariaDB, SQL Server or a SQLite file — QueryPilot reads your tables automatically and runs validated, read-only queries directly on it
* Bring your own database: paste `CREATE TABLE` statements or describe your tables, and get SQL for MySQL, PostgreSQL, BigQuery, Snowflake, SQL Server or SQLite
* Safe by design: every query is checked with SQLGlot (one read-only `SELECT`, real tables and columns only); CSV data runs in a read-only, in-memory SQLite sandbox, and live databases run inside a read-only transaction with a time limit — both capped in rows
* Conversational: refine queries ("only 2025", "sort by city"), paste errors to get fixes, or ask "explain this query"
* Self-correcting: if a generated query fails validation or execution, Gemini gets one automatic attempt to fix it
* Saved chats with memory: every chat keeps its schema, data (or database connection) and conversation — passwords are never saved
* Usable from Claude too: an MCP server exposes the same safe query tools to AI assistants like Claude Desktop
* Light and dark mode

## Tech stack
Python · Streamlit · Google Gemini (`google-genai`) · pandas · SQLAlchemy · SQLite · SQLGlot · pytest

## How it works

```
Question → Orchestrator → Gemini writes SQL → SQLGlot validates → (auto-repair) → runs on your CSV sandbox or your connected database → results
```

## Project structure

```
ai_engine/   Gemini client, SQL generator and refiner, orchestrator
schema/      schema validation and parsing
validation/  SQLGlot safety checks
data/        CSV processing, sandboxed execution, live database connections
utils/       conversation memory, chat storage
ui/          components and styles
mcp_server.py  exposes the backend as MCP tools
tests/       70 tests
```
