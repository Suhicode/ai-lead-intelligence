import httpx
import asyncio

async def test_scrape():
    url = "http://127.0.0.1:8000/leads/1/scrape"
    print(f"POSTing to {url}...")
    async with httpx.AsyncClient(timeout=80.0) as client:
        r = await client.post(url)
        print("Status:", r.status_code)
        import json
        print(json.dumps(r.json(), indent=2))

asyncio.run(test_scrape())
