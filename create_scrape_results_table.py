"""
create_scrape_results_table.py
One-time migration: creates the scrape_results table if it doesn't exist.
"""
import sqlite3

conn = sqlite3.connect("ai_lead.db", timeout=10)
cur = conn.cursor()

cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in cur.fetchall()]
print("Existing tables:", tables)

if "scrape_results" not in tables:
    cur.execute("""
        CREATE TABLE scrape_results (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id          INTEGER NOT NULL REFERENCES leads(id),
            url              VARCHAR(500) NOT NULL,
            raw_html         TEXT,
            extracted_text   TEXT,
            page_title       VARCHAR(500),
            meta_description TEXT,
            status           VARCHAR(50) DEFAULT 'pending',
            error_message    TEXT,
            scraped_at       DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX ix_scrape_results_lead_id ON scrape_results (lead_id)")
    conn.commit()
    print("OK: scrape_results table created")
else:
    print("OK: scrape_results table already exists — nothing to do")

conn.close()
