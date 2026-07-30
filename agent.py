#!/usr/bin/env python3
"""
AI-агент поиска коммерческого помещения в аренду в Монреале под церковь.

Что делает:
1. Раз в N часов обходит объявления на DuProprio (chosen because it has
   clean, scrapable listing pages without heavy JS/anti-bot protection).
2. Для каждого объявления вытаскивает: цену, площадь, адрес.
3. Геокодирует адрес через бесплатный OpenStreetMap Nominatim API.
4. Скачивает официальные данные станций метро STM (GTFS) и считает
   расстояние по прямой до ближайшей станции -> оценивает время пешком.
5. Прогоняет описание через OpenAI, чтобы понять, подходит ли помещение
   под религиозное/общественное использование (зонирование в тексте
   объявления, если оно упомянуто).
6. Если всё совпадает с критериями — шлёт алерт в Telegram.
7. Хранит уже отправленные объявления, чтобы не дублировать алерты.

ВАЖНО:
- Скрипт не может подтвердить юридическое зонирование (разрешено ли
  "lieu de culte") — это видно только из текста объявления или после
  звонка арендодателю / арендатору нужно проверить зонирование в
  арондисмане (см. https://montreal.ca -> "règlement de zonage").
- DuProprio выбран как основной источник, т.к. Centris и Kijiji
  агрессивно блокируют автоматический доступ (Cloudflare/JS). При
  желании можно добавить дополнительные источники аналогичным образом
  (см. функцию `parse_duproprio_listing`, скопируйте паттерн для
  других сайтов).

Установка:
    pip install requests beautifulsoup4 openai flask

Переменные окружения:
    OPENAI_API_KEY
    TELEGRAM_BOT_TOKEN
    TELEGRAM_CHAT_ID
"""

import csv
import json
import math
import os
import re
import threading
import time
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from flask import Flask
from openai import OpenAI

# ================= КОНФИГУРАЦИЯ =================
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "YOUR_OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")

MAX_BUDGET_CAD = 2200          # CAD в месяц
MIN_AREA_M2 = 100              # квадратных метров (~1076 pi2)
MAX_WALK_MIN_TO_METRO = 10     # минут пешком до ближайшей станции метро
WALK_SPEED_KMH = 4.8           # средняя скорость пешехода

CHECK_INTERVAL_SECONDS = 3 * 60 * 60  # раз в 3 часа

SEEN_LISTINGS_FILE = "seen_listings.json"
MATCHES_CSV = "matches.csv"

DUPROPRIO_SEARCH_URL = "https://duproprio.com/fr/location/montreal/commerce-a-louer"

STM_GTFS_URL = "https://www.stm.info/sites/default/files/gtfs/gtfs_stm.zip"
# =================================================

client = OpenAI(api_key=OPENAI_API_KEY)
app = Flask(__name__)


@app.route("/")
def home():
    return "Church space finder agent is running!"


# ---------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------
def send_telegram_alert(message: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        r = requests.post(url, json=payload, timeout=15)
        return r.json()
    except Exception as e:
        print(f"[!] Ошибка отправки в Telegram: {e}")


# ---------------------------------------------------------------------
# Гео: адрес -> координаты, координаты -> ближайшее метро
# ---------------------------------------------------------------------
def geocode_address(address: str):
    """Бесплатный геокодинг через Nominatim (OpenStreetMap)."""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": f"{address}, Montreal, QC, Canada", "format": "json", "limit": 1},
            headers={"User-Agent": "ChurchSpaceFinderBot/1.0 (contact: your-email@example.com)"},
            timeout=15,
        )
        data = r.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as e:
        print(f"[!] Ошибка геокодинга '{address}': {e}")
    return None, None


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def load_metro_stations():
    """
    Скачивает официальные данные STM (GTFS) и возвращает список станций метро
    вида [(name, lat, lon), ...]. GTFS обновляется STM регулярно, поэтому
    точность выше, чем у захардкоженного списка координат.
    """
    import io
    import zipfile

    try:
        r = requests.get(STM_GTFS_URL, timeout=30)
        z = zipfile.ZipFile(io.BytesIO(r.content))
        with z.open("stops.txt") as f:
            text = io.TextIOWrapper(f, encoding="utf-8-sig")
            reader = csv.DictReader(text)
            stations = []
            for row in reader:
                # В GTFS STM станции метро помечены location_type=1 (родительская станция)
                if row.get("location_type") == "1":
                    stations.append((row["stop_name"], float(row["stop_lat"]), float(row["stop_lon"])))
            return stations
    except Exception as e:
        print(f"[!] Не удалось загрузить GTFS STM ({e}). "
              f"Проверка расстояния до метро будет пропущена.")
        return []


