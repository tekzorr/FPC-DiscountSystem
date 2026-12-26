from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from os.path import exists
from typing import TYPE_CHECKING

from FunPayAPI.common.enums import OrderStatuses
from FunPayAPI.common.exceptions import MessageNotDeliveredError
from FunPayAPI.types import LotFields
from FunPayAPI.updater.events import NewMessageEvent, OrderStatusChangedEvent, NewOrderEvent
from telebot.types import InlineKeyboardButton as B, InlineKeyboardMarkup as K, CallbackQuery, Message
from tg_bot import CBT

if TYPE_CHECKING:
    from cardinal import Cardinal

logger = logging.getLogger("FPC.discount_plugin")
LOGGER_PREFIX = "[DISCOUNT SYSTEM PLUGIN]"

NAME = "Tekzorr Discount System"
VERSION = "1.0.0"
DESCRIPTION = (
    "🎉 Полный функционал (промокоды, бонусы, игнор-листы, авто-коды, поэтапный ввод). "
    "Сообщение о «Промокод успешно» сразу при оплате. "
    "Если чат недоступен, пытаемся отправить в заказ."
)
CREDITS = "@tekzorr · @tekzorr_fpc"
UUID = "1c1bf05f-541a-4b5b-97eb-b304c33ef922"
SETTINGS_PAGE = True

# ------------------ Глобальные структуры ------------------
DATA_LOCK = threading.RLock()
PROMOS = {}
ACTIVE_LOTS = {}
PROCESSED_MESSAGES = set()
DISCOUNT_INTENTS = {}
INTENTS_PATH = "storage/plugins/promo_plugin_discount_intents.json"
_INTENTS_READY = False  # fail closed until the persistent journal is loaded

BONUSES = {}
USER_PURCHASES = {}

IGNORE_LIST = []
IGNORE_LOTS = []

MODE_KEY_TO_NAME = {
    "all": "Общий",
    "buyer": "Только для покупателя",
    "access": "Только по доступу",
}

class _CBT:
    CREATE_PROMO = "PR_cr"
    CREATE_PROMO_NAME = "PR_cr_n"
    CREATE_PROMO_DISCOUNT = "PR_cr_d"

    LIST_PROMOS = "PR_ls"
    LIST_PROMOS_MODE_SET = "PR_ms"
    DELETE_PROMO = "PR_del"
    TEXT_EDIT = "PR_ed"

    BONUS_MENU = "PR_bm"
    BONUS_CREATE = "PR_bc"
    BONUS_CREATE_PURCHASES = "PR_bcp"
    BONUS_CREATE_DISCOUNT = "PR_bcd"
    BONUS_CREATE_DAYS = "PR_bcw"
    BONUS_LIST = "PR_bl"
    BONUS_EDIT = "PR_be"
    BONUS_EDIT_FIELD = "PR_bef"
    BONUS_DELETE = "PR_bd"

    BONUS_CODES = "PR_bk"
    BONUS_CODES_PAGE = "PR_bkp"
    BONUS_CODES_PROMO = "PR_bkx"

    IGNORE_MENU = "PR_im"
    IGNORE_ADD = "PR_ia"
    IGNORE_REMOVE_NICK = "PR_irn"

    IGNORE_LOTS_MENU = "PR_ilm"
    IGNORE_LOTS_ADD = "PR_ila"
    IGNORE_LOTS_REMOVE_ID = "PR_ilr"

    ACCESS_MENU = "PR_am"
    ACCESS_ADD = "PR_aa"
    ACCESS_USER = "PR_au"
    ACCESS_USER_EDIT_ACTIV = "PR_aua"
    ACCESS_USER_EDIT_EXPIRATION = "PR_aue"
    ACCESS_USER_REMOVE = "PR_aur"


def log(msg): logger.info(f"{LOGGER_PREFIX} {msg}")
    
def log_error(msg): logger.error(f"{LOGGER_PREFIX} {msg}")
    
def ex(): logger.debug("TRACEBACK", exc_info=True)
    
def log_warn(msg): logger.warning(f"{LOGGER_PREFIX} {msg}")

def guaranteed_send_anywhere(cardinal: Cardinal, chat_id: int | str | None, order_id: str | None, text: str, attempts: int = 3, delay_sec: float = 2.0):
    """
    Пытаемся несколько раз отправить сообщение в чат.
    Если все попытки не удались и есть order_id — пытаемся получить актуальный chat_id из заказа и отправить туда.
    """
    # 1) Пробуем несколько раз отправить в чат
    if chat_id is not None:
        for i in range(attempts):
            try:
                cardinal.account.send_message(chat_id, text)
                return
            except MessageNotDeliveredError as e:
                log_warn(f"(чат) Попытка {i + 1}/{attempts} — {e}")
                time.sleep(delay_sec)
            except Exception as e:
                log_warn(f"(чат) Попытка {i + 1}/{attempts} иная ошибка: {e}")
                time.sleep(delay_sec)

        log_error(f"Сообщение в чат {chat_id} не доставлено после {attempts} попыток.")

    # 2) Если есть order_id, пробуем получить chat_id из заказа и отправить туда
    if order_id:
        log(f"Пробуем отправить сообщение через чат заказа {order_id}")
        try:
            full_order = cardinal.account.get_order(order_id)
        except Exception as e:
            log_warn(f"Не удалось получить заказ {order_id}: {e}")
            full_order = None
        if full_order and getattr(full_order, "chat_id", None):
            order_chat_id = full_order.chat_id
            for i in range(attempts):
                try:
                    cardinal.account.send_message(
                        order_chat_id,
                        text,
                        chat_name=getattr(full_order, "buyer_username", None),
                        interlocutor_id=getattr(full_order, "buyer_id", None),
                    )
                    return
                except MessageNotDeliveredError as e:
                    log_warn(f"(заказ) Попытка {i + 1}/{attempts} — {e}")
                    time.sleep(delay_sec)
                except Exception as e:
                    log_warn(f"(заказ) Попытка {i + 1}/{attempts} иная ошибка: {e}")
                    time.sleep(delay_sec)
        log_error(f"Не удалось отправить сообщение ни в чат {chat_id}, ни через заказ {order_id}.")
    else:
        log_error("order_id не указан, fallback через заказ невозможен.")


# =============================================================================
#      Сохранение / Загрузка
# =============================================================================

def _atomic_write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=4, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def _save_discount_intents():
    with DATA_LOCK:
        _atomic_write_json(INTENTS_PATH, DISCOUNT_INTENTS)


