"""
Step 2: swap plain Playwright for Patchright (Chromium with binary stealth
patches) and go through a sticky-US residential proxy. Expected behaviour
on businesswire.com:

  - homepage:    HTTP 200, ~800–900 KB              (passes)
  - /newsroom:   "Page Unavailable", ~700 bytes      (still blocked — Akamai
                                                      runs a stricter sensor
                                                      on this endpoint)
  - release page /news/home/{id}/en/...: HTTP 200, ~600 KB
                                                     (passes — same level of
                                                      protection as homepage)

This is the moment we discover that release pages themselves are reachable
under Patchright, so the search problem can be solved independently from
the page-fetch problem.

Run:  ./venv/bin/python3 probes/02_patchright_proxy.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from patchright.async_api import async_playwright

from _common import UA_CHROME, patchright_proxy


async def run(label: str, with_proxy: bool):
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chromium",
            args=["--no-sandbox"],
        )
        kwargs = {"user_agent": UA_CHROME, "locale": "en-US"}
        if with_proxy:
            kwargs["proxy"] = patchright_proxy()
        context = await browser.new_context(**kwargs)
        page = await context.new_page()
        urls = [
            "https://www.businesswire.com/",
            "https://www.businesswire.com/newsroom",
            # a real recent release URL — feel free to swap in another
            "https://www.businesswire.com/news/home/20260421852080/en",
        ]
        for url in urls:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(4000)
                content = await page.content()
                print(f"[{label}] {url}: title={await page.title()!r} len={len(content)}")
            except Exception as e:
                print(f"[{label}] {url}: FAIL {type(e).__name__}: {e}")
        await browser.close()


async def main():
    await run("noproxy", False)
    print("---")
    await run("sticky-us proxy", True)


if __name__ == "__main__":
    asyncio.run(main())
