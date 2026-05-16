"""
Step 1 of the investigation: prove that a plain headless Chromium cannot
reach businesswire.com at all — neither directly nor through a residential
proxy. Akamai resets the HTTP/2 handshake the moment a "headless Chrome"
TLS/HTTP-2 signature shows up.

Expected outcome on every variant: net::ERR_HTTP2_PROTOCOL_ERROR.

Run:  ./venv/bin/python3 probes/01_baseline_chromium.py
"""
import asyncio

from playwright.async_api import async_playwright

from _common import UA_CHROME


VARIANTS = [
    ("default headless", []),
    ("headless=new", ["--headless=new"]),
    ("disable-h2-features", ["--disable-features=Http2"]),
    ("disable-blink-auto", ["--disable-blink-features=AutomationControlled"]),
    ("combo", ["--headless=new", "--disable-blink-features=AutomationControlled"]),
]


async def main():
    async with async_playwright() as p:
        for name, extra in VARIANTS:
            print(f"--- {name} | args={extra}")
            browser = await p.chromium.launch(headless=True,
                                              args=["--no-sandbox", *extra])
            context = await browser.new_context(user_agent=UA_CHROME, locale="en-US")
            page = await context.new_page()
            try:
                await page.goto("https://www.businesswire.com/",
                                wait_until="domcontentloaded", timeout=30000)
                print(f"  OK: title={await page.title()!r} "
                      f"len={len(await page.content())}")
            except Exception as e:
                print(f"  FAIL: {e}")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
