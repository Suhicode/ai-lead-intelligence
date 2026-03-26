import sqlite3
import time

max_retries = 30
for i in range(max_retries):
    try:
        conn = sqlite3.connect('ai_lead.db', timeout=10)
        conn.execute('ALTER TABLE leads ADD COLUMN semantic_relevance_score FLOAT NULL;')
        conn.commit()
        print('SUCCESS')
        break
    except Exception as e:
        if 'duplicate column name' in str(e):
            print('SUCCESS')
            break
        print(e)
        time.sleep(1)