def _load_discount_intents():
    global _INTENTS_READY
    with DATA_LOCK:
        _INTENTS_READY = False
        try:
            if exists(INTENTS_PATH):
                with open(INTENTS_PATH, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
                    raise ValueError("Invalid discount intent journal")
                # No safe automatic reconciliation after process restart: an
                # unresolved external clone may already have been purchased.
                DISCOUNT_INTENTS.clear()
                DISCOUNT_INTENTS.update({k: dict(v, state="manual") for k, v in data.items()})
                if data:
                    log_warn("Незавершённые скидочные лоты: проверьте маркеры SALE в журнале promo_plugin_discount_intents.json. До ручной сверки создание отключено.")
            _INTENTS_READY = True
        except Exception:
            log_error("Не удалось прочитать журнал скидочных лотов; создание отключено.")


def save_promos():
    try:
        with DATA_LOCK:
            _atomic_write_json("storage/plugins/promo_plugin_promos.json", PROMOS)
        log("Промокоды сохранены.")
        return True
    except Exception as e:
        log_error(f"Ошибка при сохранении промокодов: {e}")
        return False


def save_bonuses():
    try:
        with DATA_LOCK:
            _atomic_write_json("storage/plugins/promo_plugin_bonuses.json", BONUSES)
        log("Бонусные правила сохранены.")
    except Exception as e:
        log_error(f"Ошибка при сохранении бонусных правил: {e}")


def save_user_purchases():
    try:
        with DATA_LOCK:
            _atomic_write_json("storage/plugins/promo_plugin_user_purchases.json", USER_PURCHASES)
        log("Данные о покупках сохранены.")
        return True
    except Exception as e:
        log_error(f"Ошибка при сохранении покупок: {e}")
        return False


def save_ignore_list():
    try:
        with DATA_LOCK:
            data = {
                "nicks": IGNORE_LIST,
                "lots": IGNORE_LOTS
            }
            _atomic_write_json("storage/plugins/promo_plugin_ignores.json", data)
        log("Игнор-данные сохранены.")
    except Exception as e:
        log_error(f"Ошибка при сохранении игнор-данных: {e}")


# =============================================================================
#         Игнор-листы
# =============================================================================

def user_in_ignore(nick: str) -> bool:
    return nick.lower() in [u.lower() for u in IGNORE_LIST]


def lot_in_ignore(lot_id: int) -> bool:
    return lot_id in IGNORE_LOTS


# =============================================================================
#         Вспомогательное
# =============================================================================

def get_commission(cardinal: Cardinal, node_id: int) -> float:
    try:
        headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
        data = {"nodeId": node_id, "price": 1000}
        r = cardinal.account.method("post", "https://funpay.com/lots/calc", headers, data)
        calc = r.json()["methods"]
        best = min([c for c in calc if c["unit"] == "₽"], key=lambda x: float(x["price"]))
        return float(best["price"]) / 1000
    except:
        return 1.07


# =============================================================================
#         Команды FunPay
# =============================================================================

def on_new_funpay_message(cardinal: Cardinal, event: NewMessageEvent):
    if not event.message or not event.message.text:
        return
    msg = event.message
    text = msg.text.strip()
    chat_id = msg.chat_id
    user_nick = str(msg.author) if msg.author else "unknown"

    if user_in_ignore(user_nick):
        return

    if text.lower().startswith("!promo ") and len(text.split()) == 2:
        code = text.split()[1].upper()
        mid = f"{msg.chat_id}_{msg.id}"
        with DATA_LOCK:
            if mid in PROCESSED_MESSAGES:
                return
            if len(PROCESSED_MESSAGES) > 5000:
                PROCESSED_MESSAGES.clear()
            PROCESSED_MESSAGES.add(mid)

        if code not in PROMOS:
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Промокод не найден.")
            return
        p = PROMOS[code]
        if not p.get("enabled", True):
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Промокод деактивирован.")
            return
        if p["expiration"] < time.time():
            guaranteed_send_anywhere(cardinal, chat_id, None, "⏰ Промокод просрочен.")
            return

        mode = p["mode"]
        user_id = str(msg.author_id)
        # проверяем активации
        if mode == "Общий":
            if p["activations_left"] <= 0:
                guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Нет активаций для этого кода.")
                return
        elif mode == "Только для покупателя":
            if not isinstance(p["activations_left"], dict):
                p["activations_left"] = {"default": int(p["activations_left"] or 0)}
            if p["activations_left"].get(user_id, p["activations_left"].get("default", 0)) <= 0:
                guaranteed_send_anywhere(cardinal, chat_id, None, "❌ У вас нет активаций для этого кода.")
                return
        else:
            if not isinstance(p["activations_left"], dict):
                p["activations_left"] = {}
            if user_nick not in p.get("access", {}) or p["activations_left"].get(user_nick, 0) <= 0:
                guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Нет доступа/активаций.")
                return
            if "user_expirations" in p and user_nick in p["user_expirations"]:
                if p["user_expirations"][user_nick] < time.time():
                    guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Ваш персональный срок истёк.")
                    return

        ch = cardinal.account.get_chat(chat_id)
        if not ch or not ch.looking_link:
            guaranteed_send_anywhere(cardinal, chat_id, None, "👀 Сначала выберите лот для просмотра.")
            return
        m_lot = re.search(r"id=(\d+)", ch.looking_link)
        if not m_lot:
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Неверная ссылка на лот.")
            return
        lot_id = int(m_lot.group(1))

        if lot_in_ignore(lot_id):
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ На этот лот нельзя использовать скидки.")
            return

        try:
            lf = cardinal.account.get_lot_fields(lot_id)
            if not lf:
                raise ValueError("Лот не найден.")
            node_id = int(lf.fields.get("node_id", 0))
            if node_id == 0:
                raise ValueError("node_id=0")

            if getattr(lf, "auto_delivery", None) or getattr(lf, "secrets", None) or lf.fields.get("secrets"):
                guaranteed_send_anywhere(cardinal, chat_id, None,
                    "❌ Промокод для лота со встроенной автовыдачей недоступен: нельзя безопасно дублировать общий склад.")
                return

            disc = p["discount"]
            new_price_seller = round(lf.price * (1 - disc / 100), 2) if lf.price else 0.0
            if new_price_seller < 0.01:
                new_price_seller = 0.01
            comm = get_commission(cardinal, node_id)
            new_price_buyer = new_price_seller * comm
            unique_word = f"SALE_{uuid.uuid4().hex[:8]}"
            remain_days = max(0, int((p["expiration"] - time.time()) // 86400))

            with DATA_LOCK:
                if not _INTENTS_READY or any(
                    item.get("state") in ("creating", "manual") for item in DISCOUNT_INTENTS.values()
                ):
                    guaranteed_send_anywhere(cardinal, chat_id, None,
                        "⚠️ Создание скидочных лотов приостановлено до сверки предыдущей операции.")
                    return
                if any(str(item.get("source_id")) == str(lot_id) and item.get("user_id") == user_id
                       for item in DISCOUNT_INTENTS.values()):
                    guaranteed_send_anywhere(cardinal, chat_id, None, "⚠️ Для этого товара уже есть скидочный лот.")
                    return
                # Revalidate capacity after any other thread that just created a clone.
                if mode == "Общий":
                    active_left = p["activations_left"]
                elif mode == "Только для покупателя":
                    active_left = p["activations_left"].get(user_id, p["activations_left"].get("default", 0))
                else:
                    active_left = p["activations_left"].get(user_nick, 0)
                if active_left <= 0:
                    guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Нет активаций для этого кода.")
                    return
                DISCOUNT_INTENTS[unique_word] = {
                    "state": "creating", "source_id": lot_id, "node_id": node_id,
                    "user_id": user_id, "promo": code, "created_at": time.time(),
                }
                _save_discount_intents()  # If this fails, no external POST.

            cf = lf.fields.copy()
            cf["price"] = str(new_price_seller)
            desc = (f"Лот со скидкой {disc}% для {user_nick}\n"
                    f"ID: {unique_word}\n"
                    f"Действует ещё {remain_days} дн.\n"
                    f"{lf.description_ru}")
            cf["fields[desc][ru]"] = desc
            nf = LotFields(None, cf)
            nf.renew_fields()
            cardinal.account.save_lot(nf)

            new_lot = None
            for attempt in range(5):
                time.sleep(2)
                me = cardinal.account.get_user(cardinal.account.id)
                if not me: continue
                myls = me.get_lots()
                if not myls: continue
                candidates = [lo for lo in myls if str(lo.id) != str(lot_id)
                              and abs(round(lo.price, 2) - round(new_price_buyer, 2)) <= 0.1]
                found = []
                scan_ok = True
                for lo in candidates:
                    try:
                        candidate = cardinal.account.get_lot_fields(lo.id)
                        if candidate is None:
                            scan_ok = False
                            break
                        if (int(candidate.fields.get("node_id") or 0) == node_id
                                and f"ID: {unique_word}" in candidate.description_ru.splitlines()):
                            found.append(lo)
                    except Exception:
                        scan_ok = False
                        break
                if scan_ok and len(found) == 1:
                    new_lot = found[0]
                    break
                if len(found) > 1:
                    raise ValueError("Несколько лотов с одинаковой меткой; требуется ручная сверка")
            if not new_lot:
                raise ValueError("Не удалось однозначно определить скидочный лот по метке; проверьте список лотов вручную.")

            with DATA_LOCK:
                DISCOUNT_INTENTS[unique_word].update(state="active", lot_id=new_lot.id)
                _save_discount_intents()
                ACTIVE_LOTS[new_lot.id] = {
                    "promo": code,
                    "expiration": time.time() + 600,
                    "user_id": user_id,
                    "mode": mode,
                    "chat_id": chat_id,
                    "unique_word": unique_word,
                    "buyer_username": user_nick,
                    "order_id": None  # Заполним при handle_new_order/handle_order_status_changed
                }
                # списываем активацию
                if mode == "Общий":
                    p["activations_left"] -= 1
                elif mode == "Только для покупателя":
                    base_acts = p["activations_left"].get(user_id, p["activations_left"].get("default", 0))
                    p["activations_left"][user_id] = max(0, base_acts - 1)
                else:
                    p["activations_left"][user_nick] = max(0, p["activations_left"].get(user_nick, 0) - 1)
                if not save_promos():
                    raise RuntimeError("Не удалось сохранить активацию; требуется ручная сверка")

            threading.Thread(
                target=monitor_lot_timeout,
                args=(cardinal, new_lot.id, chat_id, code, user_id, mode, 600),
                daemon=True
            ).start()

            guaranteed_send_anywhere(cardinal, chat_id, None, f"🎉 Лот создан со скидкой {disc}%: https://funpay.com/lots/offer?id={new_lot.id}\n"
                                     "Оплатите в течение 10 минут!")
        except Exception as e:
            with DATA_LOCK:
                marker = locals().get("unique_word")
                if marker in DISCOUNT_INTENTS:
                    DISCOUNT_INTENTS[marker]["state"] = "manual"
                    try:
                        _save_discount_intents()
                    except Exception:
                        pass
                    log_warn(f"Требуется ручная сверка скидочного лота, маркер {marker}")
            log_error(f"Ошибка !promo: {e}")
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Ошибка при создании лота. Если лот уже появился, его должен проверить продавец.")

    elif text.lower().startswith("!mypromo"):
        mid = f"{msg.chat_id}_{msg.id}"
        with DATA_LOCK:
            if mid in PROCESSED_MESSAGES:
                return
            if len(PROCESSED_MESSAGES) > 5000:
                PROCESSED_MESSAGES.clear()
            PROCESSED_MESSAGES.add(mid)
        user_id = str(msg.author_id)
        user_promos = []
        for code, dat in list(PROMOS.items()):
            if not dat.get("enabled", True):
                continue
            if dat["expiration"] < time.time():
                continue
            mo = dat["mode"]
            can_use = False
            if mo == "Общий":
                if dat["activations_left"] > 0:
                    can_use = True
            elif mo == "Только для покупателя":
                if isinstance(dat["activations_left"], dict) and dat["activations_left"].get(user_id, dat["activations_left"].get("default", 0)) > 0:
                    can_use = True
            else:
                if user_nick in dat.get("access", {}) and isinstance(dat["activations_left"], dict) and dat["activations_left"].get(user_nick, 0) > 0:
                    if "user_expirations" in dat and user_nick in dat["user_expirations"]:
                        if dat["user_expirations"][user_nick] < time.time():
                            continue
                    can_use = True
            if can_use:
                remain_days = max(0, int((dat["expiration"] - time.time()) // 86400))
                if mo == "Общий" and isinstance(dat["activations_left"], int):
                    acts_left = dat["activations_left"]
                elif mo == "Только для покупателя":
                    acts_left = dat["activations_left"].get(user_id, dat["activations_left"].get("default", 0))
                else:
                    acts_left = dat["activations_left"].get(user_nick, 0)
                user_promos.append((code, dat["discount"], remain_days, acts_left))

        if not user_promos:
            guaranteed_send_anywhere(cardinal, chat_id, None, "❌ Нет доступных промокодов.")
        else:
            lines = []
            for (c, dsc, days_left, a_left) in user_promos:
                lines.append(f"{c} | {dsc}% | Ост.{a_left} акт. | {days_left} дн.")
            text = "📋 Ваши промокоды:\n" + "\n".join(lines)
            guaranteed_send_anywhere(cardinal, chat_id, None, text)


def monitor_lot_timeout(cardinal: Cardinal, lot_id: int, chat_id: int, promo: str, user_id: str, mode: str, timeout: float):
    start = time.time()
    reminded = False
    while time.time() - start < timeout:
        with DATA_LOCK:
            if lot_id not in ACTIVE_LOTS:
                return
        if not reminded and (time.time() - start >= 300):
            guaranteed_send_anywhere(cardinal, chat_id, None, "⏳ Осталось 5 минут до удаления лота!")
            reminded = True
        time.sleep(5)
    with DATA_LOCK:
        ld = ACTIVE_LOTS.pop(lot_id, None)
    if ld is not None:
        delete_lot(cardinal, lot_id, chat_id, promo, user_id, mode, reason="истек срок", buyer_username=ld.get("buyer_username"))


def delete_lot(cardinal: Cardinal, lot_id: int, chat_id: int, promo_name: str,
               user_id: str, mode: str, reason="истек срок", buyer_username: str | None = None):
    try:
        with DATA_LOCK:
            popped = ACTIVE_LOTS.pop(lot_id, None)
            if not buyer_username and popped:
                buyer_username = popped.get("buyer_username")
        with DATA_LOCK:
            marker = next((key for key, value in DISCOUNT_INTENTS.items()
                           if str(value.get("lot_id")) == str(lot_id)), None)
        lf = cardinal.account.get_lot_fields(lot_id)
        if lf is None:
            raise RuntimeError("Состояние скидочного лота не подтверждено")
        if marker is not None and f"ID: {marker}" not in lf.description_ru.splitlines():
            raise RuntimeError("Метка скидочного лота не совпадает; требуется ручная сверка")
        if lf.active:
            lf.active = False
            lf.renew_fields()
            cardinal.account.save_lot(lf)
        # Возвращаем активацию ТОЛЬКО если лот истёк без оплаты
        if reason == "истек срок" and promo_name in PROMOS:
            with DATA_LOCK:
                if promo_name in PROMOS:
                    if mode == "Общий":
                        PROMOS[promo_name]["activations_left"] += 1
                    elif mode == "Только для покупателя":
                        if not isinstance(PROMOS[promo_name]["activations_left"], dict):
                            PROMOS[promo_name]["activations_left"] = {}
                        cur = PROMOS[promo_name]["activations_left"].get(
                            user_id, PROMOS[promo_name]["activations_left"].get("default", 0)
                        )
                        PROMOS[promo_name]["activations_left"][user_id] = cur + 1
                    else:
                        unick = buyer_username
                        if not unick:
                            uid_arg = int(user_id) if str(user_id).isdigit() else user_id
                            user_obj = cardinal.account.get_user(uid_arg)
                            unick = user_obj.username if user_obj else "unknown"
                        if not isinstance(PROMOS[promo_name]["activations_left"], dict):
                            PROMOS[promo_name]["activations_left"] = {}
                        PROMOS[promo_name]["activations_left"][unick] = PROMOS[promo_name]["activations_left"].get(unick, 0) + 1
                    if not save_promos():
                        raise RuntimeError("Не удалось сохранить возврат активации")
        with DATA_LOCK:
            if marker is not None:
                saved_intent = DISCOUNT_INTENTS.pop(marker, None)
                try:
                    _save_discount_intents()
                except Exception:
                    if saved_intent:
                        DISCOUNT_INTENTS[marker] = dict(saved_intent, state="manual")
                    raise
        if reason == "истек срок":
            guaranteed_send_anywhere(cardinal, chat_id, None, "⏰ Лот удалён, время истекло!")
    except Exception as e:
        with DATA_LOCK:
            marker = next((key for key, value in DISCOUNT_INTENTS.items()
                           if str(value.get("lot_id")) == str(lot_id)), None)
            if marker is not None:
                DISCOUNT_INTENTS[marker]["state"] = "manual"
                try:
                    _save_discount_intents()
                except Exception:
                    pass
        log_error(f"delete_lot err: {e}")


# =============================================================================
#    handle_new_order => если заказ PAID, пишем «промокод успешно»
# =============================================================================

def _claim_active_lot_for_order(desc: str):
    with DATA_LOCK:
        for lot_id, ld in list(ACTIVE_LOTS.items()):
            if ld["unique_word"] in desc:
                ACTIVE_LOTS.pop(lot_id, None)
                return lot_id, ld
    return None, None


def _get_promo_summary(code: str, buyer_id: str, buyer_username: str) -> tuple[int, int]:
    p = PROMOS.get(code)
    if not p:
        return 0, 0
    disc = p.get("discount", 0)
    mo = p.get("mode")
    if mo == "Общий":
        left = p["activations_left"]
    elif mo == "Только для покупателя":
        left = p["activations_left"].get(buyer_id, p["activations_left"].get("default", 0)) if isinstance(p["activations_left"], dict) else 0
    else:
        left = p["activations_left"].get(buyer_username, 0) if isinstance(p["activations_left"], dict) else 0
    return disc, left


def handle_new_order(cardinal: Cardinal, event: NewOrderEvent):
    o = event.order
    bn = o.buyer_username or "unknown"
    if user_in_ignore(bn):
        return
    if o.status == OrderStatuses.PAID:
        full_o = cardinal.account.get_order(o.id)
        if not full_o:
            return
        desc = full_o.full_description or ""
        lot_id, ld = _claim_active_lot_for_order(desc)
        if lot_id is not None and ld is not None:
            code = ld["promo"]
            disc, left = _get_promo_summary(code, str(o.buyer_id), ld["buyer_username"])
            ld["order_id"] = str(o.id)
            guaranteed_send_anywhere(
                cardinal, ld["chat_id"], ld["order_id"],
                f"🎉 Промокод {code} успешно использован!\n"
                f"Осталось активаций: {left}\nСкидка: {disc}%"
            )
            delete_lot(cardinal, lot_id, ld["chat_id"], code, ld["user_id"], ld["mode"], "оплачен", buyer_username=ld["buyer_username"])


# =============================================================================
#    handle_order_status_changed => при CLOSED → бонусы и fallback
# =============================================================================

def handle_order_status_changed(cardinal: Cardinal, event: OrderStatusChangedEvent):
    o = event.order
    bn = o.buyer_username or "unknown"
    if user_in_ignore(bn):
        return
    full_o = cardinal.account.get_order(o.id)
    if not full_o:
        return
    desc = full_o.full_description or ""
    order_chat_id = getattr(full_o, "chat_id", None) or getattr(o, "chat_id", None)

    if o.status == OrderStatuses.CLOSED:
        uid = str(o.buyer_id)
        oid = str(o.id or "").strip()
        counted = False
        if oid:
            with DATA_LOCK:
                data = USER_PURCHASES.setdefault(uid, {"count": 0, "used_rules": []})
                seen = data.setdefault("closed_order_ids", [])
                if oid not in seen:
                    seen.append(oid)
                    data["count"] += 1
                    if save_user_purchases():
                        counted = True
                    else:
                        seen.remove(oid)
                        data["count"] -= 1
        if counted:
            check_and_generate_bonus(cardinal, uid, chat_id=order_chat_id, order_id=oid, buyer_username=bn)
            notify_bonus_progress(cardinal, uid, chat_id=order_chat_id, order_id=oid)

    if o.status in [OrderStatuses.PAID, OrderStatuses.CLOSED]:
        lot_id, ld = _claim_active_lot_for_order(desc)
        if lot_id is not None and ld is not None:
            code = ld["promo"]
            disc, left = _get_promo_summary(code, ld["user_id"], ld["buyer_username"])
            ld["order_id"] = str(o.id)
            guaranteed_send_anywhere(
                cardinal, ld["chat_id"], ld["order_id"],
                f"🎉 Промокод {code} успешно использован!\n"
                f"Осталось активаций: {left}\nСкидка: {disc}%"
            )
            delete_lot(cardinal, lot_id, ld["chat_id"], code, ld["user_id"], ld["mode"], "оплачен/закрыт", buyer_username=ld["buyer_username"])


# =============================================================================
#         Система бонусов
# =============================================================================

def check_and_generate_bonus(
    cardinal: Cardinal,
    user_id: str,
    chat_id: int | str | None = None,
    order_id: str | None = None,
    buyer_username: str | None = None,
):
    with DATA_LOCK:
        data = USER_PURCHASES.setdefault(user_id, {"count": 0, "used_rules": []})
        c = data["count"]
        used = data["used_rules"]
        numeric_rules = sorted(
            ((k, v) for k, v in BONUSES.items()
             if k.isdigit() and all(x in v for x in ["purchases_required", "discount", "days"])),
            key=lambda x: int(x[0])
        )
    for rid, rd in numeric_rules:
        req = rd["purchases_required"]
        disc = rd["discount"]
        d = rd["days"]
        expire = 9999999999 if d <= 0 else time.time() + d * 86400
        if c >= req and rid not in used:
            code = f"BONUS_{uuid.uuid4().hex[:5].upper()}"
            unick = buyer_username if buyer_username and buyer_username != "unknown" else None
            if not unick:
                try:
                    uid_arg = int(user_id) if str(user_id).isdigit() else user_id
                    user_obj = cardinal.account.get_user(uid_arg)
                    unick = user_obj.username if user_obj and user_obj.username else "unknownNick"
                except Exception:
                    unick = "unknownNick"
            with DATA_LOCK:
                if rid in data["used_rules"]:
                    continue
                PROMOS[code] = {
                    "discount": disc,
                    "activations_left": {unick: 1},
                    "expiration": expire,
                    "mode": "Только по доступу",
                    "access": {unick: 1},
                    "enabled": True,
                    "auto_generated": True,
                    "created_for": unick,
                    "created_at": time.time()
                }
                save_promos()
                used.append(rid)
                data["used_rules"] = used
                save_user_purchases()
            txt = (f"🎉 Поздравляем! Вы получили бонус-код {code} со скидкой {disc}%.\n"
                   f"Срок: {d if d > 0 else '∞'} дн.\n"
                   f"Используйте: !promo {code}")
            target_chat = chat_id
            if target_chat is None and unick != "unknownNick":
                try:
                    ch = cardinal.account.get_chat_by_name(unick, make_request=True)
                    if ch:
                        target_chat = ch.id
                except Exception:
                    pass
            guaranteed_send_anywhere(cardinal, target_chat, order_id, txt)


def notify_bonus_progress(
    cardinal: Cardinal,
    user_id: str,
    chat_id: int | str | None = None,
    order_id: str | None = None,
):
    with DATA_LOCK:
        c = USER_PURCHASES[user_id]["count"]
        used = USER_PURCHASES[user_id]["used_rules"]
        rules = sorted(
            ((k, v) for k, v in BONUSES.items()
             if k.isdigit() and all(x in v for x in ["purchases_required", "discount", "days"])),
            key=lambda x: int(x[0])
        )
    next_diff = None
    for rid, d in rules:
        if rid not in used:
            req = d["purchases_required"]
            if req > c:
                next_diff = req - c
                break
    if next_diff is None:
        text = f"💡 У вас уже {c} покупок.\nВсе бонусы получены!\nСпасибо, что с нами!"
    else:
        text = f"💡 У вас уже {c} покупок.\nДо следующего бонуса осталось {next_diff}!"
    guaranteed_send_anywhere(cardinal, chat_id, order_id, text)


# =============================================================================
#       Телеграм-меню (полный)
# =============================================================================

# ----- Ниже идут все handle_* функций меню, идентичные предыдущим версиям -----
# ----- без изменений, только VERSION=3.4.0 ------------------------------------
# ----- Для компактности включим весь код. -------------------------------------


# =============================================================================
#            init / post_start
# =============================================================================

def init(cardinal: Cardinal):
    if not cardinal.telegram or not cardinal.account:
        return
    tg = cardinal.telegram

    global PROMOS, BONUSES, USER_PURCHASES, IGNORE_LIST, IGNORE_LOTS
    _load_discount_intents()
    for path, target_name in (
        ("storage/plugins/promo_plugin_promos.json", "promos"),
        ("storage/plugins/promo_plugin_bonuses.json", "bonuses"),
        ("storage/plugins/promo_plugin_user_purchases.json", "purchases"),
        ("storage/plugins/promo_plugin_ignores.json", "ignores"),
    ):
        if not exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.loads(f.read())
            if target_name == "promos" and isinstance(loaded, dict):
                PROMOS = loaded
            elif target_name == "bonuses" and isinstance(loaded, dict):
                BONUSES = loaded
            elif target_name == "purchases" and isinstance(loaded, dict):
                USER_PURCHASES = loaded
            elif target_name == "ignores" and isinstance(loaded, dict):
                IGNORE_LIST = loaded.get("nicks", [])
                IGNORE_LOTS = loaded.get("lots", [])
        except Exception as exc:
            log_error(f"Ошибка загрузки {path}: {exc}")

    def _safe_answer(c: CallbackQuery, text: str | None = None):
        try:
            cardinal.telegram.bot.answer_callback_query(c.id, text)
        except Exception:
            pass

    def handle_show_settings(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        kb = K()
        for code, data in sorted(PROMOS.items()):
            if data.get("auto_generated", False):
                continue
            if not data.get("enabled", True):
                label = f"❌ {code}"
            else:
                label = f"📋 {code}"
            kb.add(B(label, callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        kb.add(B("➕ Создать промокод", callback_data=f"{_CBT.CREATE_PROMO}:"))
        kb.add(B("🎁 Бонусы", callback_data=f"{_CBT.BONUS_MENU}:"))
        kb.add(B("🎁 Авто. бонус-коды", callback_data=f"{_CBT.BONUS_CODES}:0"))
        kb.add(B("⛔️ Настройки игнора", callback_data=f"{_CBT.IGNORE_MENU}:"))
        kb.add(B("⬅️ Назад", callback_data=f"{CBT.EDIT_PLUGIN}:{UUID}:0"))
        text = (f"🎨 Настройки Discount System (v{VERSION})\n\n"
                "- Промокоды\n- Бонусы\n- Автокоды\n- Настройки игнора")
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_ignore_menu(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        kb = K()
        kb.add(B("Игнор ников", callback_data="IGNORE_menu_nicks"))
        kb.add(B("Игнор лотов", callback_data="IGNORE_menu_lots"))
        kb.add(B("⬅️ Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
        text = "⛔️ Настройки игнора:\nВыберите нужный пункт."
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_ignore_menu_nicks(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        kb = K()
        kb.add(B("➕ Добавить", callback_data=f"{_CBT.IGNORE_ADD}:"))
        text = "⛔️ Игнор-ников:\n"
        if IGNORE_LIST:
            for nick in IGNORE_LIST:
                kb.add(B(nick, callback_data=f"{_CBT.IGNORE_REMOVE_NICK}:{nick}"))
            text += "Нажмите на ник, чтобы удалить."
        else:
            text += "(пусто)"
        kb.add(B("⬅️ Назад", callback_data=f"{_CBT.IGNORE_MENU}:"))
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_ignore_lots_menu(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        kb = K()
        kb.add(B("➕ Добавить лот", callback_data=f"{_CBT.IGNORE_LOTS_ADD}:"))
        text = "⛔️ Игнор лотов:\n\n"
        if IGNORE_LOTS:
            for lid in IGNORE_LOTS:
                kb.add(B(str(lid), callback_data=f"{_CBT.IGNORE_LOTS_REMOVE_ID}:{lid}"))
            text += "Нажмите на ID лота, чтобы удалить."
        else:
            text += "(пусто)"
        kb.add(B("⬅️ Назад", callback_data=f"{_CBT.IGNORE_MENU}:"))
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_ignore_add(c: CallbackQuery):
        if not c.message:
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data="IGNORE_menu_nicks"))
        msg = tg.bot.send_message(
            c.message.chat.id,
            "Введите ник, чтобы добавить в игнор:",
            reply_markup=kb
        )
        tg.set_state(c.message.chat.id, msg.id, c.from_user.id, _CBT.IGNORE_ADD, {})
        _safe_answer(c)


    def handle_on_ignore_add(message: Message):
        st = tg.get_state(message.chat.id, message.from_user.id)
        if not st:
            tg.bot.reply_to(message, "❌ Состояние не найдено.")
            return
        nick = (message.text or "").strip()
        if not nick:
            tg.bot.reply_to(message, "❌ Пустой ник!")
        else:
            if nick.lower() not in [u.lower() for u in IGNORE_LIST]:
                IGNORE_LIST.append(nick)
                save_ignore_list()
                kb = K()
                kb.add(B("⬅️ Назад", callback_data="IGNORE_menu_nicks"))
                tg.bot.reply_to(message, f"✅ {nick} добавлен в игнор!", reply_markup=kb)
            else:
                kb = K()
                kb.add(B("⬅️ Назад", callback_data="IGNORE_menu_nicks"))
                tg.bot.reply_to(message, f"⚠️ {nick} уже в игноре!", reply_markup=kb)
        tg.clear_state(message.chat.id, message.from_user.id)


    def handle_ignore_remove_nick(c: CallbackQuery):
        nick = c.data.split(":", 1)[1]
        lower_list = [x.lower() for x in IGNORE_LIST]
        if nick.lower() in lower_list:
            idx = lower_list.index(nick.lower())
            real = IGNORE_LIST[idx]
            IGNORE_LIST.remove(real)
            save_ignore_list()
            _safe_answer(c, f"✅ {real} удалён из игнора!")
        else:
            _safe_answer(c, f"❌ Нет ника {nick} в игноре.")
        handle_ignore_menu_nicks(c)


    def handle_ignore_lots_add(c: CallbackQuery):
        if not c.message:
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data="IGNORE_menu_lots"))
        msg = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            "Введите ID лота:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(c.message.chat.id, msg.id, c.from_user.id, _CBT.IGNORE_LOTS_ADD, {})
        _safe_answer(c)


    def handle_on_ignore_lots_add(msg: Message):
        st = cardinal.telegram.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(msg, "❌ Состояние не найдено.")
            return
        try:
            lid = int((msg.text or "").strip())
            if lid not in IGNORE_LOTS:
                IGNORE_LOTS.append(lid)
                save_ignore_list()
                kb = K()
                kb.add(B("⬅️ Назад", callback_data="IGNORE_menu_lots"))
                cardinal.telegram.bot.reply_to(msg, f"✅ Лот {lid} добавлен в игнор!", reply_markup=kb)
            else:
                kb = K()
                kb.add(B("⬅️ Назад", callback_data="IGNORE_menu_lots"))
                cardinal.telegram.bot.reply_to(msg, f"⚠️ Лот {lid} уже в игноре.", reply_markup=kb)
        except ValueError:
            cardinal.telegram.bot.reply_to(msg, "❌ Нужно число (ID).")
        cardinal.telegram.clear_state(msg.chat.id, msg.from_user.id)


    def handle_ignore_lots_remove(c: CallbackQuery):
        lid_str = c.data.split(":", 1)[1]
        try:
            lid = int(lid_str)
        except ValueError:
            _safe_answer(c, "ID лота должно быть числом.")
            return
        if lid in IGNORE_LOTS:
            IGNORE_LOTS.remove(lid)
            save_ignore_list()
            _safe_answer(c, f"✅ Лот {lid} удалён из игнора!")
        else:
            _safe_answer(c, f"❌ Лот {lid} нет в игноре.")
        handle_ignore_lots_menu(c)


    def handle_bonus_codes_menu(c: CallbackQuery):
        parts = c.data.split(":")
        page = int(parts[1]) if len(parts) > 1 else 0
        auto_codes = [(c, d) for c, d in PROMOS.items() if d.get("auto_generated", False)]
        auto_codes.sort(key=lambda x: x[1].get("created_at", 0), reverse=True)
        page_size = 5
        start = page * page_size
        end = start + page_size
        chunk = auto_codes[start:end]
        kb = K()
        text = f"🎁 Авто-сгенерированные коды (стр {page + 1}):\n\n"
        if chunk:
            for code, data in chunk:
                unick = data.get("created_for", "N/A")
                label = f"{unick} {code}"
                kb.add(B(label, callback_data=f"{_CBT.BONUS_CODES_PROMO}:{code}"))
        else:
            text += "(пусто)"
        pages_count = (len(auto_codes) + page_size - 1) // page_size
        row = []
        if page > 0:
            row.append(B("⬅️", callback_data=f"{_CBT.BONUS_CODES}:{page - 1}"))
        if page < pages_count - 1:
            row.append(B("➡️", callback_data=f"{_CBT.BONUS_CODES}:{page + 1}"))
        if row:
            kb.row(*row)
        kb.add(B("⬅️ Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        cardinal.telegram.bot.answer_callback_query(c.id)


    def handle_bonus_code_promo_menu(c: CallbackQuery):
        code = c.data.split(":")[1]
        if code not in PROMOS:
            cardinal.telegram.bot.answer_callback_query(c.id, "Нет кода.")
            return
        p = PROMOS[code]
        unick = p.get("created_for", "N/A")
        disc = p["discount"]
        ctime = p.get("created_at", 0)
        dt_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(ctime)) if ctime else "N/A"
        ex_left = int((p["expiration"] - time.time()) // 86400) if p["expiration"] > time.time() else 0
        if isinstance(p["activations_left"], dict):
            tot_acts = sum(p["activations_left"].values())
        else:
            tot_acts = p["activations_left"]
        kb = K()
        kb.add(B("✏️ Срок", callback_data=f"{_CBT.LIST_PROMOS}_days:{code}"))
        kb.add(B("✏️ Активации", callback_data=f"{_CBT.LIST_PROMOS}_activations:{code}"))
        row = [B("⬅️ Назад", callback_data=f"{_CBT.BONUS_CODES}:0"),
            B("🗑️ Удалить", callback_data=f"{_CBT.DELETE_PROMO}:{code}")]
        kb.row(*row)
        text = (f"🎁 Авто-код: {code}\n"
                f"Для: {unick}\n"
                f"Скидка: {disc}%\n"
                f"Осталось активаций: {tot_acts}\n"
                f"Осталось дней: {ex_left}\n"
                f"Создан: {dt_str}")
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        cardinal.telegram.bot.answer_callback_query(c.id)


    def handle_create_promo(c: CallbackQuery):
        if not c.message:
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
        msg = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            "Введите название промокода (например SALE):",
            reply_markup=kb
        )
        cardinal.telegram.set_state(c.message.chat.id, msg.id, c.from_user.id, _CBT.CREATE_PROMO_NAME, {})
        _safe_answer(c)


    def handle_on_create_promo_name(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ Состояние не найдено.")
            return
        name = (message.text or "").strip().upper()
        if not name or ":" in name or " " in name:
            cardinal.telegram.bot.reply_to(message, "❌ Название промокода не может быть пустым или содержать пробелы/':'.")
            return
        if name in PROMOS:
            cardinal.telegram.bot.reply_to(message, "❌ Промокод с таким названием уже есть!")
            return
        data = {"promo_name": name}
        cardinal.telegram.set_state(
            message.chat.id, message.id, message.from_user.id,
            _CBT.CREATE_PROMO_DISCOUNT, data
        )
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
        cardinal.telegram.bot.reply_to(
            message,
            f"Введите процент скидки (0..100) для {name}:",
            reply_markup=kb
        )


    def handle_on_create_promo_discount(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ Состояние не найдено.")
            return
        data = st["data"]
        name = data["promo_name"]
        try:
            disc = int((message.text or "").strip())
            if not (0 <= disc <= 100):
                raise ValueError("Скидка должна быть 0..100!")
            PROMOS[name] = {
                "discount": disc,
                "activations_left": 999,
                "expiration": int(time.time()) + 30 * 86400,
                "mode": "Общий",
                "access": {},
                "enabled": True
            }
            save_promos()
            kb = K()
            kb.add(B("⬅️ Меню", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
            cardinal.telegram.bot.reply_to(
                message,
                f"✅ Промокод {name} создан!\nСкидка {disc}%, срок 30 дн, общий.",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(message, f"❌ {ve}")
        cardinal.telegram.clear_state(message.chat.id, message.from_user.id)


    def handle_list_promos(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        code = c.data.split(":")[1]
        if code not in PROMOS:
            _safe_answer(c, "Нет такого промокода.")
            return
        pm = PROMOS[code]
        kb = K()
        if not pm.get("enabled", True):
            en_label = "🟢 Активировать"
        else:
            en_label = "🔴 Деактивировать"
        kb.add(B(en_label, callback_data=f"{_CBT.LIST_PROMOS}_toggle:{code}"))
        kb.add(B(
            f"✏️ Скидка [{pm['discount']}%]",
            callback_data=f"{_CBT.LIST_PROMOS}_discount:{code}"
        ))
        if isinstance(pm["activations_left"], int):
            left_count = pm["activations_left"]
        else:
            left_count = sum(pm["activations_left"].values())
        kb.add(B(
            f"✏️ Активации [{left_count}]",
            callback_data=f"{_CBT.LIST_PROMOS}_activations:{code}"
        ))
        rem = int((pm["expiration"] - time.time()) // 86400) if pm["expiration"] > time.time() else 0
        kb.add(B(
            f"✏️ Срок [{rem} дн]",
            callback_data=f"{_CBT.LIST_PROMOS}_days:{code}"
        ))
        kb.add(B(
            f"✏️ Режим [{pm['mode']}]",
            callback_data=f"{_CBT.LIST_PROMOS}_mode:{code}"
        ))
        kb.add(B("🔑 Настройка доступа", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
        row = [B("⬅️ Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"),
            B("🗑️ Удалить", callback_data=f"{_CBT.DELETE_PROMO}:{code}")]
        kb.row(*row)
        en_str = "(деактивирован)" if not pm.get("enabled", True) else ""
        text = (f"📋 Промокод {code} {en_str}\n"
                f"Скидка: {pm['discount']}%\n"
                f"Осталось дней: {rem}\n"
                f"Режим: {pm['mode']}")
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_toggle_promo(c: CallbackQuery):
        code = c.data.split(":")[1]
        if code not in PROMOS:
            _safe_answer(c, "Нет кода.")
            return
        PROMOS[code]["enabled"] = not PROMOS[code].get("enabled", True)
        save_promos()
        handle_list_promos(c)


    def handle_delete_promo(c: CallbackQuery):
        code = c.data.split(":")[1]
        if code in PROMOS:
            del PROMOS[code]
            save_promos()
        handle_show_settings(c)


    def handle_edit_promo_discount(c: CallbackQuery):
        code = c.data.split(":")[1]
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        msg = tg.bot.send_message(
            c.message.chat.id,
            "Введите скидку (0..100):",
            reply_markup=kb
        )
        tg.set_state(c.message.chat.id, msg.id, c.from_user.id,
                    _CBT.TEXT_EDIT, {"key": "discount", "promo_name": code})
        tg.bot.answer_callback_query(c.id)


    def handle_edit_promo_activations(c: CallbackQuery):
        code = c.data.split(":")[1]
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        msg = tg.bot.send_message(
            c.message.chat.id,
            "Введите кол-во активаций (int):",
            reply_markup=kb
        )
        tg.set_state(c.message.chat.id, msg.id, c.from_user.id,
                    _CBT.TEXT_EDIT, {"key": "activations", "promo_name": code})
        tg.bot.answer_callback_query(c.id)


    def handle_edit_promo_days(c: CallbackQuery):
        code = c.data.split(":")[1]
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        msg = tg.bot.send_message(
            c.message.chat.id,
            "Введите срок (дни), 0 => истекает сейчас:",
            reply_markup=kb
        )
        tg.set_state(c.message.chat.id, msg.id, c.from_user.id,
                    _CBT.TEXT_EDIT, {"key": "days", "promo_name": code})
        tg.bot.answer_callback_query(c.id)


    def handle_edit_promo_mode(c: CallbackQuery):
        code = c.data.split(":")[1]
        if code not in PROMOS:
            _safe_answer(c, "Нет кода.")
            return
        pm = PROMOS[code]
        promo_idx = list(PROMOS.keys()).index(code)
        kb = K()
        kb.add(B(
            f"{'✅' if pm['mode'] == 'Общий' else '⬜️'} Общий",
            callback_data=f"{_CBT.LIST_PROMOS_MODE_SET}:{promo_idx}:all"
        ))
        kb.add(B(
            f"{'✅' if pm['mode'] == 'Только для покупателя' else '⬜️'} Только для покупателя",
            callback_data=f"{_CBT.LIST_PROMOS_MODE_SET}:{promo_idx}:buyer"
        ))
        kb.add(B(
            f"{'✅' if pm['mode'] == 'Только по доступу' else '⬜️'} Только по доступу",
            callback_data=f"{_CBT.LIST_PROMOS_MODE_SET}:{promo_idx}:access"
        ))
        kb.add(B("⬅️ Назад", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        cardinal.telegram.bot.edit_message_text(
            "Выберите режим:", c.message.chat.id, c.message.id, reply_markup=kb
        )
        _safe_answer(c)


    def handle_on_edit_promo_mode(c: CallbackQuery):
        parts = c.data.split(":")
        if len(parts) < 3:
            _safe_answer(c, "Некорректные данные.")
            return
        idx_str, mode_key = parts[1], parts[2]
        promo_keys = list(PROMOS.keys())
        try:
            idx = int(idx_str)
            code = promo_keys[idx]
        except (ValueError, IndexError):
            _safe_answer(c, "Нет кода.")
            return
        mode = MODE_KEY_TO_NAME.get(mode_key, mode_key)
        pm = PROMOS[code]
        pm["mode"] = mode
        if mode == "Общий" and isinstance(pm["activations_left"], dict):
            total = sum(pm["activations_left"].values())
            pm["activations_left"] = total
        elif mode in ["Только для покупателя", "Только по доступу"] and isinstance(pm["activations_left"], int):
            cnt = pm["activations_left"]
            pm["activations_left"] = {"default": cnt}
            if mode == "Только по доступу":
                pm["access"] = {}
        save_promos()
        kb = K()
        kb.add(B("⬅️ Назад", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
        cardinal.telegram.bot.send_message(c.message.chat.id, f"✅ Режим {code} теперь {mode}!", reply_markup=kb)
        _safe_answer(c)


    def handle_edit_field(msg: Message):
        st = tg.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            tg.bot.reply_to(msg, "❌ Состояние не найдено.")
            return
        data = st["data"]
        code = data["promo_name"]
        key = data["key"]
        if code not in PROMOS:
            tg.bot.reply_to(msg, "Нет такого кода!")
            tg.clear_state(msg.chat.id, msg.from_user.id)
            return
        try:
            val = int((msg.text or "").strip())
            if key == "discount":
                if not (0 <= val <= 100):
                    raise ValueError("Скидка 0..100!")
                PROMOS[code]["discount"] = val
            elif key == "activations":
                if val < 0:
                    raise ValueError("Активаций не может быть <0!")
                mo = PROMOS[code]["mode"]
                if mo == "Общий":
                    PROMOS[code]["activations_left"] = val
                else:
                    if isinstance(PROMOS[code]["activations_left"], dict):
                        newd = {}
                        for k2 in PROMOS[code]["activations_left"].keys():
                            newd[k2] = val
                        if mo == "Только для покупателя" and "default" not in newd:
                            newd["default"] = val
                        PROMOS[code]["activations_left"] = newd
            elif key == "days":
                if val < 0:
                    raise ValueError("Срок не может быть <0!")
                PROMOS[code]["expiration"] = int(time.time()) + val * 86400
            save_promos()
            kb = K()
            kb.add(B("⬅️ Назад", callback_data=f"{_CBT.LIST_PROMOS}:{code}"))
            tg.bot.reply_to(msg, "✅ Обновлено!", reply_markup=kb)
        except ValueError as ve:
            tg.bot.reply_to(msg, f"❌ {ve}")
        tg.clear_state(msg.chat.id, msg.from_user.id)


    def handle_access_menu(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        code = c.data.split(":")[1]
        if code not in PROMOS:
            _safe_answer(c, "Нет кода")
            return
        p = PROMOS[code]
        kb = K()
        kb.add(B("➕ Добавить пользователя", callback_data=f"{_CBT.ACCESS_ADD}:{code}"))
        for username, acts in p.get("access", {}).items():
            label = f"{username} ({acts} activ)"
            kb.add(B(label, callback_data=f"{_CBT.ACCESS_USER}:{code}:{username}"))
        row = [B("⬅️ Назад", callback_data=f"{_CBT.LIST_PROMOS}:{code}")]
        kb.row(*row)
        text = "🔑 Настройка доступа:\nНажмите на пользователя, чтобы изменить или удалить."
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_access_add(c: CallbackQuery):
        code = c.data.split(":")[1]
        if code not in PROMOS:
            _safe_answer(c, "Нет кода.")
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
        m = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            "Введите ник для выдачи доступа:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(
            c.message.chat.id, m.id, c.from_user.id,
            f"{_CBT.ACCESS_ADD}_nick", {"promo_code": code}
        )
        _safe_answer(c)


    def handle_on_access_add_nick(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ Состояние не найдено.")
            return
        code = st["data"]["promo_code"]
        nick = (message.text or "").strip()
        if not nick or ":" in nick:
            cardinal.telegram.bot.reply_to(message, "❌ Некорректный ник.")
            return
        if code not in PROMOS:
            cardinal.telegram.bot.reply_to(message, "Нет кода.")
            cardinal.telegram.clear_state(message.chat.id, message.from_user.id)
            return
        p = PROMOS[code]
        if nick in p.get("access", {}):
            kb = K()
            kb.add(B("⬅️ Назад", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
            cardinal.telegram.bot.reply_to(message, "❌ Уже есть доступ!", reply_markup=kb)
            cardinal.telegram.clear_state(message.chat.id, message.from_user.id)
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
        mm = cardinal.telegram.bot.send_message(
            message.chat.id,
            f"Введите кол-во активаций для {nick}:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(
            message.chat.id, mm.id, message.from_user.id,
            f"{_CBT.ACCESS_ADD}_activ",
            {"promo_code": code, "nick": nick}
        )


    def handle_on_access_add_activ(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ no state")
            return
        data = st["data"]
        code = data["promo_code"]
        nick = data["nick"]
        try:
            val = int((message.text or "").strip())
            if val < 0:
                raise ValueError("не может быть <0")
            kb = K()
            kb.add(B("✖️ Отмена", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
            mm = cardinal.telegram.bot.send_message(
                message.chat.id,
                f"Введите срок (дни) для {nick}, 0 => бессрочно:",
                reply_markup=kb
            )
            cardinal.telegram.set_state(
                message.chat.id, mm.id, message.from_user.id,
                f"{_CBT.ACCESS_ADD}_expr",
                {"promo_code": code, "nick": nick, "activations": val}
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(message, f"❌ {ve}")


    def handle_on_access_add_expr(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ no state")
            return
        data = st["data"]
        code = data["promo_code"]
        nick = data["nick"]
        acts = data["activations"]
        if code not in PROMOS:
            cardinal.telegram.bot.reply_to(message, "нет кода")
            cardinal.telegram.clear_state(message.chat.id, message.from_user.id)
            return
        try:
            dd = int((message.text or "").strip())
            if dd < 0:
                raise ValueError("не может быть <0")
            ex_ts = 9999999999 if dd == 0 else time.time() + dd * 86400
            p = PROMOS[code]
            if "access" not in p:
                p["access"] = {}
            p["access"][nick] = acts
            if not isinstance(p["activations_left"], dict):
                p["activations_left"] = {}
            p["activations_left"][nick] = acts
            if "user_expirations" not in p:
                p["user_expirations"] = {}
            p["user_expirations"][nick] = ex_ts
            save_promos()
            kb = K()
            kb.add(B("⬅️ Меню доступа", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
            cardinal.telegram.bot.reply_to(
                message,
                f"✅ {acts} активаций для {nick}, срок {dd if dd > 0 else '∞'} дн",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(message, f"❌ {ve}")
        cardinal.telegram.clear_state(message.chat.id, message.from_user.id)


    def handle_access_user(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        _, code, nick = c.data.split(":", 2)
        if code not in PROMOS:
            _safe_answer(c, "нет кода")
            return
        p = PROMOS[code]
        if nick not in p.get("access", {}):
            _safe_answer(c, "нет такого пользователя")
            return
        acts = p["access"][nick]
        exps = p.get("user_expirations", {})
        ts = exps.get(nick, 9999999999)
        days_left = int((ts - time.time()) // 86400) if ts > time.time() else 0
        kb = K()
        kb.add(B(
            f"✏️ Кол-во активаций [{acts}]",
            callback_data=f"{_CBT.ACCESS_USER_EDIT_ACTIV}:{code}:{nick}"
        ))
        kb.add(B(
            f"✏️ Срок [{days_left} дн]",
            callback_data=f"{_CBT.ACCESS_USER_EDIT_EXPIRATION}:{code}:{nick}"
        ))
        row = []
        row.append(B("⬅️ Назад", callback_data=f"{_CBT.ACCESS_MENU}:{code}"))
        row.append(B("🗑️ Удалить доступ", callback_data=f"{_CBT.ACCESS_USER_REMOVE}:{code}:{nick}"))
        kb.row(*row)
        txt = f"🔑 {nick}:\nАктиваций: {acts}, Срок: {days_left} дн"
        cardinal.telegram.bot.edit_message_text(txt, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_access_user_edit_activ(c: CallbackQuery):
        _, code, nick = c.data.split(":", 2)
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.ACCESS_USER}:{code}:{nick}"))
        m = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            f"Введите кол-во активаций для {nick}:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(
            c.message.chat.id, m.id, c.from_user.id,
            _CBT.ACCESS_USER_EDIT_ACTIV, {"promo_code": code, "nick": nick}
        )
        _safe_answer(c)


    def handle_on_access_user_edit_activ(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ no state")
            return
        data = st["data"]
        code = data["promo_code"]
        nick = data["nick"]
        if code not in PROMOS:
            cardinal.telegram.bot.reply_to(message, "нет кода.")
            cardinal.telegram.clear_state(message.chat.id, message.from_user.id)
            return
        try:
            val = int((message.text or "").strip())
            if val < 0:
                raise ValueError("can't <0")
            p = PROMOS[code]
            p["access"][nick] = val
            if not isinstance(p["activations_left"], dict):
                p["activations_left"] = {}
            p["activations_left"][nick] = val
            save_promos()
            kb = K()
            kb.add(B("⬅️ Назад", callback_data=f"{_CBT.ACCESS_USER}:{code}:{nick}"))
            cardinal.telegram.bot.reply_to(
                message,
                f"✅ Установлено {val} активаций для {nick}.",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(message, f"❌ {ve}")
        cardinal.telegram.clear_state(message.chat.id, message.from_user.id)


    def handle_access_user_edit_expiration(c: CallbackQuery):
        _, code, nick = c.data.split(":", 2)
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.ACCESS_USER}:{code}:{nick}"))
        m = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            f"Введите срок (дни) для {nick}, 0 => истекает сейчас:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(
            c.message.chat.id, m.id, c.from_user.id,
            _CBT.ACCESS_USER_EDIT_EXPIRATION, {"promo_code": code, "nick": nick}
        )
        _safe_answer(c)


    def handle_on_access_user_edit_expr(message: Message):
        st = cardinal.telegram.get_state(message.chat.id, message.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(message, "❌ no state")
            return
        data = st["data"]
        code = data["promo_code"]
        nick = data["nick"]
        if code not in PROMOS:
            cardinal.telegram.bot.reply_to(message, "нет кода.")
            cardinal.telegram.clear_state(message.chat.id, message.from_user.id)
            return
        try:
            dd = int((message.text or "").strip())
            if dd < 0:
                raise ValueError("не может быть <0")
            ex_ts = time.time() + dd * 86400 if dd > 0 else time.time() - 1
            p = PROMOS[code]
            if "user_expirations" not in p:
                p["user_expirations"] = {}
            p["user_expirations"][nick] = ex_ts
            save_promos()
            kb = K()
            kb.add(B("⬅️ Назад", callback_data=f"{_CBT.ACCESS_USER}:{code}:{nick}"))
            cardinal.telegram.bot.reply_to(message, f"✅ Срок {dd} дн для {nick}", reply_markup=kb)
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(message, f"❌ {ve}")
        cardinal.telegram.clear_state(message.chat.id, message.from_user.id)


    def handle_access_user_remove(c: CallbackQuery):
        _, code, nick = c.data.split(":", 2)
        if code not in PROMOS:
            _safe_answer(c, "нет кода")
            return
        p = PROMOS[code]
        if nick in p.get("access", {}):
            del p["access"][nick]
        if isinstance(p["activations_left"], dict) and nick in p["activations_left"]:
            del p["activations_left"][nick]
        if "user_expirations" in p and nick in p["user_expirations"]:
            del p["user_expirations"][nick]
        save_promos()
        _safe_answer(c, f"✅ Доступ {nick} удалён!")
        handle_access_menu(c)


    def handle_show_bonus_menu(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        kb = K()
        numeric_rules = sorted(
            ((k, v) for k, v in BONUSES.items()
            if k.isdigit() and "purchases_required" in v and "discount" in v and "days" in v),
            key=lambda x: int(x[0])
        )
        text = "🎁 Бонусные правила:\n\n"
        if numeric_rules:
            for rid, rd in numeric_rules:
                pr = rd["purchases_required"]
                disc = rd["discount"]
                dd = rd["days"]
                kb.add(B(
                    f"#{rid}: {pr} пок, {disc}%, {dd} дн",
                    callback_data=f"{_CBT.BONUS_LIST}:{rid}"
                ))
        else:
            text += "(нет правил)"
        kb.add(B("➕ Добавить", callback_data=f"{_CBT.BONUS_CREATE}:"))
        kb.add(B("⬅️ Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
        cardinal.telegram.bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_create_bonus(c: CallbackQuery):
        if not c.message:
            return
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.BONUS_MENU}:"))
        msg = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            "Шаг 1/3: Введите кол-во покупок (например 5):",
            reply_markup=kb
        )
        cardinal.telegram.set_state(c.message.chat.id, msg.id, c.from_user.id, _CBT.BONUS_CREATE_PURCHASES, {})
        _safe_answer(c)


    def handle_on_bonus_create_purchases(msg: Message):
        st = cardinal.telegram.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(msg, "❌ state not found")
            return
        try:
            pr = int((msg.text or "").strip())
            if pr <= 0:
                raise ValueError("покупок >0!")
            data = {"purchases_required": pr}
            cardinal.telegram.set_state(
                msg.chat.id, msg.id, msg.from_user.id,
                _CBT.BONUS_CREATE_DISCOUNT, data
            )
            kb = K()
            kb.add(B("✖️ Отмена", callback_data=f"{_CBT.BONUS_MENU}:"))
            cardinal.telegram.bot.reply_to(
                msg,
                "Шаг 2/3: Введите скидку (0..100), например 10:",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(msg, f"❌ {ve}")


    def handle_on_bonus_create_discount(msg: Message):
        st = cardinal.telegram.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(msg, "❌ state not found")
            return
        data = st["data"]
        try:
            disc = int((msg.text or "").strip())
            if not (0 <= disc <= 100):
                raise ValueError("Скидка 0..100")
            data["discount"] = disc
            cardinal.telegram.set_state(
                msg.chat.id, msg.id, msg.from_user.id,
                _CBT.BONUS_CREATE_DAYS, data
            )
            kb = K()
            kb.add(B("✖️ Отмена", callback_data=f"{_CBT.BONUS_MENU}:"))
            cardinal.telegram.bot.reply_to(
                msg,
                "Шаг 3/3: Введите срок (дн), 0 => бессрочно.",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(msg, f"❌ {ve}")


    def handle_on_bonus_create_days(msg: Message):
        st = cardinal.telegram.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(msg, "❌ state not found.")
            return
        data = st["data"]
        try:
            dd = int((msg.text or "").strip())
            if dd < 0:
                raise ValueError("не может быть <0")
            pr = data["purchases_required"]
            disc = data["discount"]
            keys = [int(k) for k in BONUSES.keys() if k.isdigit()]
            new_id = (max(keys) + 1) if keys else 1
            BONUSES[str(new_id)] = {
                "purchases_required": pr,
                "discount": disc,
                "days": dd
            }
            save_bonuses()
            kb = K()
            kb.add(B("⬅️ Назад", callback_data=f"{_CBT.BONUS_MENU}:"))
            cardinal.telegram.bot.reply_to(
                msg,
                f"✅ Создано правило #{new_id}. {pr} покупок => {disc}%, срок {dd} дн.",
                reply_markup=kb
            )
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(msg, f"❌ {ve}")
        cardinal.telegram.clear_state(msg.chat.id, msg.from_user.id)


    def handle_list_bonuses(c: CallbackQuery):
        if not c.message:
            return
        tg.clear_state(c.message.chat.id, c.from_user.id)
        rid = c.data.split(":")[1]
        if rid not in BONUSES:
            _safe_answer(c, "нет такого правила")
            return
        rd = BONUSES[rid]
        if not all(x in rd for x in ["purchases_required", "discount", "days"]):
            _safe_answer(c, "правило некорректно")
            return
        kb = K()
        kb.add(B(
            f"✏️ Покупок [{rd['purchases_required']}]",
            callback_data=f"{_CBT.BONUS_EDIT}:purchases:{rid}"
        ))
        kb.add(B(
            f"✏️ Скидка [{rd['discount']}%]",
            callback_data=f"{_CBT.BONUS_EDIT}:discount:{rid}"
        ))
        kb.add(B(
            f"✏️ Срок [{rd['days']} дн]",
            callback_data=f"{_CBT.BONUS_EDIT}:days:{rid}"
        ))
        row = []
        row.append(B("⬅️ Назад", callback_data=f"{_CBT.BONUS_MENU}:"))
        row.append(B("🗑️ Удалить", callback_data=f"{_CBT.BONUS_DELETE}:{rid}"))
        kb.row(*row)
        txt = (f"🎁 Правило #{rid}:\n"
            f"Покупок: {rd['purchases_required']}\n"
            f"Скидка: {rd['discount']}%\n"
            f"Срок: {rd['days']} дн")
        cardinal.telegram.bot.edit_message_text(txt, c.message.chat.id, c.message.id, reply_markup=kb)
        _safe_answer(c)


    def handle_edit_bonus(c: CallbackQuery):
        _, fld, rid = c.data.split(":")
        placeholders = {
            "purchases": "новое кол-во покупок (>0)",
            "discount": "новую скидку (0..100)",
            "days": "новый срок (дн), 0 => бессрочно"
        }
        kb = K()
        kb.add(B("✖️ Отмена", callback_data=f"{_CBT.BONUS_LIST}:{rid}"))
        m = cardinal.telegram.bot.send_message(
            c.message.chat.id,
            f"Введите {placeholders[fld]}:",
            reply_markup=kb
        )
        cardinal.telegram.set_state(c.message.chat.id, m.id, c.from_user.id, _CBT.BONUS_EDIT_FIELD, {"rule_id": rid, "field": fld})
        _safe_answer(c)


    def handle_on_edit_bonus(msg: Message):
        st = cardinal.telegram.get_state(msg.chat.id, msg.from_user.id)
        if not st:
            cardinal.telegram.bot.reply_to(msg, "❌ state not found")
            return
        data = st["data"]
        rid = data["rule_id"]
        fld = data["field"]
        if rid not in BONUSES:
            cardinal.telegram.bot.reply_to(msg, "нет правила.")
            cardinal.telegram.clear_state(msg.chat.id, msg.from_user.id)
            return
        try:
            val = int((msg.text or "").strip())
            if fld == "purchases":
                if val <= 0:
                    raise ValueError("должно быть >0")
                BONUSES[rid]["purchases_required"] = val
            elif fld == "discount":
                if not (0 <= val <= 100):
                    raise ValueError("0..100")
                BONUSES[rid]["discount"] = val
            elif fld == "days":
                if val < 0:
                    raise ValueError("не может быть <0!")
                BONUSES[rid]["days"] = val
            save_bonuses()
            kb = K()
            row = []
            row.append(B("⬅️ Назад", callback_data=f"{_CBT.BONUS_LIST}:{rid}"))
            kb.row(*row)
            cardinal.telegram.bot.reply_to(msg, "✅ Обновлено!", reply_markup=kb)
        except ValueError as ve:
            cardinal.telegram.bot.reply_to(msg, f"❌ {ve}")
        cardinal.telegram.clear_state(msg.chat.id, msg.from_user.id)


    def handle_delete_bonus(c: CallbackQuery):
        rid = c.data.split(":")[1]
        if rid in BONUSES:
            del BONUSES[rid]
            save_bonuses()
        handle_show_bonus_menu(c)

    # Регистрируем хендлеры телеграм-меню (весь код выше)
    tg.cbq_handler(handle_show_settings, lambda c: f"{CBT.PLUGIN_SETTINGS}:{UUID}" in c.data)

    def _cb_func(start):
        return lambda c: c.data.startswith(start)

    def _state(state):
        return lambda m: tg.check_state(m.chat.id, m.from_user.id, state)

    tg.cbq_handler(handle_ignore_menu, _cb_func(f"{_CBT.IGNORE_MENU}:"))
    tg.cbq_handler(handle_ignore_menu_nicks, lambda c: c.data == "IGNORE_menu_nicks")
    tg.cbq_handler(handle_ignore_lots_menu, lambda c: c.data == "IGNORE_menu_lots")
    tg.cbq_handler(handle_ignore_add, _cb_func(f"{_CBT.IGNORE_ADD}:"))
    tg.msg_handler(handle_on_ignore_add, func=_state(_CBT.IGNORE_ADD))
    tg.cbq_handler(handle_ignore_remove_nick, _cb_func(f"{_CBT.IGNORE_REMOVE_NICK}:"))
    tg.cbq_handler(handle_ignore_lots_add, _cb_func(f"{_CBT.IGNORE_LOTS_ADD}:"))
    tg.msg_handler(handle_on_ignore_lots_add, func=_state(_CBT.IGNORE_LOTS_ADD))
    tg.cbq_handler(handle_ignore_lots_remove, _cb_func(f"{_CBT.IGNORE_LOTS_REMOVE_ID}:"))

    tg.cbq_handler(handle_bonus_codes_menu, lambda c: c.data.startswith(f"{_CBT.BONUS_CODES}:") and not c.data.startswith(
                       f"{_CBT.BONUS_CODES_PROMO}:"))
    tg.cbq_handler(handle_bonus_code_promo_menu, _cb_func(f"{_CBT.BONUS_CODES_PROMO}:"))

    tg.cbq_handler(handle_create_promo, _cb_func(f"{_CBT.CREATE_PROMO}:"))
    tg.msg_handler(handle_on_create_promo_name, func=_state(_CBT.CREATE_PROMO_NAME))
    tg.msg_handler(handle_on_create_promo_discount, func=_state(_CBT.CREATE_PROMO_DISCOUNT))

    tg.cbq_handler(handle_list_promos, lambda c: c.data.startswith(f"{_CBT.LIST_PROMOS}:") and "_toggle" not in c.data)
    tg.cbq_handler(handle_toggle_promo, _cb_func(f"{_CBT.LIST_PROMOS}_toggle:"))
    tg.cbq_handler(handle_delete_promo, _cb_func(f"{_CBT.DELETE_PROMO}:"))
    tg.cbq_handler(handle_edit_promo_discount, _cb_func(f"{_CBT.LIST_PROMOS}_discount:"))
    tg.cbq_handler(handle_edit_promo_activations, _cb_func(f"{_CBT.LIST_PROMOS}_activations:"))
    tg.cbq_handler(handle_edit_promo_days, _cb_func(f"{_CBT.LIST_PROMOS}_days:"))
    tg.cbq_handler(handle_edit_promo_mode, _cb_func(f"{_CBT.LIST_PROMOS}_mode:"))
    tg.cbq_handler(handle_on_edit_promo_mode, _cb_func(f"{_CBT.LIST_PROMOS_MODE_SET}:"))
    tg.msg_handler(handle_edit_field, func=_state(_CBT.TEXT_EDIT))

    tg.cbq_handler(handle_access_menu, _cb_func(f"{_CBT.ACCESS_MENU}:"))
    tg.cbq_handler(handle_access_add, _cb_func(f"{_CBT.ACCESS_ADD}:"))
    tg.msg_handler(handle_on_access_add_nick, func=_state(f"{_CBT.ACCESS_ADD}_nick"))
    tg.msg_handler(handle_on_access_add_activ, func=_state(f"{_CBT.ACCESS_ADD}_activ"))
    tg.msg_handler(handle_on_access_add_expr, func=_state(f"{_CBT.ACCESS_ADD}_expr"))
    tg.cbq_handler(handle_access_user, _cb_func(f"{_CBT.ACCESS_USER}:"))
    tg.cbq_handler(handle_access_user_edit_activ, _cb_func(f"{_CBT.ACCESS_USER_EDIT_ACTIV}:"))
    tg.msg_handler(handle_on_access_user_edit_activ, func=_state(f"{_CBT.ACCESS_USER_EDIT_ACTIV}"))
    tg.cbq_handler(handle_access_user_edit_expiration, _cb_func(f"{_CBT.ACCESS_USER_EDIT_EXPIRATION}:"))
    tg.msg_handler(handle_on_access_user_edit_expr, func=_state(f"{_CBT.ACCESS_USER_EDIT_EXPIRATION}"))
    tg.cbq_handler(handle_access_user_remove, _cb_func(f"{_CBT.ACCESS_USER_REMOVE}:"))

    tg.cbq_handler(handle_show_bonus_menu, _cb_func(f"{_CBT.BONUS_MENU}:"))
    tg.cbq_handler(handle_create_bonus, _cb_func(f"{_CBT.BONUS_CREATE}:"))
    tg.msg_handler(handle_on_bonus_create_purchases, func=_state(_CBT.BONUS_CREATE_PURCHASES))
    tg.msg_handler(handle_on_bonus_create_discount, func=_state(_CBT.BONUS_CREATE_DISCOUNT))
    tg.msg_handler(handle_on_bonus_create_days, func=_state(_CBT.BONUS_CREATE_DAYS))
    tg.cbq_handler(handle_list_bonuses, _cb_func(f"{_CBT.BONUS_LIST}:"))
    tg.cbq_handler(handle_edit_bonus, _cb_func(f"{_CBT.BONUS_EDIT}:"))
    tg.msg_handler(handle_on_edit_bonus, func=_state(_CBT.BONUS_EDIT_FIELD))
    tg.cbq_handler(handle_delete_bonus, _cb_func(f"{_CBT.BONUS_DELETE}:"))

    log(f"Плагин инициализирован (v{VERSION}), UUID={UUID}")


BIND_TO_PRE_INIT = [init]
BIND_TO_NEW_MESSAGE = [on_new_funpay_message]
BIND_TO_NEW_ORDER = [handle_new_order]
BIND_TO_ORDER_STATUS_CHANGED = [handle_order_status_changed]
BIND_TO_DELETE = None
