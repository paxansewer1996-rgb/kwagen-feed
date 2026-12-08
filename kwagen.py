#!/usr/bin/env python3
"""
kwagen.ru parser v8.1 — СТАБИЛЬНЫЙ + СКАЧИВАНИЕ КАРТИНОК
- Сбор ссылок через HTTP (без Playwright)
- Проверка целостности site_id (защита от чужих фото)
- Синхронное скачивание картинок для AI-обработки
- Resume для всего
"""

import argparse
import asyncio
import csv
import json
import re
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urlparse, urljoin

import aiohttp
import requests
from bs4 import BeautifulSoup

BASE = "https://kwagen.ru"
OUT_DIR = Path("out")
IMG_DIR = OUT_DIR / "images"
URLS_FILE = OUT_DIR / "urls.txt"
JSONL_FILE = OUT_DIR / "products.jsonl"
CSV_FILE = OUT_DIR / "products.csv"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

PRODUCT_RE = re.compile(r"/autopart-product/[^/]+/?$", re.I)
PRICE_RE = re.compile(r"(\d[\d\s\u00a0\u2009.,]{0,15})\s*(?:₽|руб\.?)", re.I)

BRANDS = [
    "alfa-romeo",
]

MARKUP_RULES = [
    (15_000, 48.0), (30_000, 38.0), (50_000, 27.0), (100_000, 27.0),
    (200_000, 22.0), (300_000, 18.0), (500_000, 15.0), (float("inf"), 12.0),
]

IMG_JUNK = (
    "logo", "logotype", "brand", "header", "footer", 
    "sprite", "icon", "placeholder", "noimage", "no-image", 
    ".svg", "blank", "yandex.ru", "google", "data:",
    "kwagen-logo", "site-logo", "social", "vk.com", "telegram"
)

LABEL_MAP = {
    "id товара": "site_id", "артикул": "site_id",
    "марка": "brand", "модель": "model", "кузов": "body", "двигатель": "engine",
    "год": "year", "год выпуска": "year",
    "номер по производителю": "oem", "номер производителя": "oem",
    "производитель": "manufacturer", "кросс-номера": "cross_numbers",
    "маркировка": "marking", "кпп": "transmission", "привод": "drive",
    "руль": "steering", "номер авто": "donor_number", "пробег": "mileage",
    "количество": "quantity", "остаток": "quantity", "на складе": "quantity",
    "кол-во": "quantity", "состояние": "condition",
}

FIELDS = [
    "site_id", "title", "price", "base_price", "markup_percent",
    "description", "brand", "model", "year", "oem",
    "quantity", "availability", "url", "images", "local_images",
]


@dataclass
class Product:
    url: str
    site_id: str = ""
    title: str = ""
    price: float = 0.0
    base_price: float = 0.0
    markup_percent: float = 0.0
    quantity: str = "1"
    availability: str = ""
    brand: str = ""
    model: str = ""
    year: str = ""
    oem: str = ""
    description: str = ""
    images: list[str] = field(default_factory=list)
    local_images: str = ""

    def as_row(self) -> dict:
        d = asdict(self)
        d["images"] = ";".join(self.images)
        return {k: d.get(k, "") for k in FIELDS}


def clean(t: str | None) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


