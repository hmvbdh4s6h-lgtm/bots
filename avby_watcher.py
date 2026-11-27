"""
av.by watcher: Telegram-бот для мониторинга новых объявлений об авто на av.by.

У каждого пользователя до нескольких мониторингов:
марка/модель -> год -> цена (USD) -> пробег -> коробка -> топливо -> город ->
слова в описании -> минус-слова. Новые объявления приходят с фото.

Запуск:            py avby_watcher.py
Проверка av.by:    py avby_watcher.py check
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

# ================== НАСТРОЙКИ ==================

# Токен НОВОГО бота от @BotFather (не от бота для Куфара).
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or "ВСТАВЬТЕ_ТОКЕН"

# Кому разрешено пользоваться ботом. Пустой список - всем.
# Чтобы ограничить, впишите chat_id: ["123456789", "987654321"]
ALLOWED_CHAT_IDS = []

# Максимум пользователей и мониторингов на одного человека.
MAX_USERS = 100
MAX_MONITORS = 5

# Как часто проверять av.by (секунды). Не ставьте меньше 180.
CHECK_INTERVAL = 300

# Сколько страниц свежих объявлений смотреть за проверку (на странице ~25 штук).
PAGES = 3

# Объявления старше этого срока (в часах) не присылаются. Защита от «поднятых» старых.
MAX_AGE_HOURS = 24

# ================================================

LIST_URL = "https://cars.av.by/filter"
USERS_FILE = "avby_users.json"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
MAX_SEEN = 1500
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

HELP = """Я слежу за новыми объявлениями об авто на av.by и присылаю их с фото.

Как это работает:
1. Нажмите «Добавить мониторинг».
2. Шаг за шагом задайте: марку и модель, год, цену в USD, пробег, коробку, топливо, город, слова в описании и минус-слова. Любой шаг можно пропустить.
3. Я пришлю только новые объявления, которые появятся после настройки.

