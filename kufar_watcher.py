"""
Kufar watcher: Telegram-бот для мониторинга новых объявлений на Куфаре.

У каждого пользователя несколько мониторингов: слова поиска -> регион -> цена ->
слова в описании -> минус-слова. Новые объявления приходят с фото, есть уведомления
о снижении цены, пометка «ниже рынка», тихие часы и редактирование мониторингов.

Запуск:  py kufar_watcher.py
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

SITE_NAME = "Куфар"
USERS_FILE = "users.json"
CHECK_INTERVAL = 600      # как часто проверять Куфар (секунды), не меньше 300
MARKET_MIN_SAMPLE = 8     # сколько объявлений нужно, чтобы считать «среднюю цену»

API_URL = "https://api.kufar.by/search-api/v2/search/rendered-paginated"
HEADERS = {"User-Agent": "Mozilla/5.0"}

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

WELCOME = "Привет! Я слежу за новыми объявлениями на Куфаре и присылаю их с фото."

HELP = """Я слежу за новыми объявлениями на Куфаре и присылаю их с фото.

Как это работает:
1. Нажмите «Добавить мониторинг».
2. Введите слово для поиска (можно несколько через |), выберите регион, задайте цену, слова в описании и минус-слова. Всё, кроме слов поиска и региона, можно пропустить.
3. Я пришлю только новые объявления, которые появятся после настройки.

Что ещё умею:
• 📉 пишу, если цена в объявлении снизилась;
• 🔥 помечаю объявления заметно дешевле средней цены по выдаче (это оценка по свежим объявлениям, точность приблизительная);
• 🙈 кнопка «Скрыть» убирает объявление и выключает по нему уведомления о цене;
• ⚙️ «Настройки»: тихие часы (ночью не беспокоить) и уведомления о снижении цены;
• ✏️ в «Мои мониторинги» любой мониторинг можно изменить, поставить на паузу или удалить;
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
SUB_PRICE_STARS = int(os.environ.get("SUB_PRICE_STARS", "200"))  # цена месяца в Telegram Stars
SUB_DAYS = 30              # на сколько дней продлевает одна оплата
SUB_WARN_DAYS = 2          # за сколько дней напомнить о конце подписки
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
    u.setdefault("paid_until", 0)
    return u


def has_access(chat_id, u):
    """Админы пользуются бесплатно, остальные - пока действует подписка."""
    return is_admin(chat_id) or u.get("paid_until", 0) > time.time()


def sub_text(chat_id, u):
    if is_admin(chat_id):
        return "💳 Подписка: бесплатно (вы администратор)."
    until = u.get("paid_until", 0)
    if until > time.time():
        left = max(1, round((until - time.time()) / 86400))
        date = datetime.fromtimestamp(until, timezone(timedelta(hours=TZ_OFFSET_HOURS))).strftime("%d.%m.%Y")
        return f"💳 Подписка активна до {date} (осталось ≈ {left} дн.)."
    return "💳 Подписка не активна. Без неё мониторинг не работает."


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
    [("💳 Подписка", "sub")],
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


# ---------- Подписка (Telegram Stars) ----------

def show_sub(chat_id, u):
    text = sub_text(chat_id, u)
    if not is_admin(chat_id):
        text += (f"\n\nОдин месяц ({SUB_DAYS} дней) стоит {SUB_PRICE_STARS} ⭐ Telegram Stars. "
                 "Оплата проходит прямо в Telegram. Если подписка ещё действует, "
                 "оплаченные дни добавятся к оставшимся.")
        send(chat_id, text, kb([(f"⭐ Оплатить {SUB_PRICE_STARS} Stars", "buy")], [("🏠 Меню", "menu")]))
    else:
        send(chat_id, text, MENU_KB)


def send_invoice(chat_id):
    result = tg("sendInvoice", chat_id=chat_id,
                title=f"Подписка на {SUB_DAYS} дней",
                description=f"Доступ к боту «{SITE_NAME}» на {SUB_DAYS} дней.",
                payload=f"sub{SUB_DAYS}", provider_token="", currency="XTR",
                prices=[{"label": f"{SUB_DAYS} дней", "amount": SUB_PRICE_STARS}])
    if not result.get("ok"):
        send(chat_id, "Не удалось создать счёт. Попробуйте позже.", MENU_KB)