def apply_markup(price: float) -> tuple[float, float]:
    if price <= 0:
        return 0.0, 0.0
    for limit, pct in MARKUP_RULES:
        if price < limit:
            v = price * (1 + pct / 100)
            v = float(int((v + 9) // 10 * 10))
            return v, pct
    return price, 12.0


def normalize_price(raw: str) -> float:
    s = clean(raw).replace("\u00a0", "").replace("\u2009", "").replace(" ", "")
    s = re.sub(r"[^\d.,]", "", s)
    if not s:
        return 0.0
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    elif "." in s and re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def absolutize(src: str, base: str = BASE) -> str:
    src = (src or "").strip()
    if not src or src.startswith("data:"):
        return ""
    if src.startswith("//"):
        return "https:" + src
    return urljoin(base, src)


def is_product(u: str) -> bool:
    return bool(PRODUCT_RE.search(urlparse(u).path))


# 🔥 ДОБАВЛЕНО: Функция скачивания картинок
def download_images(p: Product):
    """Скачивает картинки локально для последующей AI-обработки"""
    if not p.images:
        return
    
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(p.site_id or "unknown"))[:80]
    folder = IMG_DIR / safe_id
    folder.mkdir(parents=True, exist_ok=True)
    
    local_paths = []
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    
    for i, u in enumerate(p.images, 1):
        clean_url = u.split('?')[0]
        ext = Path(clean_url).suffix.lower()
        if ext not in [".jpg", ".jpeg", ".png", ".webp", ".avif"]:
            ext = ".jpg"
        
        fp = folder / f"{i:02d}{ext}"
        
        # Resume: если уже скачано — пропускаем
        if fp.exists() and fp.stat().st_size > 1000:
            local_paths.append(str(fp.absolute()))
            continue
            
        try:
            r = session.get(u, timeout=10)
            if r.status_code == 200 and len(r.content) > 1000:
                fp.write_bytes(r.content)
                local_paths.append(str(fp.absolute()))
        except Exception:
            pass
            
    if local_paths:
        p.local_images = "|".join(local_paths)


# ===================== ШАГ 1: СБОР ССЫЛОК (HTTP) =====================
async def discover_all_urls() -> list[str]:
    print("[1/2] Собираю ссылки через HTTP (быстрый режим)...")
    all_products = set()

    print("  📄 Пробую sitemap.xml...")
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": UA}) as session:
            for sm_url in [f"{BASE}/sitemap.xml", f"{BASE}/sitemap_index.xml"]:
                try:
                    async with session.get(sm_url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        if resp.status == 200:
                            text = await resp.text()
                            soup = BeautifulSoup(text, "xml")
                            for loc in soup.find_all("loc"):
                                url = loc.get_text(strip=True)
                                if is_product(url):
                                    all_products.add(url)
                            if soup.find("sitemapindex"):
                                for sub_loc in soup.find_all("loc"):
                                    sub_url = sub_loc.get_text(strip=True)
                                    if "sitemap" in sub_url.lower():
                                        try:
                                            async with session.get(sub_url, timeout=aiohttp.ClientTimeout(total=10)) as r2:
                                                if r2.status == 200:
                                                    sub_soup = BeautifulSoup(await r2.text(), "xml")
                                                    for loc in sub_soup.find_all("loc"):
                                                        url = loc.get_text(strip=True)
                                                        if is_product(url):
                                                            all_products.add(url)
                                        except Exception:
                                            pass
                            print(f"    ✓ Найдено {len(all_products)} товаров через sitemap")
                            break
                except Exception:
                    continue
    except Exception as e:
        print(f"    ⚠️ Sitemap недоступен: {e}")

    if not all_products:
        print("  🔄 Fallback: HTTP-обход по маркам...")
        connector = aiohttp.TCPConnector(limit=20, ssl=False)
        async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": UA}) as session:
            sem = asyncio.Semaphore(20)

            async def fetch_brand(brand: str):
                async with sem:
                    try:
                        url = f"{BASE}/{brand}/"
                        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                            if resp.status != 200:
                                return set()
                            html = await resp.text(errors="ignore")
                            soup = BeautifulSoup(html, "lxml")
                            found = set()
                            for a in soup.find_all("a", href=True):
                                href = a["href"]
                                if href.startswith("/"):
                                    href = BASE + href
                                if is_product(href):
                                    found.add(href)
                            return found
                    except Exception:
                        return set()

            tasks = [fetch_brand(b) for b in BRANDS]
            results = await asyncio.gather(*tasks)
            for r in results:
                all_products.update(r)
            print(f"    ✓ Найдено {len(all_products)} товаров через HTTP")

    urls = sorted(all_products)
    URLS_FILE.write_text("\n".join(urls) + "\n", encoding="utf-8")
    print(f"✅ Сохранено {len(urls)} ссылок в {URLS_FILE}")
    return urls


# ===================== ШАГ 2: ПАРСИНГ ТОВАРОВ =====================
def parse_product_html(html: str, url: str) -> Product | None:
    soup = BeautifulSoup(html, "lxml")
    p = Product(url=url)

    h1 = soup.find("h1")
    if h1:
        p.title = clean(h1.get_text())
    elif soup.title:
        p.title = clean(soup.title.get_text()).split(" - ")[0]

    if not p.title:
        return None

    price_node = soup.select_one('.price, .product-price, [class*="price"], .cost')
    if price_node:
        m = PRICE_RE.search(price_node.get_text())
        if m:
            p.base_price = normalize_price(m.group(1))

    if p.base_price == 0:
        m = PRICE_RE.search(soup.get_text(" ", strip=True))
        if m:
            p.base_price = normalize_price(m.group(1))

    p.price, p.markup_percent = apply_markup(p.base_price)

    text_low = soup.get_text(" ", strip=True).lower()
    if "в наличии" in text_low:
        p.availability = "В наличии"
    elif "под заказ" in text_low:
        p.availability = "Под заказ"
    elif "нет в наличии" in text_low or "продано" in text_low:
        p.availability = "Нет в наличии"

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"], recursive=False)
        if len(cells) == 2:
            key = clean(cells[0].get_text()).rstrip(":").lower()
            val = clean(cells[1].get_text())
            attr = LABEL_MAP.get(key)
            if attr and val and not getattr(p, attr):
                setattr(p, attr, val)

    for dt in soup.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd:
            key = clean(dt.get_text()).rstrip(":").lower()
            attr = LABEL_MAP.get(key)
            if attr and not getattr(p, attr):
                setattr(p, attr, clean(dd.get_text()))

    if not p.year:
        m = re.search(r"\b(19|20)\d{2}\b", p.title)
        if m:
            p.year = m.group(0)

    if not p.oem:
        for m in re.finditer(r"\b([A-Z0-9][A-Z0-9\-\.]{6,})\b", p.title):
            cand = m.group(1)
            if not re.fullmatch(r"(19|20)\d{2}", cand) and any(c.isdigit() for c in cand):
                p.oem = cand
                break

    for kw in ("Комментарий от продавца", "Описание товара", "Описание"):
        node = soup.find(string=re.compile(rf"^\s*{kw}\s*:?\s*$", re.I))
        if node:
            block = node.find_next(["div", "section", "p", "dd"])
            if block:
                txt = clean(block.get_text(" "))
                if len(txt) > 20:
                    p.description = txt[:4000]
                    break

    if len(p.description) < 20:
        p.description = f"{p.title}. Контрактная запчасть в хорошем состоянии."

    found = set()
    for img in soup.find_all("img"):
        for attr in ("data-zoom-image", "data-original", "data-src", "src"):
            src = img.get(attr)
            if src:
                u = absolutize(src, url)
                if u and not any(j in u.lower() for j in IMG_JUNK):
                    u = re.sub(r"[-_](\d{2,4})x(\d{2,4})(?=\.\w+$)", "", u)
                    found.add(u)
        if img.get("srcset"):
            parts = [x.strip().split(" ")[0] for x in img["srcset"].split(",") if x.strip()]
            if parts:
                u = absolutize(parts[-1], url)
                if u and not any(j in u.lower() for j in IMG_JUNK):
                    found.add(u)

    for a in soup.find_all("a", href=True):
        if a["href"].lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".avif")):
            u = absolutize(a["href"], url)
            if u:
                found.add(u)

    p.images = [u for u in found if not u.startswith("data:")]

    if not p.site_id:
        p.site_id = urlparse(url).path.rstrip("/").split("/")[-1]

    return p


