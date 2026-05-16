# Промт: сбор данных с businesswire.com

Используй этот документ как полное задание для сборки скрапера. Он включает:
- что должна делать система,
- что **не работает** на businesswire.com и почему,
- что **работает** и в какой комбинации,
- обязательное требование к прокси.

---

## Задача

Раз в 15 минут собирать новые пресс-релизы с businesswire.com по списку
свободных подстрок (тикеры вида `NASDAQ: ADBE`, темы вида `oil`,
`cybersecurity`). Для каждой новой статьи сохранять сырой HTML и JSON с
метаданными. Дублей не сохранять. Запуск ручной (cron), VPS, Linux.

Входные данные:
- список из N запросов (10–50);
- учётные данные резидентского прокси с sticky-сессией;
- директория для архива.

Выход:
- `articles/YYYY/MM/DD/{release_id}.html` — оригинальный HTML страницы релиза;
- `articles/YYYY/MM/DD/{release_id}.json` — метаданные (заголовок, описание,
  дата публикации, какие запросы совпали);
- `db.sqlite` с дедупом и индексом;
- `logs/scraper.log`.

---

## Что НЕ работает на businesswire.com (типичные тупики)

Не трать время на эти подходы — они проверены и срезаются Akamai Bot Manager,
который защищает businesswire.com на максимальной строгости.

1. **`requests` / `httpx` / `aiohttp` со спуфингом User-Agent.**
   Akamai считывает JA3/JA4 TLS-фингерпринт до того, как клиент отправит
   первый HTTP-байт. Любой стандартный Python HTTP клиент классифицируется
   как «не браузер» мгновенно. Главная страница вернёт 200 (там защита
   мягче), но `/newsroom` и `/news/home/{id}/...` вернут 403 либо страницу
   `Page Unavailable` с обфусцированным JS-челленджем.

2. **Чистый `playwright` (Chromium) headless, даже с `playwright-stealth`.**
   На businesswire падает с `net::ERR_HTTP2_PROTOCOL_ERROR` ещё на
   главной — Akamai сбрасывает соединение на этапе HTTP/2 SETTINGS, не
   принимая фингерпринт headless-Chrome.

3. **Парсинг HTML страницы поиска `/newsroom`.**
   Поиск рендерится клиентским JS поверх внутреннего API за Akamai-щитом.
   На /newsroom Akamai отдаёт `Page Unavailable` (715 байт) даже после
   полного warmup'а. Прямую атаку этой страницы делать не надо.

4. **Реверс header search modal (лупа в шапке).**
   Эта модалка — **client-side фильтр** поверх ~10 свежих релизов,
   встроенных в HTML текущей страницы. Backend-search для пресс-релизов
   там нет. Algolia (`appId=1DFQIEZXUZ`, key `3ef401672a314ef0434873a57f64bfd3`)
   используется только для контентных страниц сайта (`prod_api::home.home`,
   `contacts`, `help`, ...), пресс-релизов в её индексах нет.

5. **Algolia с гипотезой "пресс-релизы там же".** Проверено через
   перехват сети в Patchright: все 10+ запрошенных индексов возвращают
   `hits=0` на ticker-запросы. Releases отдельно от Algolia.

6. **Дата-центровый прокси (DigitalOcean / AWS / Hetzner).** Akamai знает
   ASN дата-центров и автоматически проставляет высокий риск-скор. Даже
   с правильным TLS и HTTP/2 фингерпринтом такие IP получают либо 403,
   либо тарпит.

7. **Резидентский прокси без sticky-сессии для скачивания.** На каждом
   запросе меняется IP — Akamai видит «один пользователь, разные IP» и
   выдаёт сигнатуру бота поведенческого слоя. Для скачивания страниц
   нужен **sticky**. (Для MRSS feed rotation допустима — feed.businesswire
   к этому толерантен.)

---

## Обязательное требование: резидентский прокси

Подходят прокси Geekproxy.io:
- `rs.geekproxy.io:823` — **rotating**, новый IP на каждый запрос.
  Используется для fetch'а MRSS feed (один HTTP-запрос на проход; rotation
  помогает обойти случайные «холодные» IP).
- `rs.geekproxy.io:10000..10010` — **пул sticky-сессий**: каждый порт это
  отдельная sticky-сессия со своим IP. Скрипт перед warmup'ом пробует
  порты по очереди quick-GET'ом на businesswire.com и выбирает первый,
  который отвечает быстро. Если посреди прохода куча скачиваний начинает
  таймаутить — повторное probe + выбор нового порта.
- Логин формата `LOGIN__cr.us` для пиннинга гео — **обязательно `us`**,
  потому что страница ставит `en-US` локаль и любое расхождение IP→локаль
  ловится как аномалия.

Любой другой провайдер должен иметь:
- резидентские IP (не дата-центр);
- sticky-сессии длиной не меньше 5 минут;
- возможность пиннить гео;
- (желательно) механизм быстрой смены sticky-сессии — отдельные порты,
  параметр session-id в логине, или подобное.

---

## Что РАБОТАЕТ: финальная архитектура

