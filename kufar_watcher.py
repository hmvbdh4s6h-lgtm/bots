"""
Kufar watcher: Telegram-бот с кнопками для мониторинга объявлений на Куфаре.

Каждый пользователь может создать несколько мониторингов:
ключевые слова -> регион -> цена от/до -> минус-слова.
Новые объявления приходят с фото.

Запуск:  py kufar_watcher.py
"""

import copy
import json
import os
import re
import time

import requests

# ================== НАСТРОЙКИ ==================

# Токен бота от @BotFather.
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or "ВСТАВЬТЕ_ТОКЕН"

# Кому разрешено пользоваться ботом. Пустой список - всем.
# Чтобы ограничить, впишите chat_id: ["123456789", "987654321"]
ALLOWED_CHAT_IDS = []

# Максимум пользователей и мониторингов на одного человека.
MAX_USERS = 100
MAX_MONITORS = 5

# Как часто проверять Куфар (секунды). Не ставьте меньше 300.
CHECK_INTERVAL = 600

# ================================================

API_URL = "https://api.kufar.by/search-api/v2/search/rendered-paginated"
USERS_FILE = "users.json"
HEADERS = {"User-Agent": "Mozilla/5.0"}
MAX_SEEN = 1000  # сколько id просмотренных объявлений помнить на один мониторинг

# Код региона в API Куфара.
REGIONS = [
    ("all", "Вся Беларусь"),
    ("7", "Минск"),
    ("5", "Минская область"),
    ("1", "Брестская область"),
    ("2", "Витебская область"),
    ("3", "Гомельская область"),
    ("4", "Гродненская область"),
    ("6", "Могилёвская область"),
]
REGION_NAMES = dict(REGIONS)

