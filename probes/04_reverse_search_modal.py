"""
Step 4: reverse-engineer the search modal in businesswire's header (the
magnifier icon visible on every page, including /).

What this probe does:
  1. Patchright warmup on the homepage over sticky-US residential.
  2. Walks every header element with aria-label="Search", clicks the first
     visible one. Two exist — mobile and desktop variants.
  3. Types a query into the modal's <input type="search">.
  4. Captures every non-static XHR/fetch the page makes while typing and
     after pressing Enter.
  5. Dumps captured calls + final DOM to /tmp/bw_header_search/ for review.

What you should observe:
  * The Algolia endpoint (1dfqiezxuz-{1,2,3}.algolianet.com/1/indexes/*/queries)
    is hit. App ID 1DFQIEZXUZ. Search key is public, sitting in the
    homepage HTML.
  * All hits arrays come back EMPTY for any press-release-related query
    — Algolia indexes here are for content pages only (home, contacts,
    help, ...), not for press releases.
  * In the modal DOM you can still see a "News" section with release
    links — that section is fed from a small (~10) list of latest
    releases that the page itself embeds via Next.js props, then filtered
    client-side by the typed substring.

The conclusion the probe lets you make: there is no exposed backend
search API for press releases. Hence the production pipeline uses the
MRSS feed instead (see scraper.py).

Run:  ./venv/bin/python3 probes/04_reverse_search_modal.py "nasdaq"
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from patchright.async_api import async_playwright

from _common import UA_CHROME, patchright_proxy


OUT = Path("/tmp/bw_header_search")
OUT.mkdir(parents=True, exist_ok=True)


def is_static(url: str) -> bool:
    return any(url.split("?")[0].endswith(ext) for ext in (
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
        ".css", ".woff", ".woff2", ".ttf", ".ico", ".js",
    ))


async def main(query: str = "nasdaq"):
    captured: list[dict] = []

    async def on_response(resp):
        url = resp.url
        if is_static(url):
            return
        try:
            body = await resp.text()
        except Exception:
            body = "<binary>"
        req = resp.request
        try:
            req_headers = await req.all_headers()
        except Exception:
            req_headers = {}
        captured.append({
            "method": req.method,
            "url": url,
            "status": resp.status,
            "request_headers": req_headers,
            "post_data": req.post_data,
            "response_content_type": resp.headers.get("content-type", ""),
            "response_body": body[:8000],
            "response_size": len(body) if isinstance(body, str) else None,
        })

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chromium",
            args=["--no-sandbox"],
        )
        context = await browser.new_context(
            proxy=patchright_proxy(),
            user_agent=UA_CHROME,
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            timezone_id="America/New_York",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()
        page.on("response", on_response)

        print("[1/5] homepage warmup")
        await page.goto("https://www.businesswire.com/",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(8000)

        print("[2/5] mouse motion / scroll")
        await page.mouse.move(120, 200)
        await page.mouse.move(400, 350, steps=10)
        await page.mouse.wheel(0, 500)
        await page.wait_for_timeout(1500)
        await page.mouse.wheel(0, -300)
        await page.wait_for_timeout(1500)

        print("[3/5] click visible header Search button")
        buttons = await page.query_selector_all('header [aria-label="Search"]')
        clicked = False
        for i, btn in enumerate(buttons):
            try:
                if await btn.is_visible():
                    await btn.click()
                    print(f"  clicked button #{i}")
                    clicked = True
                    break
            except Exception as e:
                print(f"  candidate #{i} error: {e}")
        if not clicked:
            print("  no visible Search button — aborting probe")
            await browser.close()
            return

        await page.wait_for_timeout(2000)
        print(f"[4/5] typing query: {query!r}")
        el = await page.wait_for_selector(
            'input[type="search"]:visible', timeout=5000, state="visible",
        )
        await el.click()
        await el.type(query, delay=180)
        await page.wait_for_timeout(15000)
        await el.press("Enter")
        await page.wait_for_timeout(15000)

        print(f"[5/5] saving {len(captured)} captured network entries")
        (OUT / "captured.json").write_text(json.dumps(captured, indent=2, default=str))
        (OUT / "modal_dom.html").write_text(await page.content())

        seen = set()
        for c in captured:
            u = c["url"].split("?")[0]
            if u in seen:
                continue
            seen.add(u)
            print(f"   * {c['method']:5s} {c['status']} {u}")

        await browser.close()


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "nasdaq"
    asyncio.run(main(q))
