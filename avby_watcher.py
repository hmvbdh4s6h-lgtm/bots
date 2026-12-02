"""
av.by watcher: Telegram-бот для мониторинга новых объявлений об авто на av.by.

У каждого пользователя несколько мониторингов: марка/модель -> год -> цена (USD) ->
пробег -> коробка -> топливо -> город -> слова в описании -> минус-слова.
Новые объявления приходят с фото, есть уведомления о снижении цены, пометка
«ниже рынка», тихие часы и редактирование мониторингов.

Запуск:            py avby_watcher.py
Проверка av.by:    py avby_watcher.py check
"""

import html
import json
import os
import re
import shutil
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# ================== НАСТРОЙКИ САЙТА ==================

SITE_NAME = "av.by"
USERS_FILE = "avby_users.json"
CHECK_INTERVAL = 300      # как часто проверять av.by (секунды), не меньше 180
MARKET_MIN_SAMPLE = 5     # сколько похожих объявлений нужно, чтобы считать «среднюю цену»

# Сколько страниц свежих объявлений смотреть за проверку (на странице ~25 штук).
PAGES = 3
# Объявления старше этого срока (в часах) не присылаются. Защита от «поднятых» старых.
MAX_AGE_HOURS = 24

LIST_URL = "https://cars.av.by/filter"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

WELCOME = "Привет! Я слежу за новыми объявлениями об авто на av.by и присылаю их с фото."

HELP = """Я слежу за новыми объявлениями об авто на av.by и присылаю их с фото.

Как это работает:
1. Нажмите «Добавить мониторинг».
2. Шаг за шагом задайте: марку и модель, год, цену в USD, пробег, коробку, топливо, город, слова в описании и минус-слова. Любой шаг можно пропустить.
3. Я пришлю только новые объявления, которые появятся после настройки.

Что ещё умею:
• 📉 пишу, если цена в объявлении снизилась;
• 🔥 помечаю объявления заметно дешевле средней цены по похожим авто (это оценка по свежим объявлениям, точность приблизительная, пометка появляется не всегда);
• 🙈 кнопка «Скрыть» убирает объявление и выключает по нему уведомления о цене;
• ⚙️ «Настройки»: тихие часы (ночью не беспокоить) и уведомления о снижении цены;
• ✏️ в «Мои мониторинги» любой мониторинг можно изменить (в том числе добавить объём двигателя и слова из характеристик: кузов, привод), поставить на паузу или удалить;
• ✉️ готовый текст для сообщения продавцу."""

# ======================================================================
# ОБЩАЯ ЧАСТЬ (одинаковая в обоих ботах)
# ======================================================================

# ---------- Общие настройки ----------

# Токен бота берётся из переменной окружения (на сервере её создаёт install.sh).
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or "ВСТАВЬТЕ_ТОКЕН"

# Администраторы (chat_id через запятую в переменной ADMIN_CHAT_IDS или список здесь).
# Админ получает предупреждения о сбоях и команды /stats и /broadcast.
# Свой chat_id покажет команда /myid.
ADMIN_CHAT_IDS = [x.strip() for x in os.environ.get("ADMIN_CHAT_IDS", "").split(",") if x.strip()]

# Кому разрешено пользоваться ботом. Пустой список - всем.
ALLOWED_CHAT_IDS = [x.strip() for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip()]

MAX_USERS = 100            # максимум пользователей
MAX_MONITORS = 5           # максимум мониторингов на человека
TZ_OFFSET_HOURS = 3        # часовой пояс для тихих часов (3 = Минск/Москва)
MAX_SEEN = 1500            # сколько просмотренных объявлений помнить на мониторинг
MAX_SEND_PER_CHECK = 10    # не больше стольких сообщений на мониторинг за одну проверку
PRICE_DROP_MIN = 0.03      # снижение цены меньше 3% не считаем
MARKET_DISCOUNT = 0.85     # «ниже рынка»: цена не выше 85% от средней
HEALTH_ALERT_AFTER = 3     # после скольких неудачных проверок подряд предупредить админа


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
_last_backup = [0.0]


def save_users():
    """Безопасная запись: сначала во временный файл, раз в 10 минут - копия .bak."""
    tmp = USERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)
    if os.path.exists(USERS_FILE) and time.time() - _last_backup[0] > 600:
        shutil.copy2(USERS_FILE, USERS_FILE + ".bak")
        _last_backup[0] = time.time()
    os.replace(tmp, USERS_FILE)