def nearest_metro_walk_minutes(lat, lon, stations):
    if not stations or lat is None:
        return None, None
    best = min(stations, key=lambda s: haversine_km(lat, lon, s[1], s[2]))
    dist_km = haversine_km(lat, lon, best[1], best[2])
    # +20% на непрямой маршрут пешком (кварталы, а не по прямой)
    walk_minutes = (dist_km * 1.2) / WALK_SPEED_KMH * 60
    return best[0], walk_minutes


# ---------------------------------------------------------------------
# Парсинг DuProprio
# ---------------------------------------------------------------------
PRICE_RE = re.compile(r"([\d\s]+)\s*\$\s*/\s*mois")
PRICE_PSF_RE = re.compile(r"([\d.]+)\s*\$\s*/\s*pied carr")
AREA_RE = re.compile(r"([\d\s]+)\s*pi[ée]?\s*[²2]?\s*\(([\d.,]+)\s*m[²2]\)")


def list_duproprio_listings(max_pages=3):
    """Возвращает список ссылок на объявления с страницы поиска DuProprio."""
    links = []
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; ChurchSpaceFinderBot/1.0)"})

    resp = session.get(DUPROPRIO_SEARCH_URL, timeout=20)
    soup = BeautifulSoup(resp.text, "html.parser")
    for a in soup.select("a[href*='/commerce-a-louer/hab-']"):
        href = a.get("href")
        if href:
            full = urljoin(DUPROPRIO_SEARCH_URL, href)
            if full not in links:
                links.append(full)
    return links


def parse_duproprio_listing(url):
    """Извлекает цену, площадь и адрес с конкретной страницы объявления."""
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; ChurchSpaceFinderBot/1.0)"})
    try:
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        print(f"[!] Ошибка загрузки {url}: {e}")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    text = soup.get_text(" ")

    # Цена
    price_cad = None
    m = PRICE_RE.search(text)
    if m:
        price_cad = float(m.group(1).replace(" ", "").replace("\xa0", ""))
    else:
        m_psf = PRICE_PSF_RE.search(text)
        # Цена за квадратный фут — переведём в общую стоимость позже,
        # когда узнаем площадь (см. ниже).
        price_psf = float(m_psf.group(1)) if m_psf else None

    # Площадь (берём "superficie disponible maximum", ищем в формате "350 pi² (32.52 m²)")
    area_m2 = None
    m_area = AREA_RE.search(text)
    if m_area:
        area_m2 = float(m_area.group(2).replace(",", "."))

    if price_cad is None and 'price_psf' in dir() and price_psf and area_m2:
        area_sqft = area_m2 * 10.7639
        price_cad = price_psf * area_sqft

    # Заголовок / адрес
    title_tag = soup.find("h1")
    address = title_tag.get_text(strip=True) if title_tag else None

    # Полный текст объявления для передачи в OpenAI (обрезаем, чтобы не раздувать промпт)
    listing_text = text[:3000]

    return {
        "url": url,
        "price_cad": price_cad,
        "area_m2": area_m2,
        "address": address,
        "raw_text": listing_text,
    }


# ---------------------------------------------------------------------
# ИИ-оценка пригодности под церковь
# ---------------------------------------------------------------------
def evaluate_listing_with_ai(listing_text: str):
    prompt = f"""
Проанализируй текст объявления об аренде коммерческой недвижимости в Монреале.
Определи, есть ли в тексте прямые указания, что помещение подходит (или явно
НЕ подходит) для использования как молитвенный дом / религиозная община / церковь
(например, зонирование "usage communautaire", "salle de réunion", "lieu de culte",
"assembly use", или наоборот явный запрет).

Текст объявления:
\"\"\"{listing_text}\"\"\"

Верни ответ строго в формате JSON без лишнего текста:
{{
    "mentions_zoning_or_use": true или false,
    "likely_suitable_for_church": true, false, или null (если неясно из текста),
    "reason": "краткое объяснение на русском"
}}
"""
    try:
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": "Ты аналитик коммерческой недвижимости. Отвечай только валидным JSON."},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        print(f"[!] Ошибка при обращении к OpenAI: {e}")
        return {"mentions_zoning_or_use": False, "likely_suitable_for_church": None, "reason": "AI error"}


