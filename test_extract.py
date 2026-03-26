import sqlite3
import re

conn = sqlite3.connect('ai_lead.db')
c = conn.cursor()
c.execute("SELECT raw_html FROM scrape_results WHERE length(raw_html) > 0 ORDER BY id DESC LIMIT 1")
raw_html = c.fetchone()[0]

print(f"Loaded {len(raw_html)} bytes of raw HTML.")

# Strategy C: regex-strip raw HTML (as implemented in scraper)
extracted = re.sub(r"<[^>]+>", " ", raw_html)
extracted = re.sub(r"&[a-zA-Z]+;", " ", extracted)

clean = re.sub(r'\n{3,}', '\n\n', extracted or '')
clean = re.sub(r'[ \t]{2,}', ' ', clean)
final_text = clean[:8000].strip()

print(f"Regex Extracted Text Length: {len(final_text)}")
print("Snippet:")
print(final_text[:500])