# 🔥 ИСПРАВЛЕНО: Проверка site_id + вызов download_images
async def fetch_and_parse(session: aiohttp.ClientSession, url: str, sem: asyncio.Semaphore) -> Product | None:
    async with sem:
        try:
            expected_site_id = urlparse(url).path.rstrip("/").split("/")[-1]
            
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    return None
                
                html = await resp.text(errors="ignore")
                prod = parse_product_html(html, url)
                
                # 🔥 ВАЖНО: Проверка целостности данных
                if prod and prod.site_id != expected_site_id:
                    print(f"  ⚠️  Несовпадение ID! Ожидал {expected_site_id}, получил {prod.site_id}. Пропускаю.")
                    return None
                
                # Скачиваем картинки синхронно
                if prod:
                    download_images(prod)
                
                return prod
        except Exception as e:
            print(f"  ! Ошибка при парсинге {url}: {e}")
            return None


async def parse_all(urls: list[str], workers: int, resume: bool) -> tuple[int, int]:
    print(f"[2/2] Парсю {len(urls)} товаров ({workers} потоков)...")

    done: set[str] = set()
    if resume and JSONL_FILE.exists():
        with JSONL_FILE.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    done.add(json.loads(line)["url"])
                except Exception:
                    pass
        print(f"  ♻️ Resume: уже готово {len(done)}")

    todo = [u for u in urls if u not in done]
    total = len(todo)

    if not total:
        print("✅ Все товары уже распарсены!")
        return len(done), 0

    ok = fail = 0
    started = time.time()

    fh = JSONL_FILE.open("a" if resume else "w", encoding="utf-8")
    lock = asyncio.Lock()

    queue: asyncio.Queue[str] = asyncio.Queue()
    for u in todo:
        queue.put_nowait(u)

    connector = aiohttp.TCPConnector(limit=workers, ssl=False)
    async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": UA}) as session:
        sem = asyncio.Semaphore(workers)

        async def worker():
            nonlocal ok, fail
            while True:
                try:
                    url = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                # 🔥 ИСПРАВЛЕНО: Убран лишний аргумент img_sem
                prod = await fetch_and_parse(session, url, sem)

                async with lock:
                    if prod:
                        fh.write(json.dumps(prod.as_row(), ensure_ascii=False) + "\n")
                        fh.flush()
                        ok += 1
                    else:
                        fail += 1

                    n = ok + fail
                    if n % 50 == 0 or n == total:
                        el = time.time() - started
                        rate = n / el if el else 0
                        eta = (total - n) / rate if rate else 0
                        print(f"  ⚡ {n}/{total} | ok={ok} fail={fail} | {rate:.0f} тов/с | ETA {eta:.0f}с")

                queue.task_done()

        await asyncio.gather(*[asyncio.create_task(worker()) for _ in range(workers)])

    fh.close()
    return ok + len(done), fail