В «Мои мониторинги» их можно ставить на паузу и удалять."""


# ---------- Хранилище ----------

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return default


users = load_json(USERS_FILE, {})  # chat_id (строка) -> данные пользователя


def save_users():
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)


def get_user(chat_id):
    """Данные пользователя; для нового создаёт запись. None - если мест нет."""
    key = str(chat_id)
    if key not in users:
        if len(users) >= MAX_USERS:
            return None
        users[key] = {"monitors": [], "state": None, "next_id": 1}
    return users[key]


def is_allowed(chat_id):
    return not ALLOWED_CHAT_IDS or str(chat_id) in [str(c) for c in ALLOWED_CHAT_IDS]


# ---------- av.by: загрузка и разбор ----------

def find_adverts(node):
    """Ищет в данных страницы список объявлений (ключ 'adverts')."""
    if isinstance(node, dict):
        v = node.get("adverts")
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v
        for x in node.values():
            found = find_adverts(x)
            if found:
                return found
    elif isinstance(node, list):
        for x in node:
            found = find_adverts(x)
            if found:
                return found
    return None


try:  # необязательно: запросы, неотличимые от настоящего Chrome (помогает против блокировок)
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None


def http_get(url, **kwargs):
    if cffi_requests:
        return cffi_requests.get(url, impersonate="chrome", **kwargs)
    return requests.get(url, **kwargs)


def fetch_page(page):
    params = {"sort": 4}  # 4 - сортировка «новые»
    if page > 1:
        params["page"] = page
    r = http_get(LIST_URL, params=params, headers=HEADERS, timeout=25)
    if r.status_code in (403, 429, 468, 503):
        raise RuntimeError(f"av.by не отдал страницу (код {r.status_code}): "
                           "возможно, защита от ботов или блокировка по IP")
    r.raise_for_status()
    match = NEXT_DATA_RE.search(r.text)
    if not match:
        raise RuntimeError("в ответе av.by нет блока данных __NEXT_DATA__ "
                           "(структура сайта могла измениться)")
    adverts = find_adverts(json.loads(match.group(1)))
    if not adverts:
        raise RuntimeError("не нашёл список объявлений в данных av.by "
                           "(структура сайта могла измениться)")
    return adverts


def prop(ad, *names):
    for p in ad.get("properties") or []:
        if isinstance(p, dict) and p.get("name") in names:
            return p.get("value")
    return None


def to_int(v):
    try:
        return int(float(str(v).replace(" ", "").replace("\xa0", "")))
    except (TypeError, ValueError):
        return None


def money(ad, cur):
    price = ad.get("price")
    if isinstance(price, dict) and isinstance(price.get(cur), dict):
        return to_int(price[cur].get("amount"))
    return None


def photo_url(ad):
    for ph in ad.get("photos") or []:
        if not isinstance(ph, dict):
            continue
        for size in ("big", "medium", "small"):
            v = ph.get(size)
            if isinstance(v, dict) and v.get("url"):
                return v["url"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        if ph.get("url"):
            return ph["url"]
    return None


def age_hours(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


def normalize(ad):
    """Приводит объявление av.by к простому виду. None - если нет id."""
    ad_id = ad.get("id")
    if ad_id is None:
        return None
    url = ad.get("publicUrl") or f"https://cars.av.by/{ad_id}"
    brand = str(prop(ad, "brand") or "")
    model = str(prop(ad, "model") or "")
    gen = str(prop(ad, "generation") or "")
    year = to_int(prop(ad, "year") or ad.get("year"))

    slug = ""
    m = re.search(r"av\.by/([^/\s]+)/([^/\s]+)/\d+", url)
    if m:
        slug = f"{m.group(1)} {m.group(2)}".replace("-", " ")

    title = " ".join(x for x in (brand, model, gen) if x) or str(ad.get("title") or "Объявление")
    return {
        "id": str(ad_id),
        "url": url,
        "title": title,
        "hay": f"{brand} {model} {gen} {slug} {ad.get('title', '')}".lower(),
        "desc": str(ad.get("description") or "").lower(),
        "year": year,
        "mileage": to_int(prop(ad, "mileage_km")),
        "gear": str(prop(ad, "transmission_type") or "").lower(),
        "fuel": str(prop(ad, "engine_type") or "").lower(),
        "city": str(ad.get("shortLocationName") or ad.get("locationName") or ""),
        "usd": money(ad, "usd"),
        "byn": money(ad, "byn"),
        "photo": photo_url(ad),
        "age_h": age_hours(ad.get("publishedAt")),
    }


def fetch_latest():
    """Свежие объявления av.by (несколько страниц), без дублей."""
    raw = fetch_page(1)
    for p in range(2, PAGES + 1):
        try:
            time.sleep(1)
            raw = raw + fetch_page(p)
        except Exception as e:
            print(f"Страница {p} пропущена:", e)
            break
    ads = {}
    for a in raw:
        n = normalize(a)
        if n:
            ads.setdefault(n["id"], n)
    return list(ads.values())


_cache = {"t": 0.0, "ads": []}


def latest_ads(max_age=60):
    """Объявления из кэша; обновляет, если кэш старше max_age секунд."""
    if time.time() - _cache["t"] > max_age:
        _cache["ads"] = fetch_latest()
        _cache["t"] = time.time()
    return _cache["ads"]


# ---------- Фильтры мониторинга ----------

FUELS = {"petrol": "Бензин", "diesel": "Дизель", "gas": "Газ/бензин", "hybrid": "Гибрид", "electro": "Электро"}
GEARS = {"mech": "Механика", "auto": "Автомат"}


def fuel_ok(code, fuel):
    if code == "petrol":
        return "бензин" in fuel and not any(x in fuel for x in ("пропан", "метан", "гибрид"))
    if code == "diesel":
        return "дизел" in fuel and "гибрид" not in fuel
    if code == "gas":
        return any(x in fuel for x in ("пропан", "метан", "газ"))
    if code == "hybrid":
        return "гибрид" in fuel
    if code == "electro":
        return "электро" in fuel
    return True


def in_range(value, lo, hi):
    """Если значение объявления неизвестно, не отсеиваем его."""
    if value is None:
        return True
    return (lo is None or value >= lo) and (hi is None or value <= hi)


def matches(ad, m):
    if m["brands"] and not any(b in ad["hay"] for b in m["brands"]):
        return False
    if m["models"] and not any(x in ad["hay"] for x in m["models"]):
        return False
    if not in_range(ad["year"], m["year_min"], m["year_max"]):
        return False
    if not in_range(ad["usd"], m["price_min"], m["price_max"]):
        return False
    if not in_range(ad["mileage"], None, m["mileage_max"]):
        return False
    if m["gear"] and ad["gear"] and GEAR_KEY[m["gear"]] not in ad["gear"]:
        return False
    if m["fuel"] and ad["fuel"] and not fuel_ok(m["fuel"], ad["fuel"]):
        return False
    if m["cities"] and ad["city"] and not any(c in ad["city"].lower() for c in m["cities"]):
        return False
    text = f"{ad['hay']} {ad['desc']}"
    if m["words"] and not any(w in text for w in m["words"]):
        return False
    if any(w in text for w in m["exclude"]):
        return False
    return True


GEAR_KEY = {"mech": "механ", "auto": "автомат"}


# ---------- Telegram ----------

def tg(method, _quiet=False, **data):
    for k, v in data.items():
        if isinstance(v, (dict, list)):
            data[k] = json.dumps(v, ensure_ascii=False)
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    try:
        result = requests.post(url, data=data, timeout=40).json()
    except Exception as e:
        if not _quiet:
            print("Telegram недоступен:", e)
        return {"ok": False}
    if not result.get("ok") and not _quiet:
        print("Telegram ошибка:", result.get("description"))
    return result


def kb(*rows):
    """Клавиатура: каждая строка - список пар (текст кнопки, callback_data)."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