HELP = """Я слежу за новыми объявлениями на Куфаре и присылаю их с фото.

Как это работает:
1. Нажмите «Добавить мониторинг».
2. Введите ключевое слово или несколько через | (например: iPhone 15 | айфон 15).
3. Выберите регион, задайте цену от/до, слова для поиска в описании и минус-слова (всё, кроме региона, можно пропустить).

Дальше я пришлю только новые объявления, которые появятся после настройки.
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


# ---------- Куфар ----------

def fetch_ads(query, region):
    params = {"query": query, "sort": "lst.d", "size": 30, "lang": "ru"}
    if region and region != "all":
        params["rgn"] = region
    r = requests.get(API_URL, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json().get("ads", [])


def get_description(ad):
    return ad.get("body") or ad.get("body_short") or ad.get("description") or ""


def ad_price(ad):
    price = ad.get("price_byn")
    return int(price) // 100 if price and str(price).isdigit() else None


def passes(ad, m):
    """Проверка объявления по минус-словам и цене мониторинга."""
    text = f"{ad.get('subject', '')} {get_description(ad)}".lower()
    if any(w in text for w in m["exclude"]):
        return False
    words = m.get("words") or []
    if words and not any(w in text for w in words):
        return False  # нужно хотя бы одно из слов в заголовке или описании
    price = ad_price(ad)
    if price is not None:
        if m["min_price"] is not None and price < m["min_price"]:
            return False
        if m["max_price"] is not None and price > m["max_price"]:
            return False
    return True


# ---------- Фото объявления ----------

def _first_image(ad):
    for im in ad.get("images") or []:
        if isinstance(im, dict) and im.get("path"):
            return im["path"], bool(im.get("yams_storage"))
    return None


def _photo_rms_thumb(ad):
    img = _first_image(ad)
    return f"https://rms.kufar.by/v1/list_thumbs_2x/{img[0]}" if img else None


def _photo_yams(ad):
    img = _first_image(ad)
    if img and img[1]:
        return f"https://yams.kufar.by/api/v1/kufar-ads/images/{img[0]}?rule=gallery"
    return None


def _photo_rms_gallery(ad):
    img = _first_image(ad)
    return f"https://rms.kufar.by/v1/gallery/{img[0]}" if img else None


# Варианты адреса фото. Какой сработал - переносится в начало списка.
PHOTO_BUILDERS = [_photo_rms_thumb, _photo_yams, _photo_rms_gallery]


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


def send_ad(chat_id, ad):
    price = ad_price(ad)
    price_text = f"{price} BYN" if price is not None else "цена не указана"
    caption = f"{str(ad.get('subject', 'Без названия'))[:200]}\n💰 {price_text}\n🔗 {ad.get('ad_link', '')}"

    for builder in list(PHOTO_BUILDERS):
        url = builder(ad)
        if not url:
            continue
        if tg("sendPhoto", _quiet=True, chat_id=chat_id, photo=url, caption=caption).get("ok"):
            PHOTO_BUILDERS.remove(builder)
            PHOTO_BUILDERS.insert(0, builder)
            time.sleep(0.4)
            return
    if ad.get("images"):
        print("Фото не удалось отправить. Поле images:", ad.get("images"))
    send(chat_id, caption)
    time.sleep(0.4)


def get_updates(offset):
    data = {"timeout": 25}
    if offset is not None:
        data["offset"] = offset
    return tg("getUpdates", **data).get("result", [])


# ---------- Описание и экраны ----------

def describe(m):
    lo, hi = m["min_price"], m["max_price"]
    if lo is None and hi is None:
        price = "любая"
    else:
        price = (f"от {lo} " if lo is not None else "") + (f"до {hi} " if hi is not None else "") + "BYN"
    return (
        f"🔎 {' | '.join(m['keys'])}\n"
        f"📍 {REGION_NAMES.get(m['region'], '?')}\n"
        f"💰 Цена: {price.strip()}\n"
        f"📝 Слова в описании (любое): {', '.join(m.get('words') or []) or 'не заданы'}\n"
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

def start_add(chat_id, u):
    if len(u["monitors"]) >= MAX_MONITORS:
        send(chat_id, f"Можно не больше {MAX_MONITORS} мониторингов. "
                      "Удалите ненужный в разделе «Мои мониторинги».", MENU_KB)
        return
    u["state"] = {"step": "keys", "draft": {}}
    send(chat_id, "Введи ключевое слово или несколько через |\n\nПримеры:\n"
                  "• iPhone 15\n• iPhone 15 | айфон 15\n• RX 580 | GTX 1060", kb(CANCEL))


def ask_region(chat_id, u):
    keys = " | ".join(u["state"]["draft"]["keys"])
    rows = [[(name, f"rg:{code}")] for code, name in REGIONS] + [CANCEL]
    send(chat_id, f"Ключи: {keys}\n\nВыбери регион или город:", kb(*rows))


def ask_min(chat_id):
    send(chat_id, "Минимальная цена в BYN? Введи число или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))


def ask_max(chat_id):
    send(chat_id, "Максимальная цена в BYN? Введи число или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))


def ask_words(chat_id):
    send(chat_id, "Слова в заголовке или описании (по желанию).\n"
                  "Введи несколько через запятую или |. Объявление подойдёт, "
                  "если в нём есть хотя бы одно из слов.\n"
                  "Например: 256gb, 512gb, идеальное\n"
                  "Или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))


def ask_exclude(chat_id):
    send(chat_id, "Минус-слова: объявления с этими словами я пропущу.\n"
                  "Введи через запятую или | (например: чехол, запчасти) "
                  "или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))


def parse_number(text):
    text = text.replace(" ", "")
    return int(text) if text.isdigit() else None


def finish_add(chat_id, u):
    d = u["state"]["draft"]
    m = {
        "id": u["next_id"],
        "keys": d["keys"],
        "region": d.get("region", "all"),
        "min_price": d.get("min_price"),
        "max_price": d.get("max_price"),
        "words": d.get("words", []),
        "exclude": d.get("exclude", []),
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
        check_monitor(chat_id, m, {})
    except Exception as e:
        print(f"Ошибка первой проверки [{chat_id}]:", e)


def handle_text(chat_id, u, text):
    st = u["state"]
    if not st:
        send(chat_id, "Выберите действие:", MENU_KB)
        return
    step, d = st["step"], st["draft"]

    if step == "keys":
        keys = [k.strip().lower() for k in text.split("|") if k.strip()][:5]
        if not keys:
            send(chat_id, "Не понял. Введи слово, например: iPhone 15", kb(CANCEL))
            return
        d["keys"] = keys
        st["step"] = "region"
        ask_region(chat_id, u)
    elif step == "region":
        send(chat_id, "Выбери регион кнопкой выше или нажми «Отмена».")
    elif step == "min":
        n = parse_number(text)
        if n is None:
            send(chat_id, "Нужно число, например 500. Или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))
            return
        d["min_price"] = n or None
        st["step"] = "max"
        ask_max(chat_id)
    elif step == "max":
        n = parse_number(text)
        if n is None:
            send(chat_id, "Нужно число, например 1500. Или нажми «Пропустить».", kb(SKIP_ROW, CANCEL))
            return
        if n and d.get("min_price") and n < d["min_price"]:
            send(chat_id, f"Максимум не может быть меньше минимума ({d['min_price']}).", kb(SKIP_ROW, CANCEL))
            return
        d["max_price"] = n or None
        st["step"] = "words"
        ask_words(chat_id)
    elif step == "words":
        d["words"] = [w.strip().lower() for w in re.split(r"[|,]", text) if w.strip()]
        st["step"] = "exclude"
        ask_exclude(chat_id)
    elif step == "exclude":
        d["exclude"] = [w.strip().lower() for w in re.split(r"[|,]", text) if w.strip()]
        finish_add(chat_id, u)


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
    elif data.startswith("rg:") and st and st["step"] == "region":
        code = data[3:]
        if code in REGION_NAMES:
            st["draft"]["region"] = code
            st["step"] = "min"
            ask_min(chat_id)
    elif data == "skip" and st:
        if st["step"] == "min":
            st["draft"]["min_price"] = None
            st["step"] = "max"
            ask_max(chat_id)
        elif st["step"] == "max":
            st["draft"]["max_price"] = None
            st["step"] = "words"
            ask_words(chat_id)
        elif st["step"] == "words":
            st["draft"]["words"] = []
            st["step"] = "exclude"
            ask_exclude(chat_id)
        elif st["step"] == "exclude":
            st["draft"]["exclude"] = []
            finish_add(chat_id, u)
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
            send(chat_id, "Привет! Я слежу за новыми объявлениями на Куфаре и присылаю их с фото.",
                 MENU_KB)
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


# ---------- Проверка Куфара ----------

def check_monitor(chat_id, m, cache):
    """Ищет новые объявления для одного мониторинга."""
    if m["paused"]:
        return
    ads = {}
    for key in m["keys"]:
        ck = (key, m["region"])
        if ck not in cache:
            cache[ck] = fetch_ads(key, m["region"])
            time.sleep(1)  # не частим с запросами к Куфару
        for ad in cache[ck]:
            ads.setdefault(str(ad.get("ad_id")), ad)

    seen = m["seen"]
    seen_set = set(seen)
    silent = m["reset"]
    for ad_id, ad in reversed(list(ads.items())):  # старые первыми
        if ad_id in seen_set:
            continue
        seen.append(ad_id)
        seen_set.add(ad_id)
        if not silent and passes(ad, m):
            send_ad(chat_id, ad)
            print(f"Отправлено [{chat_id}]:", ad.get("subject"))
    m["seen"] = seen[-MAX_SEEN:]
    m["reset"] = False


def check_all():
    cache = {}  # одинаковые поиски разных людей запрашиваем один раз
    for chat_id, u in list(users.items()):
        for m in list(u["monitors"]):
            try:
                check_monitor(chat_id, m, cache)
            except Exception as e:
                print(f"Ошибка проверки [{chat_id}]:", e)
    save_users()


# ---------- Основной цикл ----------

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
    main()
