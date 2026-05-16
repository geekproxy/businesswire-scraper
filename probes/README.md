# Reconnaissance probes

These four scripts mirror the four discoveries that drove the design of
the main scraper. Run them in order, top to bottom, to reproduce the
investigation and watch Akamai's behaviour on each surface yourself.

| # | Script | Question it answers |
|---|---|---|
| 01 | `01_baseline_chromium.py` | Does headless Chromium reach businesswire.com at all? *(spoiler: no — HTTP/2 reset on every variant)* |
| 02 | `02_patchright_proxy.py` | Does Patchright + residential proxy pass? *(homepage and release pages: yes; `/newsroom`: still no)* |
| 03 | `03_two_stage_bypass.py` | Can we hand off Akamai cookies from Patchright to `curl_cffi` and download release pages 10× faster? *(yes)* |
| 04 | `04_reverse_search_modal.py` | What backend powers the magnifier-icon search in the header? *(Algolia for content; press releases are client-side filtered from a tiny embedded list — no usable search API)* |

The conclusion `04` leads to is why the production scraper uses
businesswire's own MRSS feed (`feed.businesswire.com/mrss/home/?rss=…`)
plus the S3-hosted daily sitemap, both listed in their `robots.txt`.

## Setup

These probes share proxy credentials with the main scraper. Set
`BW_PROXY_USERNAME` and `BW_PROXY_PASSWORD` in `.env` at the repo root
(see `.env.example`). Optional overrides via env vars:
`BW_PROXY_HOST`, `BW_PROXY_ROTATING_PORT`, `BW_PROXY_STICKY_PORT`,
`BW_PROXY_COUNTRY`.

## Run

```
./venv/bin/python3 probes/01_baseline_chromium.py
./venv/bin/python3 probes/02_patchright_proxy.py
./venv/bin/python3 probes/03_two_stage_bypass.py
./venv/bin/python3 probes/04_reverse_search_modal.py "nasdaq"
```

`04` dumps captured XHRs and the modal DOM to `/tmp/bw_header_search/`
for off-line inspection.

## Note on release URLs

`02` and `03` hard-code two release URLs from when the investigation
was run. Old releases stay accessible for a long time on businesswire,
but if you see a 404 just substitute any current release URL —
the behaviour we're testing is independent of which release you pick.