def extend_subscription(chat_id, u, days):
    """Продлевает подписку; если она успела закончиться, старые объявления не присылаем."""
    now = time.time()
    lapsed = u.get("paid_until", 0) <= now
    u["paid_until"] = max(u.get("paid_until", 0), now) + days * 86400
    u["warned"] = u["expired_notified"] = False
    if lapsed:
        for m in u["monitors"]:
            m["reset"] = True
    return u["paid_until"]


def handle_payment(chat_id, payment):
    u = get_user(chat_id)
    if u is None or payment.get("currency") != "XTR":
        return
    until = extend_subscription(chat_id, u, SUB_DAYS)
    u.setdefault("payments", []).append({"t": int(time.time()), "stars": payment.get("total_amount"),
                                         "charge": payment.get("telegram_payment_charge_id")})
    u["payments"] = u["payments"][-50:]
    date = datetime.fromtimestamp(until, timezone(timedelta(hours=TZ_OFFSET_HOURS))).strftime("%d.%m.%Y")
    send(chat_id, f"✅ Оплата получена. Подписка активна до {date}. Спасибо!", MENU_KB)
    notify_admins(f"💰 Оплата {SITE_NAME}: {payment.get('total_amount')} ⭐ от {chat_id}")
    save_users()


def subscription_notices():
    """Напоминает о конце подписки и сообщает, что она закончилась (один раз)."""
    now = time.time()
    for cid, u in users.items():
        until = u.get("paid_until", 0)
        if is_admin(cid) or not until:
            continue
        buy = kb([(f"⭐ Продлить за {SUB_PRICE_STARS} Stars", "buy")])
        if until <= now and not u.get("expired_notified"):
            u["expired_notified"] = True
            send(cid, "⏰ Подписка закончилась, мониторинги остановлены. "
                      "Ваши настройки сохранены, после оплаты всё продолжит работать.", buy)
        elif now < until <= now + SUB_WARN_DAYS * 86400 and not u.get("warned"):
            u["warned"] = True
            send(cid, f"⏳ Подписка скоро закончится (меньше {SUB_WARN_DAYS + 1} дн.). "
                      "Продлите заранее, чтобы не пропустить объявления.", buy)
    save_users()


NO_ACCESS = ("🔒 Для работы бота нужна подписка: "
             f"{SUB_PRICE_STARS} ⭐ Telegram Stars за {SUB_DAYS} дней.")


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
    if not has_access(chat_id, u):
        send(chat_id, NO_ACCESS, kb([(f"⭐ Оплатить {SUB_PRICE_STARS} Stars", "buy")], [("🏠 Меню", "menu")]))
        return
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
    elif data == "sub":
        u["state"] = None
        show_sub(chat_id, u)
    elif data == "buy":
        if is_admin(chat_id):
            show_sub(chat_id, u)
        else:
            send_invoice(chat_id)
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
    pre = upd.get("pre_checkout_query")
    if pre:
        ok = pre.get("currency") == "XTR" and pre.get("invoice_payload") == f"sub{SUB_DAYS}"
        if ok:
            tg("answerPreCheckoutQuery", pre_checkout_query_id=pre["id"], ok="true")
        else:
            tg("answerPreCheckoutQuery", pre_checkout_query_id=pre["id"], ok="false",
               error_message="Платёж не распознан, попробуйте ещё раз.")
        return
    paid = (upd.get("message") or {}).get("successful_payment")
    if paid:
        handle_payment(((upd["message"].get("chat") or {}).get("id")), paid)
        return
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
    elif cmd in ("/sub", "/buy"):
        show_sub(chat_id, u)
    elif cmd == "/paysupport":
        send(chat_id, "Вопросы по оплате: напишите администратору бота. "
                      "Укажите, когда платили и сколько Stars.", MENU_KB)
    elif cmd == "/grant" and is_admin(chat_id):
        parts = arg.split()
        if len(parts) != 2 or not parts[1].lstrip("-").isdigit() or not parts[0].isdigit():
            send(chat_id, "Формат: /grant chat_id дни  (например: /grant 123456789 30)")
            return
        target = get_user(parts[0])
        if target is None:
            send(chat_id, "Нет места для нового пользователя.")
            return
        until = extend_subscription(parts[0], target, int(parts[1]))
        date = datetime.fromtimestamp(until, timezone(timedelta(hours=TZ_OFFSET_HOURS))).strftime("%d.%m.%Y")
        send(chat_id, f"Готово: у {parts[0]} подписка до {date}.")
        send(parts[0], f"🎁 Вам открыт доступ на {parts[1]} дн. (до {date}).", MENU_KB)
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
    subscription_notices()
    jobs = [(cid, u, m) for cid, u in users.items() if has_access(cid, u)
            for m in u["monitors"] if not m["paused"]]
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
            f"С активной подпиской: {sum(1 for u in users.values() if u.get('paid_until', 0) > time.time())}\n"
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
# КУФАР
# ======================================================================