CANCEL = [("✖ Отмена", "cancel")]
SKIP_ROW = [("⏭ Пропустить", "skip")]
MENU_KB = kb(
    [("➕ Добавить мониторинг", "add")],
    [("📋 Мои мониторинги", "list")],
    [("❓ Помощь", "help")],
)


def send(chat_id, text, markup=None):
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if markup:
        data["reply_markup"] = markup
    return tg("sendMessage", **data)


def fmt_num(n):
    return f"{n:,}".replace(",", " ")


def send_ad(chat_id, ad):
    price = f"{fmt_num(ad['usd'])} USD" if ad["usd"] is not None else "цена не указана"
    if ad["byn"]:
        price += f" (≈ {fmt_num(ad['byn'])} BYN)"
    specs = " · ".join(x for x in (
        str(ad["year"]) if ad["year"] else "",
        f"{fmt_num(ad['mileage'])} км" if ad["mileage"] is not None else "",
        ad["gear"], ad["fuel"],
    ) if x)
    lines = [ad["title"][:200], f"💰 {price}"]
    if specs:
        lines.append(specs)
    if ad["city"]:
        lines.append(f"📍 {ad['city']}")
    lines.append(ad["url"])
    caption = "\n".join(lines)

    if ad["photo"] and tg("sendPhoto", _quiet=True, chat_id=chat_id, photo=ad["photo"],
                          caption=caption).get("ok"):
        time.sleep(0.4)
        return
    send(chat_id, caption)
    time.sleep(0.4)


def get_updates(offset):
    data = {"timeout": 25}
    if offset is not None:
        data["offset"] = offset
    return tg("getUpdates", **data).get("result", [])


# ---------- Описание мониторингов ----------

def range_text(lo, hi, unit=""):
    if lo is None and hi is None:
        return "любой"
    return ((f"от {fmt_num(lo)} " if lo is not None else "") +
            (f"до {fmt_num(hi)} " if hi is not None else "") + unit).strip()


def describe(m):
    return (
        f"🚗 {' | '.join(m['brands']) or 'любая марка'}"
        f"{' / ' + ' | '.join(m['models']) if m['models'] else ''}\n"
        f"📅 Год: {range_text(m['year_min'], m['year_max'])}\n"
        f"💰 Цена: {range_text(m['price_min'], m['price_max'], 'USD')}\n"
        f"🛣 Пробег: {range_text(None, m['mileage_max'], 'км')}\n"
        f"⚙️ Коробка: {GEARS.get(m['gear'], 'любая')} · Топливо: {FUELS.get(m['fuel'], 'любое')}\n"
        f"📍 Город: {', '.join(m['cities']) or 'вся Беларусь'}\n"
        f"📝 Слова в описании (любое): {', '.join(m['words']) or 'не заданы'}\n"
        f"🚫 Минус-слова: {', '.join(m['exclude']) or 'нет'}\n"
        f"{'⏸ На паузе' if m['paused'] else '✅ Работает'}"
    )


