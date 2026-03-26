"""
Migration script: Add new columns to knowledge_base and create linkedin_profiles table.
Safe to run multiple times (idempotent — checks column existence before adding).
"""
import sqlite3
import sys

DB_PATH = "ai_lead.db"

conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# ── Inspect current schema ─────────────────────────────────────────────────
cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
tables = [r[0] for r in cur.fetchall()]
print("Existing tables:", tables)

cur.execute("PRAGMA table_info(knowledge_base)")
kb_cols = {row[1] for row in cur.fetchall()}
print("knowledge_base columns:", sorted(kb_cols))

# ── knowledge_base: add missing columns ──────────────────────────────────
new_kb_cols = {
    "source_type": "VARCHAR(50) NOT NULL DEFAULT 'manual'",
    "source_name": "VARCHAR(500)",
    "chunk_id":    "INTEGER DEFAULT 0",
    "chunk_hash":  "VARCHAR(64)",
    "metadata":    "TEXT",          # JSON blob
    "updated_at":  "DATETIME",
}

for col_name, col_def in new_kb_cols.items():
    if col_name not in kb_cols:
        try:
            cur.execute(f"ALTER TABLE knowledge_base ADD COLUMN {col_name} {col_def}")
            print(f"  [+] knowledge_base.{col_name} added")
        except Exception as e:
            print(f"  [SKIP] knowledge_base.{col_name}: {e}")
    else:
        print(f"  [OK] knowledge_base.{col_name} already exists")

# Backfill existing rows with sensible defaults
cur.execute("""
    UPDATE knowledge_base
    SET source_type = 'manual',
        source_name = title,
        chunk_id    = 0
    WHERE source_type IS NULL OR source_type = ''
""")
print("  [+] knowledge_base rows backfilled with defaults")

# ── linkedin_profiles: create if not exists ────────────────────────────────
if "linkedin_profiles" not in tables:
    cur.execute("""
        CREATE TABLE linkedin_profiles (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id         INTEGER NOT NULL REFERENCES tenants(id),
            lead_id           INTEGER NOT NULL REFERENCES leads(id),
            full_name         VARCHAR(255),
            job_title         VARCHAR(500),
            linkedin_url      VARCHAR(500),
            profile_picture   VARCHAR(500),
            location          VARCHAR(255),
            company_name      VARCHAR(255),
            years_at_company  REAL,
            dm_rank           INTEGER NOT NULL DEFAULT 99,
            is_primary_dm     INTEGER NOT NULL DEFAULT 0,
            recent_posts      TEXT,
            post_topics       TEXT,
            engagement_score  REAL,
            raw_profile_data  TEXT,
            extracted_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at        DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_lp_lead_id ON linkedin_profiles(lead_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_lp_tenant_id ON linkedin_profiles(tenant_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_lp_dm_rank ON linkedin_profiles(dm_rank)")
    print("  [+] linkedin_profiles table created")
else:
    print("  [OK] linkedin_profiles table already exists")

conn.commit()
conn.close()
print("\nMigration complete.")