def get_user(chat_id):
    """Данные пользователя; для нового создаёт запись. None - если мест нет."""
    key = str(chat_id)
    if key not in users:
        if len(users) >= MAX_USERS:
            return None
        users[key] = {"monitors": [], "state": None, "next_id": 1}
    u = users[key]
    u.setdefault("hidden", [])
    u.setdefault("price_alerts", True)
    u.setdefault("quiet", None)
    return u


def is_allowed(chat_id):
    return not ALLOWED_CHAT_IDS or str(chat_id) in ALLOWED_CHAT_IDS or str(chat_id) in ADMIN_CHAT_IDS


def is_admin(chat_id):
    return str(chat_id) in ADMIN_CHAT_IDS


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
    [("⚙️ Настройки", "settings")],
    [("✉️ Что написать продавцу", "tpl")],
    [("❓ Помощь", "help")],
)


def ad_kb(ad_id):
    return kb([("✉️ Что написать продавцу", "msg"), ("🙈 Скрыть", f"hide:{ad_id}")])


def send(chat_id, text, markup=None, parse_mode=None):
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if markup:
        data["reply_markup"] = markup
    if parse_mode:
        data["parse_mode"] = parse_mode
    return tg("sendMessage", **data)


def edit_message(chat_id, message_id, text, markup=None):
    data = {"chat_id": chat_id, "message_id": message_id, "text": text,
            "disable_web_page_preview": "true"}
    if markup:
        data["reply_markup"] = markup
    return tg("editMessageText", _quiet=True, **data)


def get_updates(offset):
    data = {"timeout": 25}
    if offset is not None:
        data["offset"] = offset
    result = tg("getUpdates", **data)
    if not result.get("ok"):
        time.sleep(3)  # не крутим цикл вхолостую, если Telegram недоступен
    return result.get("result", [])


def notify_admins(text):
    for admin in ADMIN_CHAT_IDS:
        send(admin, text)


# ---------- Вспомогательное ----------

def fmt_num(n):
    return f"{n:,}".replace(",", " ")


def split_words(text):
    return [w.strip().lower() for w in re.split(r"[|,]", text) if w.strip()][:10]


def parse_range(text, single="exact", cast=int):
    """'2010-2018' -> (2010, 2018); 'от 2015' -> (2015, None); 'до 8000' -> (None, 8000)."""
    t = text.lower().replace(" ", "").replace("\xa0", "")
    if cast is float:
        t = t.replace(",", ".")
    nums = [cast(x) for x in re.findall(r"\d+(?:\.\d+)?" if cast is float else r"\d+", t)]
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


def range_text(lo, hi, unit=""):
    if lo is None and hi is None:
        return "любой"
    return ((f"от {fmt_num(lo)} " if lo is not None else "") +
            (f"до {fmt_num(hi)} " if hi is not None else "") + unit).strip()


def local_hour():
    return (datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET_HOURS)).hour


def in_quiet(u):
    """True, если сейчас «тихие часы» пользователя."""
    q = u.get("quiet")
    if not q:
        return False
    start, end, hour = q[0], q[1], local_hour()
    if start == end:
        return False
    return start <= hour < end if start < end else (hour >= start or hour < end)


def find_monitor(u, raw_id):
    return next((m for m in u["monitors"] if str(m["id"]) == str(raw_id)), None)


# ---------- Шаблон сообщения продавцу ----------

DEFAULT_TEMPLATE = "Здравствуйте! Ещё продаёте {title}?"


def template_of(u):
    return u.get("template") or DEFAULT_TEMPLATE


def fill_template(tpl, title, price):
    return tpl.replace("{title}", title).replace("{price}", price)


def ad_info(source):
    """Название и цену берём из текста объявления, под которым нажали кнопку."""
    source = source or {}
    lines = (source.get("caption") or source.get("text") or "").split("\n")
    title = lines[0].strip() if lines and lines[0].strip() else "это"
    price = next((ln.replace("💰", "").strip() for ln in lines if ln.startswith("💰")), "")
    return title, price


def show_template(chat_id, u):
    send(chat_id,
         "✉️ Шаблон сообщения продавцу:\n\n<code>" + html.escape(template_of(u)) + "</code>\n\n"
         "Под каждым найденным объявлением есть кнопка «Что написать продавцу». Она подставит "
         "в этот текст название ({title}) и цену ({price}) объявления. Нажмите на присланный "
         "текст, чтобы скопировать его, и отправьте продавцу.",
         kb([("✏️ Изменить текст", "tpl_edit")], [("↩️ Стандартный текст", "tpl_reset")],
            [("🏠 Меню", "menu")]),
         parse_mode="HTML")


