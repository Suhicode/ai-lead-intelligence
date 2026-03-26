import time
import traceback
from playwright.sync_api import sync_playwright

t0 = time.time()
print("Starting Playwright diagnostic...")
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--disable-gpu', '--disable-http2', '--no-sandbox'])
        page = browser.new_page()
        
        url = 'https://www.hcltech.com/'
        print(f"Loading {url} (wait_until='networkidle', timeout=15000)...")
        try:
            page.goto(url, timeout=15000, wait_until='networkidle')
            print("Finished networkidle")
        except Exception as e:
            print("Failed networkidle:")
            print(repr(e))
            
            print(f"Loading {url} (wait_until='load', timeout=10000)...")
            try:
                page.goto(url, timeout=10000, wait_until='load')
                print("Finished load")
            except Exception as e:
                print("Failed load:")
                print(repr(e))
                
                print(f"Loading {url} (wait_until='domcontentloaded', timeout=5000)...")
                try:
                    page.goto(url, timeout=5000, wait_until='domcontentloaded')
                    print("Finished domcontentloaded")
                except Exception as e:
                    print("Failed domcontentloaded:")
                    print(repr(e))
        
        print("Waiting 1000ms...")
        page.wait_for_timeout(1000)
        print("Getting title...")
        title = page.title()
        print(f"Loaded title: {title}")
        
        print("Getting content...")
        html = page.content()
        print(f"Got {len(html)} bytes of HTML.")
        
        browser.close()
        print("Browser closed cleanly.")
except Exception as e:
    print("\nUNHANDLED EXCEPTION:")
    traceback.print_exc()

print(f"\nTotal time: {time.time() - t0:.2f}s")
