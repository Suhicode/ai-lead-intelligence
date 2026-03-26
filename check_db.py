import sqlite3

conn = sqlite3.connect('ai_lead.db')
c = conn.cursor()
c.execute("SELECT url, length(raw_html), length(extracted_text), error_message FROM scrape_results ORDER BY id DESC LIMIT 3")
rows = c.fetchall()

print("Recent Scrapes in DB:")
for r in rows:
    print(r)
