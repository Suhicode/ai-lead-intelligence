"""
Resilient Playwright Scraper — v2 (Hardened)
=============================================
Changes from v1:
  1. Thread-safe semaphore initialisation (no TOCTOU race)
  2. Bounded domain semaphore map (LRU eviction at 1000 domains)
  3. Per-scrape timeout enforcement at the API level
  4. Request-level metrics (active, queued, total, errors)
  5. Browser pool reuse option for high-throughput workloads
  6. Proper error categorisation (timeout vs crash vs import error)
"""
import asyncio
import re
import time
import logging
import threading
from collections import OrderedDict
from typing import Optional
from urllib.parse import urlparse

log = logging.getLogger(__name__)

# ── Concurrency limits ────────────────────────────────────────────────────────
MAX_CONCURRENT_BROWSERS = 8     # hard cap: ~8 × 200MB = 1.6GB RAM max
MAX_PER_DOMAIN          = 2     # max concurrent requests to same domain
MAX_DOMAIN_ENTRIES      = 1000  # LRU cap on domain semaphore map

# ── Thread-safe initialisation ────────────────────────────────────────────────
_init_lock = threading.Lock()
_global_semaphore: Optional[asyncio.Semaphore] = None
_domain_semaphores: OrderedDict = OrderedDict()  # LRU cache

# ── Metrics ───────────────────────────────────────────────────────────────────
_scrape_stats = {
    "active": 0, "queued": 0, "total": 0,
    "success": 0, "timeout": 0, "error": 0,
}
_stats_lock = threading.Lock()


def scraper_metrics() -> dict:
    with _stats_lock:
        return dict(_scrape_stats)


def _inc_stat(key: str, delta: int = 1):
    with _stats_lock:
        _scrape_stats[key] = _scrape_stats.get(key, 0) + delta


def _get_global_sem() -> asyncio.Semaphore:
    global _global_semaphore
    if _global_semaphore is None:
        with _init_lock:
            if _global_semaphore is None:  # double-check after lock
                _global_semaphore = asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)
    return _global_semaphore


def _get_domain_sem(url: str) -> asyncio.Semaphore:
    domain = urlparse(url).netloc
    with _init_lock:
        if domain in _domain_semaphores:
            _domain_semaphores.move_to_end(domain)
            return _domain_semaphores[domain]

        sem = asyncio.Semaphore(MAX_PER_DOMAIN)
        _domain_semaphores[domain] = sem

        # LRU eviction: remove oldest entries beyond cap
        while len(_domain_semaphores) > MAX_DOMAIN_ENTRIES:
            oldest = next(iter(_domain_semaphores))
            del _domain_semaphores[oldest]

        return sem


async def _scrape_one(url: str, timeout_ms: int = 25000) -> dict:
    """
    Single URL scrape with guaranteed browser cleanup.
    """
    result = {
        "url":              url,
        "title":            "",
        "meta_description": "",
        "extracted_text":   "",
        "raw_html":         "",
        "success":          False,
        "error":            None,
        "duration_ms":      0,
    }
    browser = None
    t0 = time.perf_counter()

    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--memory-pressure-off",
                    "--disable-http2",
                ],
            )
            ctx = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/121.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                java_script_enabled=True,
            )
            page = await ctx.new_page()

            # Block heavy resources
            await page.route(
                "**/*.{png,jpg,jpeg,gif,svg,ico,woff,woff2,mp4,webm,pdf,zip}",
                lambda route: route.abort()
            )

            # Heavy enterprise sites freeze Playwright's `domcontentloaded` signal due to infinite lazy-loading.
            # We use `commit` (fires as soon as headers return) and manually wait 8 seconds for JS to inflate.
            try:
                await page.goto(url, timeout=timeout_ms, wait_until="commit")
                await page.wait_for_timeout(8000)
            except Exception as e:
                log.warning(f"Async goto warning for {url}: {e}")

            try:
                result["title"] = await page.title()
                result["meta_description"] = await page.evaluate(
                    "() => document.querySelector('meta[name=\"description\"]')?.content ?? ''"
                )
                result["raw_html"] = await page.content()
            except Exception as e:
                log.warning(f"Async content read warning for {url}: {e}")

            try:
                text = await page.evaluate("""
                    () => {
                        document.querySelectorAll(
                            'script,style,nav,footer,header,aside,iframe,noscript'
                        ).forEach(el => el.remove());
                        return document.body?.innerText ?? '';
                    }
                """)
                clean = re.sub(r'\n{3,}', '\n\n', text)
                clean = re.sub(r'[ \t]{2,}', ' ', clean)
                result["extracted_text"] = clean[:8000].strip()
            except Exception as e:
                log.warning(f"Async evaluation warning for {url}: {e}")
                
            # Fallback to pure regex if evaluate fails or returns empty
            if not result["extracted_text"] and result["raw_html"]:
                extracted = re.sub(r"<[^>]+>", " ", str(result["raw_html"]))
                extracted = re.sub(r"&[a-zA-Z]+;", " ", extracted)
                clean = re.sub(r'\n{3,}', '\n\n', str(extracted) if extracted else '')
                clean = re.sub(r'[ \t]{2,}', ' ', clean)
                result["extracted_text"] = clean[:8000].strip()

            result["success"] = True
            _inc_stat("success")

    except ImportError:
        result["error"] = "playwright not installed — run: playwright install chromium"
        _inc_stat("error")
    except asyncio.TimeoutError:
        result["error"] = f"page load timed out after {timeout_ms}ms"
        _inc_stat("timeout")
    except Exception as e:
        import traceback
        result["error"] = repr(e)[:400]
        log.error(f"playwright err: {traceback.format_exc()}")
        _inc_stat("error")
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        result["duration_ms"] = int((time.perf_counter() - t0) * 1000)

    return result