# ---------- Настройки пользователя ----------

def show_settings(chat_id, u):
    q = u.get("quiet")
    quiet = f"{q[0]:02d}:00–{q[1]:02d}:00" if q else "выключены"
    send(chat_id,
         "⚙️ Настройки\n\n"
         f"📉 Уведомления о снижении цены: {'включены' if u['price_alerts'] else 'выключены'}\n"
         f"🌙 Тихие часы (ночью не присылать): {quiet}\n"
         f"Время считается по UTC{TZ_OFFSET_HOURS:+d}.",
         kb([(f"📉 Снижение цены: {'выключить' if u['price_alerts'] else 'включить'}", "set:pd")],
            [("🌙 Задать тихие часы", "set:qh"), ("Выключить тихие", "set:qoff")],
            [("🏠 Меню", "menu")]))


# ---------- Список и редактирование мониторингов ----------

def show_list(chat_id, u, message_id=None):
    ms = u["monitors"]
    if not ms:
        text, markup = "У вас пока нет мониторингов.", MENU_KB
    else:
        text = ("\n\n".join(f"{i}. {describe(m)}" for i, m in enumerate(ms, 1)) +
                "\n\nКнопки: ⏸/▶️ пауза, ✏️ изменить, 🗑 удалить.")
        rows = []
        for i, m in enumerate(ms, 1):
            rows.append([
                (f"{'▶️' if m['paused'] else '⏸'} {i}", f"pause:{m['id']}"),
                (f"✏️ {i}", f"edit:{m['id']}"),
                (f"🗑 {i}", f"del:{m['id']}"),
            ])
        rows.append([("➕ Добавить", "add"), ("🏠 Меню", "menu")])
        markup = kb(*rows)
    if message_id:
        edit_message(chat_id, message_id, text, markup)
    else:
        send(chat_id, text, markup)