```
   ┌─────────────────────────────────────────────────┐
   │ STEP 1: MRSS feed                               │
   │ GET https://feed.businesswire.com/mrss/home/    │
   │   ?rss=G1QFDERJXkJcFVJYWQ==                     │
   │ через rotating residential US + curl_cffi       │
   │   с impersonate=chrome131                       │
   │ → XML с ~50 свежими релизами                    │
   │   (title, description, link, pubDate)           │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 2: локальный substring filter              │
   │ для каждого item:                               │
   │   if any(q.lower() in (title+description).lower │
   │          for q in queries) → keep               │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 3: extract release_id из URL,              │
   │ SQLite dedup → только новые                     │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 3.5: sticky port health probe              │
   │ Идём по proxy.sticky_port_range, на каждом      │
   │ порту делаем quick-GET на businesswire.com.     │
   │ Выбираем первый порт, ответ с которого 200      │
   │ и > 50KB за <8 сек.                             │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 4: warmup (Akamai cookies)                 │
   │ Patchright (Chromium stealth) через             │
   │   выбранный STICKY US порт.                     │
   │ Открывает homepage, симулирует мышь/скролл,     │
   │ открывает один из новых релизов.                │
   │ Собирает cookies _abck, ak_bmsc, bm_sv, bm_so.  │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 5: bulk download                           │
   │ curl_cffi с impersonate=chrome131               │
   │   + cookies из step 4                           │
   │   + ТОТ ЖЕ STICKY порт (тот же IP).             │
   │ Параллельно скачивает все новые релизы          │
   │   (5 потоков).                                  │
   │                                                 │
   │ Если ≥50% таймаутят — возвращаемся к step 3.5,  │
   │ выбираем новый порт, делаем warmup заново и     │
   │ ретраим только провалившиеся.                   │
   └────────────┬────────────────────────────────────┘
                ▼
   ┌─────────────────────────────────────────────────┐
   │ STEP 6: persist                                 │
   │ articles/YYYY/MM/DD/{id}.html и .json           │
   │ INSERT в SQLite                                 │
   └─────────────────────────────────────────────────┘

Backfill (если есть подозрение на пропуск или интервал был > 5–10 часов):
   GET S3 sitemap-index (без Akamai, public bucket)
       https://bw-prod-sitemap.s3.us-east-1.amazonaws.com/
         webdmz1.vaprod.businesswire.com/home/smap-bw-mod.xml
   → выбираем daily sitemap по дате → распаковываем .xml.gz
   → ~450 URL'ов с релизами за сутки → фильтр по slug в URL
   → тот же warmup + bulk download
```

### Почему это работает

1. **MRSS feed официально публикуется** businesswire в `robots.txt`
   (`https://www.businesswire.com/robots.txt`) как Sitemap line. Он
   живёт на `feed.businesswire.com` и за Akamai пропускается с тем же
   TLS-импер­сонацией Chrome.

2. **S3 sitemap-индекс** — это `bw-prod-sitemap.s3.us-east-1.amazonaws.com`,
   публичный AWS-bucket без Akamai вообще. Любой обычный HTTP-клиент
   читает его без танцев.

3. **Two-stage cookie transfer для страниц.** Сами `/news/home/{id}/...`
   страницы — strict Akamai с sensor_data. Нужен реальный sensor_data
   POST из браузера, чтобы Akamai выдал валидный `_abck`. Patchright
   (Chromium с binary stealth-патчами) это делает; полученные cookies
   переносятся в curl_cffi с **совпадающей** TLS-импер­сонацией
   (`chrome131`).

4. **Sticky residential US для скачивания.** Один IP на flow, гео
   совпадает с локалью `en-US`.

5. **Substring search вместо ranked.** На наших объёмах (50 свежих × 20
   запросов) это миллисекунды, и для тикеров (`NASDAQ: ADBE`) точность
   ~100% — тикеры всегда в title/description.

### Стек

```
patchright>=1.50.0       # Chromium с binary stealth, для warmup
curl_cffi>=0.8.0         # TLS-импер­сонация Chrome
feedparser>=6.0.11       # парсер MRSS
beautifulsoup4>=4.12     # парсер HTML релизов для метаданных
pyyaml>=6.0
```

Установка браузера: `patchright install chromium`.

---

## Детали реализации

### Fetch MRSS

```python
from curl_cffi import requests as ccffi
import feedparser

proxy = "http://USER__cr.us:PASS@rs.geekproxy.io:823"   # rotating
r = ccffi.get(
    "https://feed.businesswire.com/mrss/home/?rss=G1QFDERJXkJcFVJYWQ==",
    impersonate="chrome131",
    proxies={"http": proxy, "https": proxy},
    timeout=45,
    headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
)
feed = feedparser.parse(r.text)
for entry in feed.entries:
    url = entry.link.replace("http://", "https://", 1).split("?")[0]
    if "/en/" in url:  # english_only filter
        # url, entry.title, entry.description, entry.published
```

Резидентские пулы изредка отдают «холодный» IP — оборачивай в retry
с 2–3 попытками и `time.sleep(2 * attempt)` между ними.

### Substring filter