def show_list(chat_id, u, message_id=None):
    ms = u["monitors"]
    if not ms:
        text, markup = "У вас пока нет мониторингов.", MENU_KB
    else:
        text = "\n\n".join(f"{i}. {describe(m)}" for i, m in enumerate(ms, 1))
        rows = []
        for i, m in enumerate(ms, 1):
            rows.append([
                (f"{'▶️ Включить' if m['paused'] else '⏸ Пауза'} {i}", f"pause:{m['id']}"),
                (f"🗑 Удалить {i}", f"del:{m['id']}"),
            ])
        rows.append([("➕ Добавить", "add"), ("🏠 Меню", "menu")])
        markup = kb(*rows)
    if message_id:
        tg("editMessageText", _quiet=True, chat_id=chat_id, message_id=message_id, text=text,
           reply_markup=markup, disable_web_page_preview="true")
    else:
        send(chat_id, text, markup)


# ---------- Мастер добавления мониторинга ----------

STEPS = ["brand", "model", "year", "price", "mileage", "gear", "fuel", "city", "words", "exclude"]


def prompt(chat_id, step):
    if step == "brand":
        send(chat_id, "Марка авто. Введи название (лучше латиницей), можно несколько через |\n\n"
                      "Примеры:\n• Audi\n• Audi | BMW | Volkswagen",
             kb([("Любая марка", "skip")], CANCEL))
    elif step == "model":
        send(chat_id, "Модель. Можно несколько через |\n\nПримеры:\n• A6\n• A6 | A4 | Passat",
             kb([("Любая модель", "skip")], CANCEL))
    elif step == "year":
        send(chat_id, "Год выпуска. Введи диапазон: 2010-2018\n"
                      "или «от 2015», «до 2012».", kb(SKIP_ROW, CANCEL))
    elif step == "price":
        send(chat_id, "Цена в USD. Введи диапазон: 5000-10000\n"
                      "или «от 3000», «до 8000».", kb(SKIP_ROW, CANCEL))
    elif step == "mileage":
        send(chat_id, "Максимальный пробег в км, например 200000.", kb(SKIP_ROW, CANCEL))
    elif step == "gear":
        send(chat_id, "Коробка передач:",
             kb([("Механика", "gear:mech"), ("Автомат", "gear:auto")], [("Любая", "skip")], CANCEL))
    elif step == "fuel":
        send(chat_id, "Топливо:",
             kb([("Бензин", "fuel:petrol"), ("Дизель", "fuel:diesel")],
                [("Газ/бензин", "fuel:gas"), ("Гибрид", "fuel:hybrid")],
                [("Электро", "fuel:electro")], [("Любое", "skip")], CANCEL))
    elif step == "city":
        send(chat_id, "Где искать?",
             kb([("Вся Беларусь", "city:all")], [("Минск", "city:minsk")],
                [("Другой город (ввести)", "city:other")], CANCEL))
    elif step == "city_text":
        send(chat_id, "Введи город или несколько через запятую, например: Гомель, Брест", kb(CANCEL))
    elif step == "words":
        send(chat_id, "Слова в заголовке или описании (по желанию).\n"
                      "Введи несколько через запятую или |. Объявление подойдёт, "
                      "если в нём есть хотя бы одно из слов.\n"
                      "Например: один владелец, не битая, гаражное хранение", kb(SKIP_ROW, CANCEL))
    elif step == "exclude":
        send(chat_id, "Минус-слова: объявления с этими словами я пропущу.\n"
                      "Введи через запятую или | (например: битый, на запчасти).", kb(SKIP_ROW, CANCEL))


def start_add(chat_id, u):
    if len(u["monitors"]) >= MAX_MONITORS:
        send(chat_id, f"Можно не больше {MAX_MONITORS} мониторингов. "
                      "Удалите ненужный в разделе «Мои мониторинги».", MENU_KB)
        return
    u["state"] = {"step": "brand", "draft": {}}
    prompt(chat_id, "brand")


def advance(chat_id, u):
    st = u["state"]
    base = "city" if st["step"] == "city_text" else st["step"]
    i = STEPS.index(base) + 1
    if i >= len(STEPS):
        finish_add(chat_id, u)
    else:
        st["step"] = STEPS[i]
        prompt(chat_id, STEPS[i])


