"""
Step 3: the two-stage flow from https://geekproxy.io/blog/akamai applied to
businesswire.

  Stage 1 (Patchright):
    - open homepage over sticky-US residential
    - mouse motion + scroll to satisfy Akamai's behavioural layer
    - open one release page to collect a clean, in-flow _abck
    - read all cookies

  Stage 2 (curl_cffi):
    - new session with impersonate="chrome131" (matches Patchright's Chromium)
    - inject the cookies under .businesswire.com
    - same sticky proxy (IP must not change inside the flow)
    - GET another release page — should land HTTP 200, ~400 KB

If stage 2 lands a real HTML, we now have a production pattern: Patchright
only for cookie refresh, curl_cffi for the actual bulk download.

Run:  ./venv/bin/python3 probes/03_two_stage_bypass.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from curl_cffi import requests as ccffi
from patchright.async_api import async_playwright

from _common import UA_CHROME, patchright_proxy, sticky_proxy_url


TARGET = "https://www.businesswire.com/news/home/20260421852080/en"
SECOND_TARGET = "https://www.businesswire.com/news/home/20260423800470/en"


async def stage1_warmup(release_url: str):
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chromium",
            args=["--no-sandbox"],
        )
        try:
            context = await browser.new_context(
                proxy=patchright_proxy(),
                user_agent=UA_CHROME,
                viewport={"width": 1366, "height": 900},
                locale="en-US",
                timezone_id="America/New_York",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            page = await context.new_page()

            print("[stage1] visiting homepage...")
            await page.goto("https://www.businesswire.com/",
                            wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(7000)

            print("[stage1] simulating mouse motion...")
            await page.mouse.move(120, 200)
            await page.mouse.move(400, 350, steps=12)
            await page.mouse.wheel(0, 600)
            await page.wait_for_timeout(1500)
            await page.mouse.wheel(0, -300)
            await page.wait_for_timeout(2000)

            print(f"[stage1] visiting target release: {release_url}")
            await page.goto(release_url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(6000)

            cookies = await context.cookies()
            akamai = [c["name"] for c in cookies
                      if c["name"] in {"_abck", "bm_sz", "ak_bmsc", "bm_sv", "bm_so", "bm_s"}]
            print(f"[stage1] collected {len(cookies)} cookies (Akamai: {akamai})")
            return cookies
        finally:
            await browser.close()


def stage2_curlcffi(cookies, release_url: str):
    jar = {c["name"]: c["value"] for c in cookies
           if c.get("domain", "").endswith("businesswire.com")}
    print(f"[stage2] passing {len(jar)} bw cookies to curl_cffi")

    proxy = sticky_proxy_url()
    s = ccffi.Session(impersonate="chrome131", timeout=30,
                      proxies={"http": proxy, "https": proxy})
    for k, v in jar.items():
        s.cookies.set(k, v, domain=".businesswire.com")

    headers = {
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.businesswire.com/",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
    }
    r = s.get(release_url, headers=headers, allow_redirects=True)
    print(f"[stage2] HTTP {r.status_code} | size {len(r.text)} | final {r.url}")
    if 200 <= r.status_code < 300 and len(r.text) > 50000:
        print("[stage2] LOOKS GOOD — full release page received via curl_cffi")
    elif "Page Unavailable" in r.text or "sec-bc" in r.text or len(r.text) < 5000:
        print("[stage2] BLOCKED — Akamai challenge / page unavailable")


async def main():
    cookies = await stage1_warmup(TARGET)
    stage2_curlcffi(cookies, TARGET)
    print("--- second release with the same cookies ---")
    stage2_curlcffi(cookies, SECOND_TARGET)


if __name__ == "__main__":
    asyncio.run(main())
