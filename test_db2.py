import sqlite3
conn = sqlite3.connect('ai_lead.db')
c = conn.cursor()
c.execute("SELECT id, length(raw_html), length(extracted_text), error_message FROM scrape_results ORDER BY id DESC LIMIT 5")
for r in c.fetchall():
    print(f"ID:{r[0]} | RawLen:{r[1]} | TextLen:{r[2]} | Error:{repr(r[3])}")
c.execute("SELECT raw_html FROM scrape_results ORDER BY id DESC LIMIT 1")
raw = c.fetchone()[0]
if raw:
    print(f"\nRAW HTML {len(raw)} chars: {raw[:200]}")
    import re
    res = re.sub(r"<[^>]+>", " ", str(raw))
    res = re.sub(r"&[a-zA-Z]+;", " ", res)
    from urllib.parse import unquote
    clean = re.sub(r'\n{3,}', '\n\n', res)
    clean = re.sub(r'[ \t]{2,}', ' ', clean)
    final = clean[:8000].strip()
    print(f"\nSTRIPPED {len(final)} chars: {final[:200]}")
