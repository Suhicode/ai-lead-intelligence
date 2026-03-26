"""
migrate_db.py — Safe schema migration script for SQLite.
Adds missing columns to existing tables WITHOUT deleting data.
Run once: .venv\Scripts\python migrate_db.py
"""
import sqlite3
import os
from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.getenv("DATABASE_URL", "sqlite:///./ai_lead.db").replace("sqlite:///", "").replace("./", "")
if not DB_PATH.endswith(".db"):
    print(f"This migration only supports SQLite. Current DB: {DB_PATH}")
    exit(0)

print(f"Migrating: {DB_PATH}")
conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

def get_columns(table):
    cur.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cur.fetchall()}

def add_column(table, col, col_type, default=None):
    existing = get_columns(table)
    if col not in existing:
        if default is not None:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type} DEFAULT '{default}'")
        else:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
        print(f"  [+] {table}.{col}")
    else:
        print(f"  [=] {table}.{col} (already exists)")

def create_table_if_missing(create_sql, table_name):
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    if not cur.fetchone():
        cur.execute(create_sql)
        print(f"  [+] table: {table_name}")
    else:
        print(f"  [=] table: {table_name} (already exists)")

print("\n--- Migrating: leads ---")
add_column("leads", "contact_email",        "VARCHAR(255)")
add_column("leads", "linkedin_url",         "VARCHAR(500)")
add_column("leads", "pain_points",          "TEXT")
add_column("leads", "scraped_content",      "TEXT")
add_column("leads", "qualification_reason", "TEXT")
add_column("leads", "outreach_status",      "VARCHAR(50)", default="pending")

print("\n--- Migrating: outreach_messages ---")
add_column("outreach_messages", "tone",   "VARCHAR(50)", default="professional")
add_column("outreach_messages", "status", "VARCHAR(50)", default="draft")

print("\n--- Creating new tables ---")
create_table_if_missing("""
CREATE TABLE agent_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER REFERENCES tenants(id),
    lead_id   INTEGER REFERENCES leads(id),
    agent_name   VARCHAR(100) NOT NULL,
    status       VARCHAR(50)  DEFAULT 'running',
    input_data   JSON,
    output_data  JSON,
    error_message TEXT,
    created_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
    completed_at DATETIME
)
""", "agent_runs")

create_table_if_missing("""
CREATE TABLE scrape_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id  INTEGER NOT NULL REFERENCES leads(id),
    url      VARCHAR(500) NOT NULL,
    raw_html TEXT,
    extracted_text TEXT,
    page_title     VARCHAR(500),
    meta_description TEXT,
    status         VARCHAR(50) DEFAULT 'pending',
    error_message  TEXT,
    scraped_at     DATETIME DEFAULT CURRENT_TIMESTAMP
)
""", "scrape_results")

create_table_if_missing("""
CREATE TABLE token_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id         INTEGER NOT NULL REFERENCES tenants(id),
    lead_id           INTEGER REFERENCES leads(id),
    agent_name        VARCHAR(50) NOT NULL,
    model             VARCHAR(100) NOT NULL,
    prompt_tokens     INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens      INTEGER DEFAULT 0,
    cost_usd          REAL DEFAULT 0.0,
    created_at        DATETIME DEFAULT CURRENT_TIMESTAMP
)
""", "token_usage")

print("\n--- Adding indexes ---")
indexes = [
    ("idx_leads_tenant_id",       "CREATE INDEX IF NOT EXISTS idx_leads_tenant_id ON leads(tenant_id)"),
    ("idx_leads_status",          "CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)"),
    ("idx_knowledge_tenant_id",   "CREATE INDEX IF NOT EXISTS idx_knowledge_tenant_id ON knowledge_base(tenant_id)"),
    ("idx_outreach_lead_id",      "CREATE INDEX IF NOT EXISTS idx_outreach_lead_id ON outreach_messages(lead_id)"),
    ("idx_agent_runs_lead_id",    "CREATE INDEX IF NOT EXISTS idx_agent_runs_lead_id ON agent_runs(lead_id)"),
    ("idx_scrape_results_lead_id","CREATE INDEX IF NOT EXISTS idx_scrape_results_lead_id ON scrape_results(lead_id)"),
]
for name, sql in indexes:
    cur.execute(sql)
    print(f"  [+] index: {name}")

conn.commit()
conn.close()
print("\n[DONE] Migration complete.")