def finish_add(chat_id, u):
    d = u["state"]["draft"]
    m = {
        "id": u["next_id"],
        "brands": d.get("brands", []), "models": d.get("models", []),
        "year_min": d.get("year_min"), "year_max": d.get("year_max"),
        "price_min": d.get("price_min"), "price_max": d.get("price_max"),
        "mileage_max": d.get("mileage_max"),
        "gear": d.get("gear", ""), "fuel": d.get("fuel", ""),
        "cities": d.get("cities", []),
        "words": d.get("words", []), "exclude": d.get("exclude", []),
        "paused": False,
        "seen": [],
        "reset": True,  # первая проверка только запоминает текущие объявления
    }
    u["next_id"] += 1
    u["monitors"].append(m)
    u["state"] = None
    send(chat_id, "✅ Мониторинг создан!\n\n" + describe(m) +
         "\n\nПрисылаю только новые объявления.", MENU_KB)
    try:
        check_monitor(chat_id, m, latest_ads())
    except Exception as e:
        print(f"Ошибка первой проверки [{chat_id}]:", e)


def split_words(text):
    return [w.strip().lower() for w in re.split(r"[|,]", text) if w.strip()][:10]


def parse_range(text, single="exact"):
    """'2010-2018' -> (2010, 2018); 'от 2015' -> (2015, None); 'до 8000' -> (None, 8000)."""
    t = text.lower().replace(" ", "").replace("\xa0", "")
    nums = [int(x) for x in re.findall(r"\d+", t)]
    if not nums:
        return None
    if len(nums) == 1 and t.startswith("от"):
        return nums[0], None
    if len(nums) == 1 and t.startswith("до"):
        return None, nums[0]
    if len(nums) >= 2:
        lo, hi = sorted(nums[:2])
        return lo, hi
    return (nums[0], nums[0]) if single == "exact" else (None, nums[0])


def handle_text(chat_id, u, text):
    st = u["state"]
    if not st:
        send(chat_id, "Выберите действие:", MENU_KB)
        return
    step, d = st["step"], st["draft"]

    if step in ("brand", "model", "words", "exclude", "city_text"):
        words = split_words(text)
        if not words:
            send(chat_id, "Не понял. Введи текст или нажми кнопку.", kb(SKIP_ROW, CANCEL))
            return
        key = {"brand": "brands", "model": "models", "words": "words",
               "exclude": "exclude", "city_text": "cities"}[step]
        d[key] = words
        advance(chat_id, u)
    elif step in ("year", "price", "mileage"):
        rng = parse_range(text, "exact" if step == "year" else "max")
        if rng is None:
            example = {"year": "2010-2018", "price": "5000-10000", "mileage": "200000"}[step]
            send(chat_id, f"Не понял. Пример: {example}", kb(SKIP_ROW, CANCEL))
            return
        if step == "mileage":
            d["mileage_max"] = rng[1] if rng[1] is not None else rng[0]
        else:
            d[f"{step}_min"], d[f"{step}_max"] = rng
        advance(chat_id, u)
    else:
        send(chat_id, "Выбери вариант кнопкой выше или нажми «Отмена».")


def handle_callback(chat_id, message_id, u, data):
    st = u["state"]

    if data == "menu":
        u["state"] = None
        send(chat_id, "Главное меню:", MENU_KB)
    elif data == "help":
        send(chat_id, HELP, MENU_KB)
    elif data == "add":
        start_add(chat_id, u)
    elif data == "list":
        u["state"] = None
        show_list(chat_id, u)
    elif data == "cancel":
        u["state"] = None
        send(chat_id, "Отменено.", MENU_KB)
    elif data == "skip" and st and st["step"] in STEPS:
        advance(chat_id, u)
    elif data.startswith("gear:") and st and st["step"] == "gear":
        if data[5:] in GEARS:
            st["draft"]["gear"] = data[5:]
            advance(chat_id, u)
    elif data.startswith("fuel:") and st and st["step"] == "fuel":
        if data[5:] in FUELS:
            st["draft"]["fuel"] = data[5:]
            advance(chat_id, u)
    elif data.startswith("city:") and st and st["step"] == "city":
        choice = data[5:]
        if choice == "all":
            advance(chat_id, u)
        elif choice == "minsk":
            st["draft"]["cities"] = ["минск"]
            advance(chat_id, u)
        elif choice == "other":
            st["step"] = "city_text"
            prompt(chat_id, "city_text")
    elif data.startswith(("pause:", "del:")):
        action, _, raw_id = data.partition(":")
        mon = next((m for m in u["monitors"] if str(m["id"]) == raw_id), None)
        if mon:
            if action == "pause":
                mon["paused"] = not mon["paused"]
                if not mon["paused"]:
                    mon["reset"] = True  # объявления за время паузы не присылаем
            else:
                u["monitors"].remove(mon)
        show_list(chat_id, u, message_id)