STEPS = ["keys", "region", "price", "words", "exclude"]
STEP_PARENT = {}
SKIPPABLE = {"price", "words", "exclude"}
EDIT_FIELDS = [
    ("keys", "🔎 Слова поиска"), ("region", "📍 Регион"),
    ("price", "💰 Цена"), ("words", "📝 Слова в описании"),
    ("exclude", "🚫 Минус-слова"), ("photo", "📷 Фото"),
    ("seller", "🧑 Продавец"),
]
RESET_STEPS = {"keys", "region"}  # после их изменения заново запоминаем объявления
STEP_CLEAR = {  # что сбрасывает «Пропустить» при редактировании
    "price": {"min_price": None, "max_price": None},
    "words": {"words": []},
    "exclude": {"exclude": []},
}


def fetch_ads(query, region):
    params = {"query": query, "sort": "lst.d", "size": 30, "lang": "ru"}
    if region and region != "all":
        params["rgn"] = region
    r = requests.get(API_URL, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json().get("ads", [])


def prepare(fresh):
    return {}  # кэш запросов на время одной проверки


def site_ads(m, cache):
    """Свежие объявления по всем словам поиска мониторинга (без дублей)."""
    ads = {}
    for key in m["keys"]:
        ck = (key, m["region"])
        if ck not in cache:
            cache[ck] = fetch_ads(key, m["region"])
            time.sleep(1)  # не частим с запросами к Куфару
        for ad in cache[ck]:
            ads.setdefault(str(ad.get("ad_id")), ad)
    return list(ads.values())


def ad_id_of(ad):
    return str(ad.get("ad_id"))


def price_of(ad):
    price = ad.get("price_byn")
    return int(price) // 100 if price and str(price).isdigit() else None


def money_text(price):
    return f"{fmt_num(int(price))} BYN"


def group_key(ad):
    return "all"


def is_stale(ad):
    return False


def get_description(ad):
    return ad.get("body") or ad.get("body_short") or ad.get("description") or ""


def matches(ad, m):
    text = f"{ad.get('subject', '')} {get_description(ad)}".lower()
    if any(w in text for w in m["exclude"]):
        return False
    if m.get("words") and not any(w in text for w in m["words"]):
        return False
    price = price_of(ad)
    if price is not None:
        if m["min_price"] is not None and price < m["min_price"]:
            return False
        if m["max_price"] is not None and price > m["max_price"]:
            return False
    if m.get("photo_only") and not ad.get("images"):
        return False
    seller = m.get("seller")
    company = ad.get("company_ad")
    if seller == "private" and company is True:
        return False
    if seller == "company" and company is False:
        return False
    return True


def new_monitor(d):
    return {
        "keys": d.get("keys", []),
        "region": d.get("region", "all"),
        "min_price": d.get("min_price"),
        "max_price": d.get("max_price"),
        "words": d.get("words", []),
        "exclude": d.get("exclude", []),
        "photo_only": False,
        "seller": "",
    }


def describe(m):
    extras = []
    if m.get("photo_only"):
        extras.append("только с фото")
    if m.get("seller"):
        extras.append({"private": "только частные лица", "company": "только магазины"}[m["seller"]])
    return (
        f"🔎 {' | '.join(m['keys'])}\n"
        f"📍 {REGION_NAMES.get(m['region'], '?')}\n"
        f"💰 Цена: {range_text(m['min_price'], m['max_price'], 'BYN')}\n"
        f"📝 Слова в описании (любое): {', '.join(m.get('words') or []) or 'не заданы'}\n"
        f"🚫 Минус-слова: {', '.join(m['exclude']) or 'нет'}\n"
        + (f"➕ Дополнительно: {', '.join(extras)}\n" if extras else "")
        + f"{'⏸ На паузе' if m['paused'] else '✅ Работает'}"
    )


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


def send_ad(chat_id, ad, note=None):
    price = price_of(ad)
    lines = [str(ad.get("subject", "Без названия"))[:200],
             f"💰 {money_text(price) if price is not None else 'цена не указана'}"]
    if note:
        lines.append(note)
    lines.append(str(ad.get("ad_link", "")))
    caption = "\n".join(lines)
    markup = ad_kb(ad_id_of(ad))

    for builder in list(PHOTO_BUILDERS):
        url = builder(ad)
        if not url:
            continue
        if tg("sendPhoto", _quiet=True, chat_id=chat_id, photo=url, caption=caption,
              reply_markup=markup).get("ok"):
            PHOTO_BUILDERS.remove(builder)
            PHOTO_BUILDERS.insert(0, builder)
            time.sleep(0.4)
            return
    if ad.get("images"):
        print("Фото не удалось отправить. Поле images:", ad.get("images"))
    send(chat_id, caption, markup)
    time.sleep(0.4)


# ---------- Шаги мастера ----------

def prompt(chat_id, step):
    if step == "keys":
        send(chat_id, "Введи ключевое слово или несколько через |\n\nПримеры:\n"
                      "• iPhone 15\n• iPhone 15 | айфон 15\n• RX 580 | GTX 1060", kb(CANCEL))
    elif step == "region":
        rows = [[(name, f"rg:{code}")] for code, name in REGIONS] + [CANCEL]
        send(chat_id, "Выбери регион или город:", kb(*rows))
    elif step == "price":
        send(chat_id, "Цена в BYN. Введи диапазон: 500-1500\n"
                      "или «от 500», «до 1500».", kb(SKIP_ROW, CANCEL))
    elif step == "words":
        send(chat_id, "Слова в заголовке или описании (по желанию).\n"
                      "Введи несколько через запятую или |. Объявление подойдёт, "
                      "если в нём есть хотя бы одно из слов.\n"
                      "Например: 256gb, 512gb, идеальное", kb(SKIP_ROW, CANCEL))
    elif step == "exclude":
        send(chat_id, "Минус-слова: объявления с этими словами я пропущу.\n"
                      "Введи через запятую или | (например: чехол, запчасти).", kb(SKIP_ROW, CANCEL))
    elif step == "photo":
        send(chat_id, "Присылать объявления:",
             kb([("Любые", "ph:0"), ("Только с фото", "ph:1")], CANCEL))
    elif step == "seller":
        send(chat_id, "Продавец:",
             kb([("Любой", "sl:")], [("Только частные лица", "sl:private")],
                [("Только магазины", "sl:company")], CANCEL))


def apply_text(step, d, text):
    """Разбирает ответ пользователя. Возвращает текст ошибки или None."""
    if step == "keys":
        keys = [k.strip().lower() for k in text.split("|") if k.strip()][:5]
        if not keys:
            return "Не понял. Введи слово, например: iPhone 15"
        d["keys"] = keys
    elif step == "price":
        rng = parse_range(text, "max")
        if rng is None:
            return "Не понял. Пример: 500-1500, «от 500» или «до 1500»."
        d["min_price"], d["max_price"] = rng
    elif step in ("words", "exclude"):
        words = split_words(text)
        if not words:
            return "Не понял. Введи слова через запятую или нажми «Пропустить»."
        d[step] = words
    else:
        return "Выбери вариант кнопкой выше или нажми «Отмена»."
    return None


def apply_choice(chat_id, st, d, data):
    """Обрабатывает нажатие кнопки шага. 'next' - перейти дальше, None - не моё."""
    step = st["step"]
    if data.startswith("rg:") and step == "region" and data[3:] in REGION_NAMES:
        d["region"] = data[3:]
        return "next"
    if data in ("ph:0", "ph:1") and step == "photo":
        d["photo_only"] = data == "ph:1"
        return "next"
    if data.startswith("sl:") and step == "seller" and data[3:] in ("", "private", "company"):
        d["seller"] = data[3:]
        return "next"
    return None


if __name__ == "__main__":
    main()