```python
def matches(item, queries):
    h = f"{item.title}\n{item.description}".lower()
    return [q for q in queries if q.lower() in h]
```

### Patchright warmup (Stage 1)

```python
from patchright.async_api import async_playwright

async with async_playwright() as p:
    browser = await p.chromium.launch(headless=True, channel="chromium",
                                       args=["--no-sandbox"])
    context = await browser.new_context(
        proxy={"server": "http://rs.geekproxy.io:10000",  # sticky
               "username": "USER__cr.us", "password": "PASS"},
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36",
        viewport={"width": 1366, "height": 900},
        locale="en-US",
        timezone_id="America/New_York",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )
    page = await context.new_page()
    await page.goto("https://www.businesswire.com/", wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(12000)
    # behavioural signal — обязательно
    await page.mouse.move(120, 200)
    await page.mouse.move(400, 350, steps=12)
    await page.mouse.wheel(0, 600)
    await page.wait_for_timeout(1500)
    # один реальный релиз — даёт чистый behavioral signal
    await page.goto(SAMPLE_RELEASE_URL, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(5000)
    cookies = await context.cookies()
```

Проверь, что в собранных куках есть хотя бы один из `_abck`, `ak_bmsc`,
`bm_sv` — иначе stage 2 завалится. Если нет — повтори warmup.

### curl_cffi bulk download (Stage 2)

```python
from curl_cffi import requests as ccffi

s = ccffi.Session(impersonate="chrome131", timeout=30,
                  proxies={"http": STICKY_PROXY_URL, "https": STICKY_PROXY_URL})
for c in cookies:
    if c["domain"].endswith("businesswire.com"):
        s.cookies.set(c["name"], c["value"], domain=c["domain"])

headers = {
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.businesswire.com/",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "Upgrade-Insecure-Requests": "1",
}
r = s.get(release_url, headers=headers, allow_redirects=True)
```

Параллельный пул — `ThreadPoolExecutor(max_workers=5)`. Sticky IP один,
больше пяти потоков ловится поведенческим слоем.

Признак провала stage 2:
- `HTTP != 200`;
- `len(html) < 5000`;
- `sec-bc-text-container` или `Page Unavailable` в теле.

На провале — один retry со свежим warmup, дальше оставь на следующий
проход.

### Дедуп и хранение

```sql
CREATE TABLE articles (
    release_id   TEXT PRIMARY KEY,
    url          TEXT NOT NULL,
    title        TEXT,
    published_at TEXT,
    first_seen_at TEXT NOT NULL,
    html_path    TEXT,
    size_bytes   INTEGER
);
CREATE TABLE query_hits (
    query        TEXT NOT NULL,
    release_id   TEXT NOT NULL,
    seen_at      TEXT NOT NULL,
    PRIMARY KEY (query, release_id)
);
```

`release_id` извлекается регуляркой `/news/home/(\d+)/` из URL.

### Cron

```
*/15 * * * * cd /path/to/scraper && ./venv/bin/python3 scraper.py >> logs/cron.log 2>&1
0 6 * * *    cd /path/to/scraper && ./venv/bin/python3 scraper.py --backfill $(date -u -d yesterday +\%F) >> logs/cron.log 2>&1
```

Первая строка — live MRSS каждые 15 минут. Вторая — ежедневный backfill
вчерашнего дня через S3 sitemap.

---

## Ожидаемые показатели

- Live pass с 20 запросами и пустыми/малыми обновлениями: 30–60 сек.
- 0 провалов скачивания на тестовом стенде: Akamai стабильно пускает
  Patchright→curl_cffi пайплайн.
- На пиковые часы (рабочее время США) MRSS возвращает ~50 релизов за
  ~5–10 часов. На спокойные часы — те же ~50 за 24+ часов.

## Когда стек надо корректировать

- **Patchright warmup перестал отдавать `_abck`** → Akamai обновил sensor.
  Обнови `patchright`, попробуй последний `chromium` канал. Если не
  помогает — переходи на `camoufox` (Firefox-based stealth) и парный
  ему `impersonate="firefox-NNN"` в `curl_cffi`. Браузерный движок и
  TLS target должны совпадать.
- **MRSS feed key изменился** → новый ключ опубликован в robots.txt
  на www.businesswire.com (строка `Sitemap: https://feed.businesswire.com/mrss/home/?rss=...`).
- **`feed.businesswire.com` начал жёстко 403/429** → попробуй sticky-IP
  вместо rotating; убедись что `Accept-Language` и `Accept` правильные;
  если совсем — переходи на S3 sitemap как primary source (теряем
  title/description в feed-выдаче, но slug в URL обычно содержит
  заголовок).

## Что не покрывается

- Ranked relevance — у нас substring match. Запросы вида `"oil"`
  поймают много шума; запросы вида `"NASDAQ: ADBE"` точны.
- Релизы вне English-локали — отфильтрованы по умолчанию
  (`english_only: true` в config.yaml).
- Если 15-минутный интервал был нарушен и сами 50 элементов MRSS
  откатились дальше — теряется. Лечится ежедневным `--backfill`.