def process_update(upd):
    cb = upd.get("callback_query")
    if cb:
        tg("answerCallbackQuery", _quiet=True, callback_query_id=cb["id"])
        message = cb.get("message") or {}
        chat = message.get("chat") or {}
        chat_id, message_id, text = chat.get("id"), message.get("message_id"), cb.get("data", "")
        is_callback = True
    else:
        message = upd.get("message") or {}
        chat = message.get("chat") or {}
        chat_id, message_id, text = chat.get("id"), None, message.get("text", "")
        is_callback = False

    if chat_id is None or chat.get("type") != "private" or not text:
        return
    if not is_allowed(chat_id):
        send(chat_id, "Этот бот приватный.")
        return
    u = get_user(chat_id)
    if u is None:
        send(chat_id, "Бот сейчас занят: достигнут лимит пользователей.")
        return

    if is_callback:
        handle_callback(chat_id, message_id, u, text)
    elif text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/menu"):
            u["state"] = None
            send(chat_id, "Привет! Я слежу за новыми объявлениями об авто на av.by "
                          "и присылаю их с фото.", MENU_KB)
        elif cmd == "/add":
            start_add(chat_id, u)
        elif cmd == "/list":
            show_list(chat_id, u)
        elif cmd == "/cancel":
            u["state"] = None
            send(chat_id, "Отменено.", MENU_KB)
        else:
            send(chat_id, HELP, MENU_KB)
    else:
        handle_text(chat_id, u, text)


# ---------- Проверка av.by ----------

def check_monitor(chat_id, m, ads):
    """Ищет новые объявления для одного мониторинга."""
    if m["paused"]:
        return
    seen = m["seen"]
    seen_set = set(seen)
    silent = m["reset"]
    for ad in reversed(ads):  # старые первыми
        if ad["id"] in seen_set:
            continue
        seen.append(ad["id"])
        seen_set.add(ad["id"])
        if silent:
            continue
        if ad["age_h"] is not None and ad["age_h"] > MAX_AGE_HOURS:
            continue
        if matches(ad, m):
            send_ad(chat_id, ad)
            print(f"Отправлено [{chat_id}]:", ad["title"])
    m["seen"] = seen[-MAX_SEEN:]
    m["reset"] = False


def check_all():
    if not any(u["monitors"] for u in users.values()):
        return
    try:
        ads = latest_ads(max_age=0)  # один запрос к av.by на всех пользователей
    except Exception as e:
        print("Ошибка av.by:", e)
        return
    for chat_id, u in list(users.items()):
        for m in list(u["monitors"]):
            try:
                check_monitor(chat_id, m, ads)
            except Exception as e:
                print(f"Ошибка проверки [{chat_id}]:", e)
    save_users()


# ---------- Запуск ----------

def self_check():
    """py avby_watcher.py check - показывает, читает ли бот данные av.by."""
    print("Запрашиваю av.by ...")
    try:
        ads = fetch_latest()
    except Exception as e:
        print("ОШИБКА:", e)
        return
    print(f"Объявлений получено: {len(ads)}")
    for ad in ads[:3]:
        print("-" * 40)
        for k in ("title", "year", "usd", "mileage", "gear", "fuel", "city", "photo", "url", "age_h"):
            print(f"{k}: {ad[k]}")
    print("\nЕсли у многих объявлений пустые поля (None / пусто), пришлите этот вывод разработчику.")


def main():
    offset = None
    next_check = 0
    print(f"Запущено. Пользователей: {len(users)}. Бот ждёт сообщений.")

    while True:
        try:
            for upd in get_updates(offset):
                offset = upd["update_id"] + 1
                try:
                    process_update(upd)
                except Exception as e:
                    print("Ошибка обработки сообщения:", e)
                save_users()
        except Exception as e:
            print("Ошибка Telegram:", e)
            time.sleep(5)

        if time.time() >= next_check:
            next_check = time.time() + CHECK_INTERVAL
            check_all()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        self_check()
    else:
        main()
