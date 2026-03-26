"""
Migration v3 — Production Schema Upgrade
==========================================
Idempotent (safe to run multiple times).

Adds:
  1. company_intelligence table (new Part 1 service)
  2. All missing knowledge_base columns (if not already added by migrate_v2.py)
  3. Ensures composite indexes exist
  4. Backfills sensible defaults for existing rows

Run:
    python migrate_v3.py

PostgreSQL note:
  This script handles SQLite only.
  For Postgres, generate Alembic migrations:
    alembic revision --autogenerate -m "v3_company_intel"
    alembic upgrade head
"""
import sqlite3, sys

DB_PATH = "ai_lead.db"
conn = sqlite3.connect(DB_PATH)
cur  = conn.cursor()


def col_exists(table: str, col: str) -> bool:
    cur.execute(f"PRAGMA table_info({table})")
    return col in {r[1] for r in cur.fetchall()}


def table_exists(name: str) -> bool:
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return bool(cur.fetchone())


def idx_exists(name: str) -> bool:
    cur.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (name,))
    return bool(cur.fetchone())


def add_col(table: str, col: str, definition: str):
    if col_exists(table, col):
        print(f"  [OK]  {table}.{col} already exists")
    else:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
        print(f"  [+]   {table}.{col} added")


print("=== migrate_v3: Production Schema Upgrade ===\n")

# ── 1. knowledge_base: ensure all v2 columns exist ────────────────────────────
print("[1] knowledge_base columns:")
add_col("knowledge_base", "source_type", "VARCHAR(50) NOT NULL DEFAULT 'manual'")
add_col("knowledge_base", "source_name", "VARCHAR(500)")
add_col("knowledge_base", "chunk_id",    "INTEGER DEFAULT 0")
add_col("knowledge_base", "chunk_hash",  "VARCHAR(64)")
add_col("knowledge_base", "metadata",    "TEXT")
add_col("knowledge_base", "updated_at",  "DATETIME")

# Backfill defaults
cur.execute("""
    UPDATE knowledge_base
    SET source_type='manual', source_name=title, chunk_id=0
    WHERE source_type IS NULL OR source_type=''
""")
print("  [+]   knowledge_base defaults backfilled")

# ── 2. leads: ensure linkedin_url column exists (for CompanyIntelService) ─────
print("\n[2] leads columns:")
add_col("leads", "linkedin_url", "VARCHAR(500)")
add_col("leads", "scraped_content", "TEXT")

# ── 3. company_intelligence table ─────────────────────────────────────────────
print("\n[3] company_intelligence table:")
if not table_exists("company_intelligence"):
    cur.execute("""
        CREATE TABLE company_intelligence (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id           INTEGER NOT NULL REFERENCES tenants(id),
            lead_id             INTEGER NOT NULL UNIQUE REFERENCES leads(id),
            company_name        VARCHAR(255),
            website             VARCHAR(500),
            linkedin_url        VARCHAR(500),
            industry            VARCHAR(255),
            sub_industry        VARCHAR(255),
            description         TEXT,
            founded_year        INTEGER,
            headquarters        VARCHAR(255),
            employee_count_raw  VARCHAR(100),
            employee_count_min  INTEGER,
            employee_count_max  INTEGER,
            open_roles          TEXT,
            hiring_trend        VARCHAR(50),
            tech_stack          TEXT,
            funding_stage       VARCHAR(100),
            funding_amount      REAL,
            last_raised_at      DATETIME,
            investors           TEXT,
            recent_news         TEXT,
            pain_signals        TEXT,
            data_source         VARCHAR(50) NOT NULL DEFAULT 'unknown',
            confidence          REAL,
            raw_data            TEXT,
            researched_at       DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    print("  [+] company_intelligence table created")
else:
    print("  [OK] company_intelligence already exists")

# ── 4. linkedin_profiles: ensure all columns exist ────────────────────────────
print("\n[4] linkedin_profiles columns:")
if table_exists("linkedin_profiles"):
    add_col("linkedin_profiles", "profile_picture", "VARCHAR(500)")
    add_col("linkedin_profiles", "company_name",    "VARCHAR(255)")
else:
    print("  [SKIP] linkedin_profiles does not exist yet — run migrate_v2.py first")

# ── 5. Indexes ────────────────────────────────────────────────────────────────
print("\n[5] Indexes:")
indexes = [
    ("ix_kb_tenant_source",   "knowledge_base(tenant_id, source_type)"),
    ("ix_kb_tenant_chunk",    "knowledge_base(tenant_id, chunk_hash)"),
    ("ix_lp_tenant_lead",     "linkedin_profiles(tenant_id, lead_id)"),
    ("ix_ci_tenant_id",       "company_intelligence(tenant_id)"),
    ("ix_ci_lead_id",         "company_intelligence(lead_id)"),
    ("ix_ci_tenant_industry", "company_intelligence(tenant_id, industry)"),
    ("ix_ci_funding",         "company_intelligence(funding_stage)"),
]
for idx_name, idx_def in indexes:
    if not idx_exists(idx_name):
        try:
            cur.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_def}")
            print(f"  [+] {idx_name} created")
        except Exception as e:
            print(f"  [SKIP] {idx_name}: {e}")
    else:
        print(f"  [OK] {idx_name} exists")

# ── Commit ────────────────────────────────────────────────────────────────────
conn.commit()
conn.close()
print("\n=== migrate_v3 complete ===")