# ---------------------------------------------------------------------
# Хранилище уже виденных объявлений (чтобы не спамить повторно)
# ---------------------------------------------------------------------
def load_seen():
    if os.path.exists(SEEN_LISTINGS_FILE):
        with open(SEEN_LISTINGS_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen):
    with open(SEEN_LISTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, ensure_ascii=False, indent=2)


def append_match_csv(row: dict):
    file_exists = os.path.exists(MATCHES_CSV)
    with open(MATCHES_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(row.keys()))
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


# ---------------------------------------------------------------------
# Основной цикл
# ---------------------------------------------------------------------
def run_search_cycle(metro_stations):
    print(f"\n[{datetime.now()}] Запускаю цикл поиска...")
    seen = load_seen()

    try:
        listing_urls = list_duproprio_listings()
    except Exception as e:
        print(f"[!] Не удалось получить список объявлений: {e}")
        return

    print(f"Найдено объявлений на странице: {len(listing_urls)}")

    for url in listing_urls:
        if url in seen:
            continue
        seen.add(url)

        listing = parse_duproprio_listing(url)
        time.sleep(1)  # вежливая пауза между запросами
        if not listing:
            continue

        price_ok = listing["price_cad"] is not None and listing["price_cad"] <= MAX_BUDGET_CAD
        area_ok = listing["area_m2"] is not None and listing["area_m2"] >= MIN_AREA_M2

        if not (price_ok and area_ok):
            continue  # сразу отсеиваем явно не подходящие по цене/площади

        lat, lon = geocode_address(listing["address"] or "")
        metro_name, walk_min = nearest_metro_walk_minutes(lat, lon, metro_stations)
        metro_ok = walk_min is not None and walk_min <= MAX_WALK_MIN_TO_METRO

        ai_eval = evaluate_listing_with_ai(listing["raw_text"])

        print(f" -> {listing['address']}: {listing['price_cad']}$ / {listing['area_m2']}m2 "
              f"/ метро: {metro_name} ~{walk_min:.1f} мин" if walk_min else
              f" -> {listing['address']}: {listing['price_cad']}$ / {listing['area_m2']}m2 / метро: н/д")

        if price_ok and area_ok and metro_ok:
            match_row = {
                "url": listing["url"],
                "address": listing["address"],
                "price_cad": listing["price_cad"],
                "area_m2": listing["area_m2"],
                "nearest_metro": metro_name,
                "walk_minutes": round(walk_min, 1) if walk_min else None,
                "ai_suitable_for_church": ai_eval.get("likely_suitable_for_church"),
                "ai_reason": ai_eval.get("reason"),
            }
            append_match_csv(match_row)

            alert = (
                "🏠 *Найдено подходящее помещение!*\n\n"
                f"📍 **Адрес:** {listing['address']}\n"
                f"💰 **Цена:** {listing['price_cad']:.0f} CAD/мес\n"
                f"📐 **Площадь:** {listing['area_m2']:.0f} м²\n"
                f"🚇 **Метро:** {metro_name} (~{walk_min:.0f} мин пешком)\n"
                f"⛪ **Зонирование/церковь (AI):** {ai_eval.get('reason', 'не указано')}\n"
                f"🔗 {listing['url']}"
            )
            send_telegram_alert(alert)
            print("   ✅ Отправлен алерт в Telegram")

    save_seen(seen)


def background_worker():
    time.sleep(5)
    print("🤖 AI-агент поиска помещения под церковь запущен...")
    print("Загружаю данные станций метро STM...")
    metro_stations = load_metro_stations()
    print(f"Загружено станций метро: {len(metro_stations)}")

    while True:
        run_search_cycle(metro_stations)
        print(f"Следующая проверка через {CHECK_INTERVAL_SECONDS / 3600:.1f} ч.")
        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    t = threading.Thread(target=background_worker)
    t.daemon = True
    t.start()

    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