def show_edit_menu(chat_id, mon):
    rows, pair = [], []
    for step, label in EDIT_FIELDS:
        pair.append((label, f"ef:{mon['id']}:{step}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([("◀️ К списку", "list")])
    send(chat_id, "Что изменить?\n\n" + describe(mon), kb(*rows))


# ---------- Мастер добавления и редактирования ----------

def start_add(chat_id, u):
    if len(u["monitors"]) >= MAX_MONITORS:
        send(chat_id, f"Можно не больше {MAX_MONITORS} мониторингов. "
                      "Удалите ненужный в разделе «Мои мониторинги».", MENU_KB)
        return
    u["state"] = {"step": STEPS[0], "draft": {}}
    prompt(chat_id, STEPS[0])


def advance(chat_id, u):
    st = u["state"]
    if st.get("edit") is not None:
        finish_edit(chat_id, u)
        return
    i = STEPS.index(STEP_PARENT.get(st["step"], st["step"])) + 1
    if i >= len(STEPS):
        finish_add(chat_id, u)
    else:
        st["step"] = STEPS[i]
        prompt(chat_id, STEPS[i])


def first_check(chat_id, u, m):
    """Запоминает текущие объявления, чтобы потом присылать только новые."""
    try:
        check_monitor(chat_id, u, m, site_ads(m, prepare(False)), force=True)
    except Exception as e:
        print(f"Ошибка первой проверки [{chat_id}]:", e)


def finish_add(chat_id, u):
    m = new_monitor(u["state"]["draft"])
    m.update({"id": u["next_id"], "paused": False, "seen": [], "prices": {}, "reset": True})
    u["next_id"] += 1
    u["monitors"].append(m)
    u["state"] = None
    send(chat_id, "✅ Мониторинг создан!\n\n" + describe(m) +
         "\n\nПрисылаю только новые объявления.", MENU_KB)
    first_check(chat_id, u, m)


def finish_edit(chat_id, u):
    st = u["state"]
    mon = find_monitor(u, st["edit"])
    u["state"] = None
    if not mon:
        send(chat_id, "Мониторинг не найден.", MENU_KB)
        return
    mon.update(st["draft"])
    needs_reset = st["step"] in RESET_STEPS
    if needs_reset:
        mon["reset"] = True
        mon["seen"], mon["prices"] = [], {}
    send(chat_id, "✅ Изменено.\n\n" + describe(mon),
         kb([("✏️ Изменить ещё", f"edit:{mon['id']}")], [("📋 Мои мониторинги", "list")]))
    if needs_reset:
        first_check(chat_id, u, mon)


def handle_text(chat_id, u, text):
    st = u["state"]
    if not st:
        send(chat_id, "Выберите действие:", MENU_KB)
        return
    step, d = st["step"], st["draft"]

    if step == "template":
        u["template"] = text.strip()[:500]
        u["state"] = None
        show_template(chat_id, u)
        return
    if step == "quiet":
        if text.strip().lower() in ("выкл", "выключить", "нет", "off"):
            u["quiet"] = None
        else:
            match = re.fullmatch(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})", text.strip())
            if not match or int(match.group(1)) > 23 or int(match.group(2)) > 23:
                send(chat_id, "Введите часы так: 23-8 (с 23:00 до 08:00). Или «выкл».", kb(CANCEL))
                return
            u["quiet"] = [int(match.group(1)), int(match.group(2))]
        u["state"] = None
        show_settings(chat_id, u)
        return

    error = apply_text(step, d, text)
    if error:
        send(chat_id, error, kb(SKIP_ROW, CANCEL) if step in SKIPPABLE else kb(CANCEL))
        return
    advance(chat_id, u)


def handle_callback(chat_id, message_id, u, data, source=None):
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
    elif data == "settings":
        u["state"] = None
        show_settings(chat_id, u)
    elif data == "set:pd":
        u["price_alerts"] = not u["price_alerts"]
        show_settings(chat_id, u)
    elif data == "set:qoff":
        u["quiet"] = None
        show_settings(chat_id, u)
    elif data == "set:qh":
        u["state"] = {"step": "quiet", "draft": {}}
        send(chat_id, "Введите часы, когда бот не должен присылать объявления, "
                      "например: 23-8 (с 23:00 до 08:00).", kb(CANCEL))
    elif data == "tpl":
        u["state"] = None
        show_template(chat_id, u)
    elif data == "tpl_edit":
        u["state"] = {"step": "template", "draft": {}}
        send(chat_id, "Введите новый текст сообщения продавцу (до 500 символов).\n"
                      "Можно использовать {title} (название) и {price} (цена), например:\n"
                      "Здравствуйте! Ещё продаёте {title}? Возможен торг?", kb(CANCEL))
    elif data == "tpl_reset":
        u.pop("template", None)
        show_template(chat_id, u)
    elif data == "msg":
        title, price = ad_info(source)
        text = fill_template(template_of(u), title, price)
        send(chat_id, "Нажмите на текст, чтобы скопировать, и отправьте его продавцу "
                      "(ссылка на объявление в сообщении выше):\n\n<code>" + html.escape(text) + "</code>",
             kb([("✏️ Изменить шаблон", "tpl")]), parse_mode="HTML")
    elif data.startswith("hide:"):
        u["hidden"] = (u["hidden"] + [data[5:]])[-1000:]
        tg("deleteMessage", _quiet=True, chat_id=chat_id, message_id=message_id)
    elif data.startswith("edit:"):
        u["state"] = None
        mon = find_monitor(u, data[5:])
        if mon:
            show_edit_menu(chat_id, mon)
    elif data.startswith("ef:"):
        parts = data.split(":", 2)
        mon = find_monitor(u, parts[1]) if len(parts) == 3 else None
        if mon and parts[2] in dict(EDIT_FIELDS):
            u["state"] = {"step": parts[2], "draft": {}, "edit": mon["id"]}
            prompt(chat_id, parts[2])
    elif data == "skip" and st and st["step"] not in ("template", "quiet"):
        if st.get("edit") is not None:
            st["draft"].update(STEP_CLEAR.get(st["step"], {}))
        advance(chat_id, u)
    elif data.startswith(("pause:", "del:")):
        action, _, raw_id = data.partition(":")
        mon = find_monitor(u, raw_id)
        if mon:
            if action == "pause":
                mon["paused"] = not mon["paused"]
                if not mon["paused"]:
                    mon["reset"] = True  # объявления за время паузы не присылаем
            else:
                u["monitors"].remove(mon)
        show_list(chat_id, u, message_id)
    elif st:
        result = apply_choice(chat_id, st, st["draft"], data)
        if result == "next":
            advance(chat_id, u)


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
    if not is_callback and text.split()[0].split("@")[0].lower() == "/myid":
        send(chat_id, f"Ваш chat_id: {chat_id}")
        return
    if not is_allowed(chat_id):
        send(chat_id, "Этот бот приватный.")
        return
    u = get_user(chat_id)
    if u is None:
        send(chat_id, "Бот сейчас занят: достигнут лимит пользователей.")
        return

    if is_callback:
        handle_callback(chat_id, message_id, u, text, message)
        return
    if not text.startswith("/"):
        handle_text(chat_id, u, text)
        return

    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd in ("/start", "/menu"):
        u["state"] = None
        send(chat_id, WELCOME, MENU_KB)
    elif cmd == "/add":
        start_add(chat_id, u)
    elif cmd == "/list":
        show_list(chat_id, u)
    elif cmd == "/settings":
        show_settings(chat_id, u)
    elif cmd == "/cancel":
        u["state"] = None
        send(chat_id, "Отменено.", MENU_KB)
    elif cmd == "/stats" and is_admin(chat_id):
        send(chat_id, stats_text())
    elif cmd == "/broadcast" and is_admin(chat_id):
        if not arg:
            send(chat_id, "Напишите текст: /broadcast Текст сообщения для всех пользователей")
            return
        count = 0
        for target in list(users):
            if send(target, arg).get("ok"):
                count += 1
            time.sleep(0.1)
        send(chat_id, f"Отправлено пользователям: {count} из {len(users)}.")
    else:
        send(chat_id, HELP, MENU_KB)


# ---------- Проверка новых объявлений ----------

def market_notes(passing):
    """Находит объявления заметно дешевле средней цены по похожим."""
    groups = {}
    for ad in passing:
        price = price_of(ad)
        if price:
            groups.setdefault(group_key(ad), []).append(price)
    medians = {k: statistics.median(v) for k, v in groups.items() if len(v) >= MARKET_MIN_SAMPLE}
    notes = {}
    for ad in passing:
        price, med = price_of(ad), medians.get(group_key(ad))
        if price and med and price <= med * MARKET_DISCOUNT:
            notes[ad_id_of(ad)] = (f"🔥 Ниже рынка на {round((1 - price / med) * 100)}% "
                                   f"(в среднем по выдаче ≈ {money_text(int(med))})")
    return notes


def check_monitor(chat_id, u, m, ads, force=False):
    """Ищет новые объявления и снижения цены для одного мониторинга.
    force=True: проверка сразу после создания/изменения (тихие часы не мешают)."""
    if m["paused"] or (in_quiet(u) and not force):
        return
    prices = m.setdefault("prices", {})
    seen = m["seen"]
    seen_set = set(seen)
    silent = m["reset"]
    hidden = set(u.get("hidden", []))
    passing = [a for a in ads if matches(a, m)]
    notes = market_notes(passing)
    sent = extra = 0

    for ad in reversed(ads):  # старые первыми
        ad_id, price = ad_id_of(ad), price_of(ad)
        if ad_id in seen_set:
            old = prices.get(ad_id)
            if (not silent and u["price_alerts"] and price and old and ad_id not in hidden
                    and price < old * (1 - PRICE_DROP_MIN) and matches(ad, m)):
                if sent < MAX_SEND_PER_CHECK:
                    send_ad(chat_id, ad, note=f"📉 Цена снизилась: {money_text(old)} → {money_text(price)}")
                    sent += 1
                else:
                    extra += 1
            if price:
                prices[ad_id] = price
            continue
        seen.append(ad_id)
        seen_set.add(ad_id)
        if price:
            prices[ad_id] = price
        if silent or is_stale(ad) or not matches(ad, m):
            continue
        if sent < MAX_SEND_PER_CHECK:
            send_ad(chat_id, ad, note=notes.get(ad_id))
            print(f"Отправлено [{chat_id}]:", ad_id)
            sent += 1
        else:
            extra += 1

    if extra:
        send(chat_id, f"…и ещё {extra} подходящих объявлений. Остальные смотрите на сайте.")
    m["seen"] = seen[-MAX_SEEN:]
    for old_id in list(prices)[:max(0, len(prices) - MAX_SEEN)]:
        del prices[old_id]
    m["reset"] = False


_health = {"fails": 0, "alerted": False, "last_ok": None, "last_error": ""}


def record_cycle(success, error=""):
    """Следит за сбоями: после нескольких неудач подряд предупреждает админа."""
    if success:
        _health["last_ok"] = time.time()
        if _health["alerted"]:
            notify_admins(f"✅ {SITE_NAME}: доступ восстановлен, бот снова работает.")
        _health["fails"], _health["alerted"] = 0, False
        return
    _health["fails"] += 1
    _health["last_error"] = str(error)
    print(f"Сбой проверки ({_health['fails']} подряд):", error)
    if _health["fails"] >= HEALTH_ALERT_AFTER and not _health["alerted"]:
        _health["alerted"] = True
        notify_admins(f"⚠️ {SITE_NAME}: {_health['fails']} проверок подряд не удались.\n"
                      f"Последняя ошибка: {error}")


def check_all():
    jobs = [(cid, u, m) for cid, u in users.items() for m in u["monitors"] if not m["paused"]]
    if not jobs:
        return
    try:
        ctx = prepare(True)
    except Exception as e:
        record_cycle(False, e)
        return
    ok = fail = 0
    last_error = ""
    for chat_id, u, m in jobs:
        try:
            ads = site_ads(m, ctx)
        except Exception as e:
            fail, last_error = fail + 1, e
            continue
        ok += 1
        try:
            check_monitor(chat_id, u, m, ads)
        except Exception as e:
            print(f"Ошибка проверки [{chat_id}]:", e)
    save_users()
    record_cycle(ok > 0, last_error)


def stats_text():
    monitors = [m for u in users.values() for m in u["monitors"]]
    last_ok = _health["last_ok"]
    when = (datetime.fromtimestamp(last_ok, timezone(timedelta(hours=TZ_OFFSET_HOURS))).strftime("%d.%m %H:%M")
            if last_ok else "ещё не было")
    return (f"📊 {SITE_NAME}\n"
            f"Пользователей: {len(users)} из {MAX_USERS}\n"
            f"Мониторингов: {len(monitors)} (активных: {sum(1 for m in monitors if not m['paused'])})\n"
            f"Последняя успешная проверка: {when}\n"
            f"Неудачных проверок подряд: {_health['fails']}\n"
            f"Последняя ошибка: {_health['last_error'] or 'нет'}")


def main():
    offset = None
    next_check = 0
    print(f"Запущено ({SITE_NAME}). Пользователей: {len(users)}. Бот ждёт сообщений.")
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


# ======================================================================
# AV.BY
# ======================================================================

FUELS = {"petrol": "Бензин", "diesel": "Дизель", "gas": "Газ/бензин", "hybrid": "Гибрид", "electro": "Электро"}
GEARS = {"mech": "Механика", "auto": "Автомат"}
GEAR_KEY = {"mech": "механ", "auto": "автомат"}

STEPS = ["brand", "model", "year", "price", "mileage", "gear", "fuel", "city", "words", "exclude"]
STEP_PARENT = {"city_text": "city"}
SKIPPABLE = {"year", "price", "mileage", "engine", "words", "exclude", "props"}
EDIT_FIELDS = [
    ("brand", "🚗 Марка"), ("model", "Модель"),
    ("year", "📅 Год"), ("price", "💰 Цена"),
    ("mileage", "🛣 Пробег"), ("engine", "🔩 Объём двигателя"),
    ("gear", "⚙️ Коробка"), ("fuel", "⛽ Топливо"),
    ("city", "📍 Город"), ("props", "🔧 Характеристики"),
    ("words", "📝 Слова в описании"), ("exclude", "🚫 Минус-слова"),
]
RESET_STEPS = set()  # av.by фильтруется локально, перезапоминать объявления не нужно
STEP_CLEAR = {  # что сбрасывает «Пропустить» / «Любая» при редактировании
    "brand": {"brands": []}, "model": {"models": []},
    "year": {"year_min": None, "year_max": None},
    "price": {"price_min": None, "price_max": None},
    "mileage": {"mileage_max": None},
    "engine": {"engine_min": None, "engine_max": None},
    "gear": {"gear": ""}, "fuel": {"fuel": ""}, "city": {"cities": []},
    "props": {"props": []}, "words": {"words": []}, "exclude": {"exclude": []},
}


# ---------- av.by: загрузка и разбор ----------

try:  # необязательно: запросы, неотличимые от настоящего Chrome (помогает против блокировок)
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None


def http_get(url, **kwargs):
    if cffi_requests:
        return cffi_requests.get(url, impersonate="chrome", **kwargs)
    return requests.get(url, **kwargs)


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


def to_litres(v):
    try:
        x = float(str(v).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return None
    return round(x / 1000, 1) if x > 100 else x  # иногда объём указан в см³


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
    props = [p for p in ad.get("properties") or [] if isinstance(p, dict)]
    return {
        "id": str(ad_id),
        "url": url,
        "title": title,
        "bm": f"{brand} {model}".strip().lower() or slug,
        "hay": f"{brand} {model} {gen} {slug} {ad.get('title', '')}".lower(),
        "desc": str(ad.get("description") or "").lower(),
        "props_text": " ".join(str(p.get("value")) for p in props if p.get("value") is not None).lower(),
        "prop_names": [p.get("name") for p in props],
        "year": year,
        "mileage": to_int(prop(ad, "mileage_km")),
        "engine": to_litres(prop(ad, "engine_capacity", "engine_volume")),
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


# ---------- Связка с общей частью ----------

def prepare(fresh):
    return latest_ads(max_age=0 if fresh else 60)


def site_ads(m, ctx):
    return ctx  # av.by фильтруется локально: один запрос на всех пользователей


def ad_id_of(ad):
    return ad["id"]


def price_of(ad):
    return ad["usd"]


def money_text(price):
    return f"{fmt_num(int(price))} USD"


def group_key(ad):
    return (ad["bm"], ad["year"] // 3 if ad["year"] else None)


def is_stale(ad):
    return ad["age_h"] is not None and ad["age_h"] > MAX_AGE_HOURS


# ---------- Фильтры мониторинга ----------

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
    if not in_range(ad["engine"], m.get("engine_min"), m.get("engine_max")):
        return False
    if m["gear"] and ad["gear"] and GEAR_KEY[m["gear"]] not in ad["gear"]:
        return False
    if m["fuel"] and ad["fuel"] and not fuel_ok(m["fuel"], ad["fuel"]):
        return False
    if m["cities"] and ad["city"] and not any(c in ad["city"].lower() for c in m["cities"]):
        return False
    if m.get("props") and ad["props_text"] and not any(w in ad["props_text"] for w in m["props"]):
        return False
    text = f"{ad['hay']} {ad['desc']}"
    if m["words"] and not any(w in text for w in m["words"]):
        return False
    if any(w in text for w in m["exclude"]):
        return False
    return True


def new_monitor(d):
    return {
        "brands": d.get("brands", []), "models": d.get("models", []),
        "year_min": d.get("year_min"), "year_max": d.get("year_max"),
        "price_min": d.get("price_min"), "price_max": d.get("price_max"),
        "mileage_max": d.get("mileage_max"),
        "engine_min": d.get("engine_min"), "engine_max": d.get("engine_max"),
        "gear": d.get("gear", ""), "fuel": d.get("fuel", ""),
        "cities": d.get("cities", []),
        "props": d.get("props", []),
        "words": d.get("words", []), "exclude": d.get("exclude", []),
    }


def describe(m):
    engine = ""
    if m.get("engine_min") is not None or m.get("engine_max") is not None:
        engine = "🔩 Двигатель: " + range_text(m.get("engine_min"), m.get("engine_max"), "л") + "\n"
    props = f"🔧 Характеристики (любое): {', '.join(m['props'])}\n" if m.get("props") else ""
    return (
        f"🚗 {' | '.join(m['brands']) or 'любая марка'}"
        f"{' / ' + ' | '.join(m['models']) if m['models'] else ''}\n"
        f"📅 Год: {range_text(m['year_min'], m['year_max'])}\n"
        f"💰 Цена: {range_text(m['price_min'], m['price_max'], 'USD')}\n"
        f"🛣 Пробег: {range_text(None, m['mileage_max'], 'км')}\n"
        f"{engine}"
        f"⚙️ Коробка: {GEARS.get(m['gear'], 'любая')} · Топливо: {FUELS.get(m['fuel'], 'любое')}\n"
        f"📍 Город: {', '.join(m['cities']) or 'вся Беларусь'}\n"
        f"{props}"
        f"📝 Слова в описании (любое): {', '.join(m['words']) or 'не заданы'}\n"
        f"🚫 Минус-слова: {', '.join(m['exclude']) or 'нет'}\n"
        f"{'⏸ На паузе' if m['paused'] else '✅ Работает'}"
    )


# ---------- Отправка объявления ----------

def send_ad(chat_id, ad, note=None):
    price = f"{fmt_num(ad['usd'])} USD" if ad["usd"] is not None else "цена не указана"
    if ad["byn"]:
        price += f" (≈ {fmt_num(ad['byn'])} BYN)"
    specs = " · ".join(x for x in (
        str(ad["year"]) if ad["year"] else "",
        f"{fmt_num(ad['mileage'])} км" if ad["mileage"] is not None else "",
        ad["gear"], ad["fuel"],
    ) if x)
    lines = [ad["title"][:200], f"💰 {price}"]
    if note:
        lines.append(note)
    if specs:
        lines.append(specs)
    if ad["city"]:
        lines.append(f"📍 {ad['city']}")
    lines.append(ad["url"])
    caption = "\n".join(lines)
    markup = ad_kb(ad["id"])

    if ad["photo"] and tg("sendPhoto", _quiet=True, chat_id=chat_id, photo=ad["photo"],
                          caption=caption, reply_markup=markup).get("ok"):
        time.sleep(0.4)
        return
    send(chat_id, caption, markup)
    time.sleep(0.4)


# ---------- Шаги мастера ----------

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
    elif step == "engine":
        send(chat_id, "Объём двигателя в литрах. Диапазон: 1.6-2.0\n"
                      "или «от 1.8», «до 2.0».", kb(SKIP_ROW, CANCEL))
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
    elif step == "props":
        send(chat_id, "Слова из характеристик авто (кузов, привод, цвет и т.п.).\n"
                      "Подойдёт объявление, где есть хотя бы одно слово.\n"
                      "Например: универсал, полный", kb(SKIP_ROW, CANCEL))
    elif step == "words":
        send(chat_id, "Слова в заголовке или описании (по желанию).\n"
                      "Введи несколько через запятую или |. Объявление подойдёт, "
                      "если в нём есть хотя бы одно из слов.\n"
                      "Например: один владелец, не битая, гаражное хранение", kb(SKIP_ROW, CANCEL))
    elif step == "exclude":
        send(chat_id, "Минус-слова: объявления с этими словами я пропущу.\n"
                      "Введи через запятую или | (например: битый, на запчасти).", kb(SKIP_ROW, CANCEL))


TEXT_KEYS = {"brand": "brands", "model": "models", "words": "words", "exclude": "exclude",
             "city_text": "cities", "props": "props"}


def apply_text(step, d, text):
    """Разбирает ответ пользователя. Возвращает текст ошибки или None."""
    if step in TEXT_KEYS:
        words = split_words(text)
        if not words:
            return "Не понял. Введи текст или нажми кнопку."
        d[TEXT_KEYS[step]] = words
    elif step in ("year", "price", "mileage"):
        rng = parse_range(text, "exact" if step == "year" else "max")
        if rng is None:
            return "Не понял. Пример: " + {"year": "2010-2018", "price": "5000-10000",
                                          "mileage": "200000"}[step]
        if step == "mileage":
            d["mileage_max"] = rng[1] if rng[1] is not None else rng[0]
        else:
            d[f"{step}_min"], d[f"{step}_max"] = rng
    elif step == "engine":
        rng = parse_range(text, "exact", cast=float)
        if rng is None:
            return "Не понял. Пример: 1.6-2.0 или «до 2.0»."
        d["engine_min"], d["engine_max"] = rng
    else:
        return "Выбери вариант кнопкой выше или нажми «Отмена»."
    return None


def apply_choice(chat_id, st, d, data):
    """Обрабатывает нажатие кнопки шага. 'next' - перейти дальше, 'stay' - остаться."""
    step = st["step"]
    if data.startswith("gear:") and step == "gear" and data[5:] in GEARS:
        d["gear"] = data[5:]
        return "next"
    if data.startswith("fuel:") and step == "fuel" and data[5:] in FUELS:
        d["fuel"] = data[5:]
        return "next"
    if data.startswith("city:") and step == "city":
        choice = data[5:]
        if choice == "all":
            d["cities"] = []
            return "next"
        if choice == "minsk":
            d["cities"] = ["минск"]
            return "next"
        if choice == "other":
            st["step"] = "city_text"
            prompt(chat_id, "city_text")
            return "stay"
    return None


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
        for k in ("title", "year", "usd", "mileage", "engine", "gear", "fuel", "city",
                  "photo", "url", "age_h", "prop_names"):
            print(f"{k}: {ad[k]}")
    print("\nЕсли у многих объявлений пустые поля (None / пусто), пришлите этот вывод разработчику.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        self_check()
    else:
        main()