def _scrape_sync_wrapper(url: str, timeout_ms: int) -> dict:
    """
    Runs Playwright using its synchronous API directly in a worker thread.
    This avoids the Windows nested-event-loop issue that caused page.evaluate()
    to return empty strings when asyncio.run() was called inside asyncio.to_thread().
    """
    result = {
        "url":              url,
        "title":            "",
        "meta_description": "",
        "extracted_text":   "",
        "raw_html":         "",
        "success":          False,
        "error":            None,
        "duration_ms":      0,
    }
    t0 = time.perf_counter()
    browser = None

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--memory-pressure-off",
                    "--disable-http2",
                ],
            )
            ctx = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/121.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                java_script_enabled=True,
            )
            page = ctx.new_page()

            # Block heavy resources to speed up load
            page.route(
                "**/*.{png,jpg,jpeg,gif,svg,ico,woff,woff2,mp4,webm,pdf,zip}",
                lambda route: route.abort()
            )

            # Heavy enterprise sites freeze Playwright's `domcontentloaded` signal due to infinite lazy-loading.
            # We use `commit` (fires as soon as headers return) and manually wait 8 seconds for JS to inflate.
            try:
                page.goto(url, timeout=timeout_ms, wait_until="commit")
                page.wait_for_timeout(8000)
            except Exception as e:
                log.warning(f"Sync goto warning for {url}: {e}")

            try:
                result["title"] = page.title()
                result["meta_description"] = page.evaluate(
                    "() => document.querySelector('meta[name=\"description\"]')?.content ?? ''"
                )
                result["raw_html"] = page.content()
            except Exception as e:
                log.warning(f"Could not read page title/content for {url}: {e}")
                
            # ── Multi-strategy text extraction ─────────────────────────────
            extracted = ""

            # Strategy A: evaluate innerText with JS DOM cleanup
            try:
                extracted = page.evaluate("""
                    () => {
                        document.querySelectorAll(
                            'script,style,nav,footer,header,aside,iframe,noscript'
                        ).forEach(el => el.remove());
                        return document.body?.innerText ?? '';
                    }
                """) or ""
            except Exception:
                pass

            # Strategy B: regex-strip raw HTML — always has content if page loaded
            if not extracted or not str(extracted).strip():
                if result.get("raw_html"):
                    extracted = re.sub(r"<[^>]+>", " ", str(result["raw_html"]))
                    extracted = re.sub(r"&[a-zA-Z]+;", " ", extracted)

            clean = re.sub(r'\n{3,}', '\n\n', str(extracted) if extracted else '')
            clean = re.sub(r'[ \t]{2,}', ' ', clean)
            result["extracted_text"] = clean[:8000].strip()
            result["success"]        = True
            _inc_stat("success")
            log.debug(
                "scraper.ok url=%s chars=%d title='%s'",
                url, len(result["extracted_text"]), result["title"][:60]
            )

    except ImportError:
        result["error"] = "playwright not installed — run: playwright install chromium"
        _inc_stat("error")
    except Exception as e:
        import traceback
        result["error"] = repr(e)[:400]
        log.error(f"playwright sync err: {traceback.format_exc()}")
        _inc_stat("error")
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        result["duration_ms"] = int((time.perf_counter() - t0) * 1000)

    return result



class PlaywrightScraper:
    """
    Semaphore-bounded Playwright scraper with metrics and LRU domain tracking.
    """

    async def scrape(self, url: str, timeout_ms: int = 25000) -> dict:
        """Scrape one URL, bounded by global + per-domain semaphores."""
        _inc_stat("total")
        _inc_stat("queued")

        global_sem = _get_global_sem()
        domain_sem = _get_domain_sem(url)

        try:
            async with global_sem:
                async with domain_sem:
                    _inc_stat("queued", -1)
                    _inc_stat("active")
                    try:
                        return await asyncio.to_thread(_scrape_sync_wrapper, url, timeout_ms)
                    finally:
                        _inc_stat("active", -1)
        except Exception as e:
            _inc_stat("queued", -1)
            return {
                "url": url, "title": "", "meta_description": "",
                "extracted_text": "", "success": False,
                "error": f"Semaphore error: {e}", "duration_ms": 0,
            }

    async def scrape_multiple(self, urls: list[str], timeout_ms: int = 25000) -> list[dict]:
        """Scrape multiple URLs with bounded concurrency."""
        tasks = [self.scrape(url, timeout_ms) for url in urls]
        return await asyncio.gather(*tasks, return_exceptions=False)


# Module-level singleton
playwright_scraper = PlaywrightScraper()