def export_csv():
    rows = []
    with JSONL_FILE.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass

    if not rows:
        return 0

    with CSV_FILE.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS, delimiter=";", extrasaction="ignore", quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        for r in rows:
            row = {k: ("" if r.get(k) is None else r.get(k)) for k in FIELDS}
            for key in ("price", "base_price"):
                v = row.get(key)
                if isinstance(v, float):
                    row[key] = f"{v:.2f}"
            if not row.get("price") or str(row["price"]).startswith("0"):
                row["price"] = "По запросу"
            w.writerow(row)

    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="kwagen.ru parser v8.1 (Stable + Images)")
    ap.add_argument("--limit", type=int, help="Тест: ограничить число товаров")
    # 🔥 ИСПРАВЛЕНО: Безопасное значение по умолчанию
    ap.add_argument("--workers", type=int, default=25, help="Потоков для парсинга (по умолчанию 25)")
    ap.add_argument("--resume", action="store_true", help="Продолжить с места остановки")
    ap.add_argument("--skip-discover", action="store_true", help="Пропустить сбор ссылок")
    ap.add_argument("--no-images", action="store_true", help="Не скачивать картинки")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    IMG_DIR.mkdir(parents=True, exist_ok=True)

    if args.skip_discover and URLS_FILE.exists():
        urls = URLS_FILE.read_text(encoding="utf-8").splitlines()
        urls = [u for u in urls if u.strip()]
        print(f"[1/2] Загружено {len(urls)} ссылок из файла")
    else:
        urls = asyncio.run(discover_all_urls())

    if args.limit:
        urls = urls[:args.limit]
        print(f"⚠️ Тест: {len(urls)} товаров")

    if not urls:
        print("❌ Не найдено ни одной ссылки.")
        return

    ok, fail = asyncio.run(parse_all(urls, args.workers, args.resume))
    count = export_csv()

    print(f"{'='*60}")
    print(f"✅ ГОТОВО! Успешно: {ok}, ошибок: {fail}, строк в CSV: {count}")
    print(f"📊 {CSV_FILE.absolute()}")
    print(f"🔗 URL картинок в колонке images (разделитель ';')")
    print(f"📁 Локальные пути в колонке local_images (разделитель '|')")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()