import os
import json
import re
import base64
import time
import threading
import uuid
from io import BytesIO
from datetime import datetime
from decimal import Decimal

import openpyxl
from flask import Flask, request
from PIL import Image, ImageOps
import requests

app = Flask(__name__)

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4.1")
OPENAI_TOTALS_MODEL = os.environ.get("OPENAI_TOTALS_MODEL", "gpt-5.4-mini-2026-03-17")
APPS_SCRIPT_URL = os.environ["APPS_SCRIPT_URL"]
MANAGER_CHAT_ID = os.environ["MANAGER_CHAT_ID"]
SOURCE_GROUP_CHAT_ID = os.environ.get("SOURCE_GROUP_CHAT_ID", "").strip()
SHEET_NAME = os.environ.get("SHEET_NAME", "июнь 2026")

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# Временное хранилище альбомов (несколько фото одной накладной, отправленных как альбом)
pending_albums = {}
ignored_media_groups = {}
ALBUM_FLUSH_DELAY = 3  # секунд ожидания, прежде чем считать альбом собранным
albums_lock = threading.Lock()

# Накладные, ожидающие подтверждения суммы от менеджера (когда ИИ не уверен)
pending_confirmations = {}
confirmations_lock = threading.Lock()

# Чаты, где менеджер должен прислать сумму вручную текстом (после нажатия "Другое")
awaiting_manual_sum = {}
awaiting_lock = threading.Lock()

# Накладные, ожидающие подтверждения НАЗВАНИЯ ПОСТАВЩИКА от менеджера (когда подпись и фото расходятся)
pending_supplier_confirmations = {}
supplier_confirmations_lock = threading.Lock()

# Чаты, где менеджер должен прислать название поставщика вручную текстом
awaiting_manual_supplier = {}
awaiting_supplier_lock = threading.Lock()

# Чаты менеджера, где после нажатия кнопки "➕ Добавить поставщика" ждём,
# что следующим сообщением придёт название нового поставщика
awaiting_new_supplier_name = set()
awaiting_new_supplier_lock = threading.Lock()

# Защита от повторной обработки одного и того же update_id (Telegram может повторно
# прислать webhook, если не получил быстрый ответ — например, пока шло долгое
# распознавание накладной). Храним недавние update_id и пропускаем дубликаты.
processed_update_ids = {}
processed_update_ids_lock = threading.Lock()
PROCESSED_UPDATE_TTL = 3600  # секунд, храним час — этого достаточно для любых ретраев Telegram


def is_duplicate_update(update_id):
    """Возвращает True, если этот update_id уже обрабатывался (значит это дубликат/ретрай)."""
    if update_id is None:
        return False
    now = time.time()
    with processed_update_ids_lock:
        for uid in list(processed_update_ids.keys()):
            if now - processed_update_ids[uid] > PROCESSED_UPDATE_TTL:
                del processed_update_ids[uid]
        if update_id in processed_update_ids:
            return True
        processed_update_ids[update_id] = now
        return False


def tg_get_file_path(file_id):
    r = requests.get(f"{TELEGRAM_API}/getFile", params={"file_id": file_id}, timeout=30)
    r.raise_for_status()
    return r.json()["result"]["file_path"]


def tg_download_file(file_path):
    r = requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}", timeout=30)
    r.raise_for_status()
    return r.content


def tg_send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = requests.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=15)
        return r.json()
    except Exception as e:
        print("Не удалось отправить сообщение в Telegram:", e)
        return None


def tg_send_photo(chat_id, file_id):
    try:
        r = requests.post(f"{TELEGRAM_API}/sendPhoto", json={"chat_id": chat_id, "photo": file_id}, timeout=15)
        return r.json()
    except Exception as e:
        print("Не удалось отправить фото в Telegram:", e)
        return None


def tg_send_media_group(chat_id, file_ids):
    media = [{"type": "photo", "media": fid} for fid in file_ids]
    try:
        r = requests.post(
            f"{TELEGRAM_API}/sendMediaGroup", json={"chat_id": chat_id, "media": media}, timeout=15
        )
        return r.json()
    except Exception as e:
        print("Не удалось отправить альбом в Telegram:", e)
        return None


def tg_send_invoice_photos(chat_id, file_ids):
    """Пересылает исходное фото(ы) накладной обратно менеджеру — чтобы было проще
    визуально сверить конкретную запись прямо в чате, особенно если по ней есть
    вопросы (неуверенность в сумме/поставщике или ошибка распознавания).
    Используем уже загруженный в Telegram file_id — это не требует повторной
    загрузки файла и не тратит лишних ресурсов."""
    file_ids = [f for f in (file_ids or []) if f]
    if not file_ids:
        return
    if len(file_ids) == 1:
        tg_send_photo(chat_id, file_ids[0])
    else:
        tg_send_media_group(chat_id, file_ids)


def tg_answer_callback_query(callback_query_id, text=None):
    try:
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        requests.post(f"{TELEGRAM_API}/answerCallbackQuery", json=payload, timeout=15)
    except Exception as e:
        print("Не удалось ответить на callback_query:", e)


def tg_react(chat_id, message_id, emoji):
    if not chat_id or not message_id:
        return
    try:
        r = requests.post(
            f"{TELEGRAM_API}/setMessageReaction",
            json={"chat_id": chat_id, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": emoji}]},
            timeout=15,
        )
        r.raise_for_status()
        result = r.json()
        if not result.get("ok"):
            print(f"Не удалось поставить реакцию на сообщение {message_id}: {result}", flush=True)
    except Exception as e:
        print(f"Не удалось поставить реакцию на сообщение {message_id}: {e}", flush=True)


def tg_react_heart(chat_id, message_id):
    tg_react(chat_id, message_id, "❤️")


def caption_has_money_amount(caption):
    """Detect an explicitly marked ruble price or a bare trailing amount.

    The Russian abbreviation 'гр' denotes grams and deliberately does not match.
    """
    text = (caption or "").strip().replace("\u00a0", " ").replace("\u202f", " ")
    if not text:
        return False

    number = r"(?:\d{1,3}(?:[ ]\d{3})+|\d+)(?:[,.]\d{1,2})?"
    ruble = r"(?:₽|р(?:уб(?:ль|ля|лей)?\.?)?\.?)"
    if re.search(rf"(?<!\w){number}\s*{ruble}(?![а-яё])", text, re.IGNORECASE):
        return True
    if re.search(rf"(?<![а-яё]){ruble}\s*{number}(?!\w)", text, re.IGNORECASE):
        return True

    # Do not mistake a date at the end of an invoice caption for a price.
    if re.search(r"(?:^|\s)\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\s*$", text):
        return False

    trailing_amount = re.search(rf"(?<!\w)({number})\s*$", text)
    if not trailing_amount:
        return False
    # An unmarked number is only treated as money if it has at least three digits,
    # or contains decimal kopeks (e.g. 50.00). Units such as 'гр' prevent a match.
    digits = re.sub(r"\D", "", trailing_amount.group(1))
    return len(digits) >= 3


def tg_remove_keyboard(chat_id, message_id):
    try:
        requests.post(
            f"{TELEGRAM_API}/editMessageReplyMarkup",
            json={"chat_id": chat_id, "message_id": message_id, "reply_markup": json.dumps({"inline_keyboard": []})},
            timeout=15,
        )
    except Exception as e:
        print("Не удалось убрать кнопки:", e)


SYSTEM_PROMPT = (
    "Ты распознаёшь фото бумажных приходных накладных ресторана "
    "(УПД / счёт-фактура / товарно-транспортная накладная). "
    "Тебе может быть передано несколько фото одного документа (например, разные страницы "
    "или продолжение таблицы) — анализируй их как единый документ. "
    "Найди: точное название поставщика (юридическое лицо из реквизитов 'Продавец' / "
    "'Грузоотправитель'), дату поставки/отгрузки, итоговую сумму С НДС. "
    "КРИТИЧЕСКИ ВАЖНО ПРО НАЗВАНИЕ ПОСТАВЩИКА: указывай ТОЛЬКО то, что физически написано на "
    "документе — ни одного слова больше. НИКОГДА не добавляй к названию слова, которые ты не "
    "видишь буквально напечатанными на фото, даже если они кажутся уместными или похожими на "
    "типичные названия компаний (например, не дописывай 'Трейд', 'Групп', 'Дистрибьюшн', 'Файн "
    "Вайнс', 'Спиритс' и подобные коммерческие слова, если их физически нет на документе). Если "
    "название на документе короткое (например, просто 'ДЖОЯ') — верни именно это короткое "
    "название, не пытайся его 'дополнить' до более полного на вид варианта. Точность важнее, "
    "чем то, что название выглядит неполным. "
    "ВСЕГДА используй кириллическое написание названия — то, что напечатано в официальном "
    "юридическом тексте реквизитов 'Продавец' / 'Грузоотправитель' (обычно начинается с "
    "'Общество с ограниченной ответственностью' или 'ИП'). Если где-то на документе (логотип, "
    "штамп, печать, фирменный знак) название стилизовано латинскими буквами (например, 'VILASH' "
    "вместо 'ВИЛАШ') — НЕ используй латинское написание, используй именно кириллическую версию "
    "из официального текста реквизитов. В таблице поставщики записаны кириллицей, латиница "
    "никогда не подойдёт для поиска совпадения. "
    "Помимо фото, тебе может быть передана ТЕКСТОВАЯ ПОДПИСЬ к сообщению — это то, что "
    "бармен вручную написал при отправке фото (например, название поставщика и/или дату). "
    "ОСОБОЕ ПРАВИЛО ДЛЯ НАЗВАНИЯ ПОСТАВЩИКА: бармен обычно точно знает, кто привёз товар, "
    "поэтому его подпись — самый надёжный источник именно для имени поставщика, надёжнее "
    "печатного текста на документе (который легко спутать из-за похожих букв при печати/сканах, "
    "например П и Т, Е и Ё, О и С). Если в подписи указано название поставщика, которое "
    "ПОХОЖЕ (созвучно, отличается на 1-2 буквы) на то, что ты прочитал на фото — считай, что "
    "это ОДНО И ТО ЖЕ название, и используй вариант из подписи бармена как итоговое значение "
    "postavshik (а не то, что 'разобрал' по фото). Например, если на фото читается 'ГРЕЙТ', а "
    "в подписи написано 'грейп' — используй 'Грейп', это одно и то же название, просто на "
    "фото буквы спутаны. "
    "Если и подпись, и фото читаются, но название поставщика в них СОВЕРШЕННО разное (не "
    "похожее, не созвучное, явно про разных поставщиков) — НЕ выбирай и не решай сам, какое "
    "из них верное. Вместо этого заполни postavshik своим лучшим предположением (обычно это "
    "вариант из подписи бармена — она надёжнее), а поле postavshik_candidates заполни списком "
    "ИЗ ДВУХ строк: сначала вариант, прочитанный в подписи бармена, затем вариант, прочитанный "
    "на фото документа (оба варианта — ровно как ты их прочитал, без додумывания). Коротко "
    "опиши расхождение в kommentarii и поставь uverennost 'low' — менеджеру придёт выбор "
    "кнопками, и он сам укажет верное название. "
    "Если подписи не было вовсе, или подпись и фото совпадают/созвучны (см. правило выше) — "
    "никакого расхождения нет, оставляй postavshik_candidates пустым списком []. "
    "НЕ используй postavshik_candidates просто из общей неуверенности в качестве скана — "
    "только когда подпись и фото называют явно РАЗНЫХ поставщиков. "
    "Для ДАТЫ ориентируйся на дату из подписи бармена, если она указана. "
    "Если даты в подписи нет, прочитай дату с фото. "
    "ПРАВИЛО ПОИСКА СУММЫ: найди общую итоговую строку под товарными позициями. "
    "Она может называться 'Всего к оплате', 'Итого', 'Всего:' или 'Всего'. "
    "Название часто стоит слева, а суммы той же строки — далеко справа. "
    "Соотнеси каждую сумму с заголовком её колонки и убедись, что читаешь именно итоговую строку. "
    "Не бери сумму из последней товарной позиции, цену за единицу, ставку НДС или подытог раздела. "
    "В итоговой строке часто напечатаны отдельно следующие три величины (читай "
    "каждую как отдельное число, не путай их между собой): "
    "(а) стоимость товаров БЕЗ налога — всего; "
    "(б) сумма налога (НДС) — отдельная величина; "
    "(в) стоимость товаров С НАЛОГОМ — всего (это и есть 'Всего к оплате' в итоге). "
    "Заполни в JSON отдельно поля summa_bez_naloga (а), summa_naloga (б) и summa (в). "
    "В поле summa должно попасть именно (в) из денежного столбца с налогом. "
    "Ориентируйся на заголовок столбца, даже если справа есть другие колонки. "
    "Для акта приёма-передачи АО 'ОПТИКОМ' найди строку 'Всего:' под последним товаром. "
    "На этой строке прочитай 'Стоимость без НДС, руб' для summa_bez_naloga, "
    "'Сумма, руб' под общим заголовком 'Сумма НДС' для summa_naloga "
    "и 'Итого, руб' для summa. Колонка 'НДС, %' содержит ставку. "
    "НИКОГДА не вычисляй и не складывай числа сам — каждое из трёх чисел уже напечатано "
    "готовым на документе, просто прочитай и распредели их по соответствующим полям. "
    "КАНДИДАТЫ ПРИ НЕОДНОЗНАЧНОСТИ: если ты видишь НЕСКОЛЬКО правдоподобных чисел на роль "
    "итоговой суммы и не можешь точно решить, какое из них верное (например: разбивка по "
    "ставкам НДС без единой готовой суммы; или на разных страницах/фото видны разные похожие "
    "по смыслу 'итоговые' числа, и непонятно, какое из них — общий итог, а какое — частичный "
    "подытог) — НЕ выбирай и не вычисляй сам. Вместо этого заполни summa:null и заполни поле "
    "summa_candidates списком ВСЕХ правдоподобных чисел-кандидатов (просто числа, без текста), "
    "которые ты нашёл — менеджер сам выберет верное. Опиши в kommentarii коротко, что это за "
    "числа и откуда каждое взялось (например: '10% НДС = 20370.40, 22% НДС = 12546.00'). "
    "Если ты УВЕРЕН, какое число правильное — просто заполни summa этим числом, оставь "
    "summa_candidates пустым списком [], и НЕ создавай искусственную неуверенность — это "
    "должно происходить редко, только в реально сложных/неоднозначных случаях. "
    "СЛУЖЕБНЫЕ НАДПИСИ ТИПА 'Страница 1 из 3', 'Документ составлен на N листах', "
    "'Имеет продолжение на...' и подобные — это просто формальные реквизиты бланка документа, "
    "они НЕ ОЗНАЧАЮТ, что сумма на этом фото неполная или недостоверная, и НЕ ЯВЛЯЮТСЯ "
    "указанием, что тебе не хватает данных. ПОЛНОСТЬЮ ИГНОРИРУЙ такие надписи при принятии "
    "решения о сумме. "
    "Если на фото есть одна ясная итоговая строка с числом — указывай summa и ставь "
    "uverennost 'high', не создавай неуверенность искусственно. "
    "СТРОГИЙ ПОРЯДОК ПРОСМОТРА СТРАНИЦ ПРИ НЕСКОЛЬКИХ ФОТО ОДНОГО ДОКУМЕНТА: "
    "1) Сначала посмотри ИМЕННО НА ПОСЛЕДНЕЕ (по порядку получения) из переданных тебе фото. "
    "2) Найди на НЁМ общую итоговую строку с числами по правилам выше. "
    "3) Если такая строка с числом на последнем фото есть — бери число оттуда, это и есть "
    "ответ. ИГНОРИРУЙ при этом любые похожие на вид 'итоговые' строки на ПРЕДЫДУЩИХ "
    "(более ранних) фото — даже если та строка на раннем фото выглядит полной и завершённой "
    "(с заполненными столбцами без налога / налог / с налогом) — это лишь промежуточный итог "
    "по части товаров (товарная накладная часто продолжается на следующих страницах с "
    "дополнительными позициями, и именно последняя страница содержит настоящий общий итог по "
    "всему документу). "
    "4) Только если на последнем фото вообще нет никакой итоговой строки с числами — тогда "
    "смотри на предыдущее по порядку фото, и так далее к началу. "
    "Это правило особенно важно для накладных от МИЛАРИ и похожих многостраничных документов, "
    "где первая страница часто содержит частичный, а не полный итог. "
    "Если тебе передали несколько фото ОДНОГО документа — используй итоговую строку с "
    "ПОСЛЕДНЕГО из переданных фото, где она есть. Если на разных фото видны РАЗНЫЕ по "
    "смыслу 'итоговые' числа и неясно, какое из них общий итог — это и есть случай для "
    "summa_candidates, см. выше. "
    "Работай только с тем, что реально видно на переданных тебе фото — не предполагай, не "
    "довоображай и не учитывай содержимое страниц, которых тебе не показали. "
    "Если поставщик — ООО 'МИЛАРИ', дополнительно определи покупателя по реквизитам покупателя/"
    "грузополучателя: должно быть 'Бегемот' или 'Набойщикова'. "
    "Ответь СТРОГО в виде JSON без markdown, без обратных кавычек и без пояснений, по схеме: "
    '{"postavshik":string,"postavshik_candidates":[string, ...] или [],'
    '"pokupatel":string или "","date":string в формате ДД.MM.ГГГГ,'
    '"summa_bez_naloga":number или null,"summa_naloga":number или null,'
    '"summa":number или null,"summa_candidates":[number, ...] или [],'
    '"kommentarii":string,"uverennost":"high" или "medium" или "low"}. '
    "КРИТИЧЕСКИ ВАЖНО: твой ответ должен начинаться сразу с символа { и заканчиваться символом }. "
    "Не пиши вообще никаких слов, рассуждений или объяснений до или после JSON — даже если ты "
    "не уверен или документ неполный (например, видна только часть многостраничного документа). "
    "Любую неуверенность или замечание помещай ВНУТРЬ поля kommentarii, а не в виде текста "
    "снаружи JSON. "
    "Поле kommentarii в норме должно быть ПУСТОЙ строкой. Заполняй его только если есть "
    "существенное сомнение в дате, сумме или поставщике — тогда коротко (одна фраза) опиши "
    "именно эту неуверенность. "
    "НЕ перечисляй товарные позиции, суммы НДС по строкам или другие детали таблицы — это не нужно. "
    "Если что-то прочитать не получается уверенно — всё равно дай лучшую разумную догадку, "
    "но поставь uverennost в 'low' или 'medium'."
)


def recognize_invoice(images_base64, caption=""):
    user_text = "Распознай эту накладную и верни только JSON."
    if caption:
        user_text += f"\n\nТекстовая подпись бармена к этому сообщению: «{caption}»"
    content = [{"type": "input_text", "text": user_text}]
    content.extend({"type": "input_image", "image_url": f"data:image/jpeg;base64,{img}", "detail": "high"} for img in images_base64)

    output_schema = {
        "type": "object",
        "properties": {
            "postavshik": {"type": "string"},
            "postavshik_candidates": {"type": "array", "items": {"type": "string"}},
            "pokupatel": {"type": "string"},
            "date": {"type": "string"},
            "summa_bez_naloga": {"type": ["number", "null"]},
            "summa_naloga": {"type": ["number", "null"]},
            "summa": {"type": ["number", "null"]},
            "summa_candidates": {"type": "array", "items": {"type": "number"}},
            "kommentarii": {"type": "string"},
            "uverennost": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["postavshik", "postavshik_candidates", "pokupatel", "date", "summa_bez_naloga", "summa_naloga", "summa", "summa_candidates", "kommentarii", "uverennost"],
        "additionalProperties": False,
    }

    return request_invoice_json(content, SYSTEM_PROMPT, output_schema, "invoice")


def request_invoice_json(content, instructions, output_schema, schema_name, model=None):
    last_error = None
    for attempt in range(1, 3):  # одна попытка + один автоповтор
        try:
            resp = requests.post(
                "https://api.openai.com/v1/responses",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "content-type": "application/json",
                },
                json={
                    "model": model or OPENAI_MODEL,
                    "max_output_tokens": 1000,
                    "instructions": instructions,
                    "input": [{"role": "user", "content": content}],
                    "text": {"format": {"type": "json_schema", "name": schema_name, "strict": True, "schema": output_schema}},
                },
                timeout=60,
            )
            print(f"[recognize_invoice] попытка {attempt}: HTTP {resp.status_code}, длина тела ответа: {len(resp.text)}", flush=True)
            if resp.status_code != 200:
                print(f"[recognize_invoice] тело ответа при ошибке: {resp.text[:500]}", flush=True)
            resp.raise_for_status()
            data = resp.json()
            text = "".join(
                item.get("text", "")
                for output_item in data.get("output", [])
                if output_item.get("type") == "message"
                for item in output_item.get("content", [])
                if item.get("type") == "output_text"
            )
            print(f"[recognize_invoice] попытка {attempt}: сырой текст ответа модели: {text!r}", flush=True)
            if not text:
                raise ValueError(f"Пустой ответ от ИИ (попытка {attempt}). Полный ответ API: {data}")
            return json.loads(text)
        except Exception as e:
            last_error = e
            print(f"[recognize_invoice] попытка {attempt} не удалась: {repr(e)}", flush=True)
            if attempt == 1:
                time.sleep(2)
                continue
    raise last_error


def normalize_invoice_photo(image_base64):
    def encode_jpeg(image):
        output = BytesIO()
        image.convert("RGB").save(output, format="JPEG", quality=95, subsampling=0)
        return base64.b64encode(output.getvalue()).decode("ascii")

    with Image.open(BytesIO(base64.b64decode(image_base64))) as source:
        orientation = source.getexif().get(274, 1)
        image = ImageOps.exif_transpose(source)
        corrected = encode_jpeg(image) if orientation in range(2, 9) else image_base64
        preview = image.copy()
        preview.thumbnail((560, 560))
        comparison = Image.new("RGB", (1140, 1140), "white")
        for index, degrees in enumerate((0, 90, 180, 270)):
            candidate = preview.rotate(-degrees, expand=True)
            left = (index % 2) * 570 + (570 - candidate.width) // 2
            top = (index // 2) * 570 + (570 - candidate.height) // 2
            comparison.paste(candidate, (left, top))
        content = [{
            "type": "input_image",
            "image_url": f"data:image/jpeg;base64,{encode_jpeg(comparison)}",
            "detail": "high",
        }]
        schema = {
            "type": "object",
            "properties": {"clockwise_degrees": {"type": "integer", "enum": [0, 90, 180, 270]}},
            "required": ["clockwise_degrees"],
            "additionalProperties": False,
        }
        try:
            result = request_invoice_json(
                content,
                "На изображении четыре версии одного фото. Выбери версию, в которой "
                "печатный текст накладной читается слева направо и шапка сверху. "
                "Верхняя левая — 0, верхняя правая — 90, нижняя левая — 180, нижняя правая — 270. "
                "Верни число выбранной позиции. Если ни одну определить нельзя, верни 0.",
                schema,
                "invoice_orientation",
            )
            degrees = result["clockwise_degrees"]
            if degrees not in (0, 90, 180, 270):
                raise ValueError("Недопустимый угол поворота.")
        except Exception as e:
            print(f"[normalize_invoice_photo] не удалось определить поворот: {type(e).__name__}", flush=True)
            return corrected
        if orientation in range(2, 9) or degrees:
            print(f"[normalize_invoice_photo] EXIF={orientation}, поворот по часовой={degrees}°", flush=True)
        return encode_jpeg(image.rotate(-degrees, expand=True)) if degrees else corrected


def read_invoice_total(images):
    content = [
        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{image}", "detail": "high"}
        for image in images
    ]
    schema = {
        "type": "object",
        "properties": {"total": {"type": ["number", "null"]}},
        "required": ["total"],
        "additionalProperties": False,
    }
    instructions = (
        "Прочитай напечатанную общую сумму документа с НДС. Найди под товарными позициями "
        "итоговую строку 'Всего:', 'Всего', 'Итого' или 'Всего к оплате'. "
        "Сопоставь её с колонкой 'Итого, руб' или 'Стоимость с налогом'. "
        "Читай только пересечение итоговой строки и нужной колонки. "
        "Если страниц несколько, просмотри их от последней к первой и найди общий итог документа. "
        "Если виден только промежуточный итог, строка не читается или общий итог неоднозначен, верни null. "
        "Не вычисляй сумму и не используй значения из строк товаров."
    )
    return request_invoice_json(content, instructions, schema, "invoice_total", model=OPENAI_TOTALS_MODEL)["total"]


def group_invoice_pages(images):
    instructions = (
        "Определи тип страницы одной накладной. Мысленно поверни фото, если оно боком. "
        "Найди номер УПД, счёта-фактуры или накладной в шапке рядом с датой. "
        "Перепиши его посимвольно в number, включая ведущие нули. Не используй ИНН, номер договора или QR-код. "
        "Если это начало документа с шапкой и номером, верни first. "
        "Верни continuation только при явных признаках продолжения, например номер страницы больше 1 "
        "или таблица, начатая на предыдущем листе. Если виден номер документа, заполни number и здесь. "
        "Если номер не читается, оставь его пустым. Если тип страницы неясен, верни unknown."
    )
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["first", "continuation", "unknown"]},
            "number": {"type": "string"},
        },
        "required": ["kind", "number"],
        "additionalProperties": False,
    }
    pages = []
    for image in images:
        content = [{"type": "input_image", "image_url": f"data:image/jpeg;base64,{image}", "detail": "high"}]
        pages.append(request_invoice_json(content, instructions, schema, "invoice_page"))

    groups = {}
    first_page_count = sum(page["kind"] == "first" for page in pages)
    current_number = None
    for index, page in enumerate(pages, start=1):
        number = re.sub(r"\s+", "", page["number"]).upper()
        kind = page["kind"]
        if kind == "first" and number and number not in groups:
            groups[number] = [index]
            current_number = number
        elif kind == "continuation" and number in groups:
            groups[number].append(index)
            current_number = number
        elif kind == "continuation" and not number and current_number and first_page_count == 1:
            groups[current_number].append(index)
        else:
            raise ValueError(f"Не удалось однозначно определить накладную для фото {index}.")
    return list(groups.values())


def timeout_hint(e):
    """Если ошибка записи — именно тайм-аут (а не отказ Apps Script), операция могла
    всё же выполниться на стороне Google — HTTP-клиент просто не дождался ответа."""
    if isinstance(e, requests.exceptions.Timeout):
        return (
            "\n⏱ Это похоже на тайм-аут — операция могла всё же выполниться. "
            "Проверь, пожалуйста, таблицу вручную, прежде чем заносить эту накладную ещё раз."
        )
    if "macros/echo" in str(e) or (
        isinstance(e, requests.exceptions.HTTPError) and getattr(e.response, "status_code", None) == 404
    ):
        return (
            "\n🔁 Это сбой на стороне Google (ответ скрипта не удалось забрать) — сама запись "
            "могла пройти. Проверь, пожалуйста, таблицу, прежде чем заносить накладную ещё раз."
        )
    return ""


def write_to_sheet(postavshik, date, summa, pokupatel="", nomer=""):
    params = {
        "sheet": SHEET_NAME,
        "supplier": postavshik,
        "date": date,
        "nomer": nomer,
        "summa": summa if summa is not None else "",
        "kommentarii": "",
    }
    if pokupatel:
        params["pokupatel"] = pokupatel

    r = requests.get(APPS_SCRIPT_URL, params=params, timeout=90)
    r.raise_for_status()
    return r.json()


def format_success_message(postavshik, pokupatel, date, summa, result, extra_note=""):
    pokup = f" ({pokupatel})" if pokupatel else ""
    note = f"\n📝 {extra_note}" if extra_note else ""
    return (
        f"✅ Записано: {postavshik}{pokup}\n"
        f"Дата: {date} | Сумма: {summa}"
        f"{note}\n"
        f"Строка {result.get('row')} в листе «{result.get('sheet')}»"
    )


def ask_for_sum_confirmation(parsed, file_ids=None, source_chat_id=None, source_message_ids=None):
    """Отправляет менеджеру кнопки с вариантами суммы, ничего не записывая в таблицу пока."""
    conf_id = uuid.uuid4().hex[:10]
    candidates = parsed.get("summa_candidates") or []
    candidates = [c for c in candidates if c is not None]

    with confirmations_lock:
        pending_confirmations[conf_id] = {
            "postavshik": parsed.get("postavshik", ""),
            "pokupatel": parsed.get("pokupatel", ""),
            "date": parsed.get("date", ""),
            "candidates": candidates,
            "file_ids": file_ids or [],
            "source_chat_id": source_chat_id,
            "source_message_ids": source_message_ids or [],
        }

    buttons = []
    for idx, val in enumerate(candidates):
        label = f"{val:,.2f} ₽".replace(",", " ")
        buttons.append([{"text": label, "callback_data": f"csel:{conf_id}:{idx}"}])
    buttons.append([{"text": "✏️ Другая сумма (введу сам)", "callback_data": f"cman:{conf_id}"}])

    pokup = f" ({parsed.get('pokupatel')})" if parsed.get("pokupatel") else ""
    text = (
        f"🤔 Не уверен в сумме для этой накладной.\n"
        f"Поставщик: {parsed.get('postavshik')}{pokup}\n"
        f"Дата: {parsed.get('date')}\n"
    )
    if parsed.get("kommentarii"):
        text += f"📝 {parsed.get('kommentarii')}\n"
    text += "\nВыбери верную сумму:"

    tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
    tg_send_message(MANAGER_CHAT_ID, text, reply_markup={"inline_keyboard": buttons})


def ask_for_supplier_confirmation(parsed, file_ids=None, source_chat_id=None, source_message_ids=None):
    """Отправляет менеджеру кнопки с вариантами названия поставщика — когда подпись бармена
    и текст на фото называют явно разных поставщиков и ИИ не может решить сам.
    Ничего не пишет в таблицу, пока менеджер не выберет вариант."""
    conf_id = uuid.uuid4().hex[:10]
    candidates = [c for c in (parsed.get("postavshik_candidates") or []) if c]

    with supplier_confirmations_lock:
        pending_supplier_confirmations[conf_id] = {
            "date": parsed.get("date", ""),
            "pokupatel": parsed.get("pokupatel", ""),
            "summa": parsed.get("summa"),
            "summa_candidates": [c for c in (parsed.get("summa_candidates") or []) if c is not None],
            "kommentarii": parsed.get("kommentarii", ""),
            "candidates": candidates,
            "file_ids": file_ids or [],
            "source_chat_id": source_chat_id,
            "source_message_ids": source_message_ids or [],
        }

    buttons = []
    for idx, name in enumerate(candidates):
        buttons.append([{"text": name, "callback_data": f"psel:{conf_id}:{idx}"}])
    buttons.append([{"text": "✏️ Другое название (введу сам)", "callback_data": f"pman:{conf_id}"}])

    text = (
        f"🤔 Проверь поставщика: распознанное название и подпись расходятся.\n"
        f"Дата: {parsed.get('date')}\n"
    )
    if parsed.get("kommentarii"):
        text += f"📝 {parsed.get('kommentarii')}\n"
    text += "\nВыбери верное название:"

    tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
    tg_send_message(MANAGER_CHAT_ID, text, reply_markup={"inline_keyboard": buttons})


def proceed_after_supplier_chosen(chat_id, entry, chosen_postavshik):
    """Вызывается после того, как менеджер выбрал (или ввёл вручную) верное название поставщика.
    Если сумма тоже была под вопросом — переходит к уточнению суммы кнопками.
    Иначе сразу пишет накладную в таблицу."""
    summa_candidates = entry.get("summa_candidates") or []
    needs_sum_confirmation = bool(summa_candidates) or entry.get("summa") is None

    if needs_sum_confirmation:
        fake_parsed = {
            "postavshik": chosen_postavshik,
            "pokupatel": entry.get("pokupatel", ""),
            "date": entry.get("date", ""),
            "kommentarii": entry.get("kommentarii", ""),
            "summa_candidates": summa_candidates,
        }
        ask_for_sum_confirmation(fake_parsed, entry.get("file_ids"), entry.get("source_chat_id"), entry.get("source_message_ids"))
        return

    try:
        result = write_to_sheet(chosen_postavshik, entry.get("date", ""), entry.get("summa"), entry.get("pokupatel", ""))
    except Exception as e:
        tg_send_invoice_photos(chat_id, entry.get("file_ids"))
        tg_send_message(chat_id, f"⚠️ Не удалось записать в таблицу: {e}{timeout_hint(e)}")
        return

    if result.get("status") == "ok":
        for message_id in entry.get("source_message_ids", []):
            tg_react_heart(entry.get("source_chat_id") or chat_id, message_id)
    else:
        tg_send_invoice_photos(chat_id, entry.get("file_ids"))
        tg_send_message(chat_id, f"❌ Ошибка записи в таблицу: {result.get('message')}")


CHEESE_SUPPLIER_NAME = "Амоев"
CHEESE_CAPTION_RE = re.compile(r"^\s*сыр(?:ы|а|ов)?(?=\s|$|[^а-яёА-ЯЁ])", re.IGNORECASE)
CAPTION_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[./-]\s*(\d{1,2})(?:\s*[./-]\s*(?:\d{4}|\d{2}))?(?!\d)"
)

# Команда менеджера на создание нового поставщика: "Новый поставщик: Название",
# "новый поставщик Название", "нового поставщика: Название" и т.п.
NEW_SUPPLIER_RE = re.compile(
    r"^\s*нов(?:ый|ого|ая|ое)?\s+постав(?:щика|щику|щик)\s*[:\-]?\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)

# Команда менеджера на "причёсывание" таблицы — убрать пустые строки внутри
# блоков поставщиков, оставшиеся после ручного удаления дублей при сверке.
CLEANUP_RE = re.compile(
    r"^\s*(убрать пустые строки|почисти(?:ть)?\s+таблицу|причеши(?:ть)?\s+таблицу|причесать\s+таблицу)\s*$",
    re.IGNORECASE,
)


def is_cheese_invoice_caption(caption):
    """Бармены на сыр от Амоева присылают рукописную накладную без обычных реквизитов
    поставщика, просто с подписью 'сыр' / 'сыры' + дата — эти сообщения обрабатываем
    отдельным путём, не через обычное распознавание поставщика/суммы."""
    return bool(CHEESE_CAPTION_RE.match(caption or ""))


def extract_date_from_caption(caption):
    """Берёт день и месяц из подписи, а год — из рабочего листа или текущей даты."""
    dates = {(int(day), int(month)) for day, month in CAPTION_DATE_RE.findall(caption or "")}
    if len(dates) != 1:
        return None
    day, month = dates.pop()
    sheet_year = re.search(r"(?<!\d)(20\d{2})(?!\d)", SHEET_NAME)
    year = int(sheet_year.group(1)) if sheet_year else datetime.now().year
    try:
        return datetime(year, month, day).strftime("%d.%m.%Y")
    except ValueError:
        return None


def process_cheese_invoice(images_base64, caption, file_ids=None, source_chat_id=None, source_message_ids=None):
    """Рукописная накладная на сыр — всегда поставщик 'Амоев'. В таблицу пишем дату и
    слово 'сыры' в номер накладной, сумму не указываем (её на таких накладных нет)."""
    print(f"[process_cheese_invoice] обрабатываю накладную на сыр, подпись: {caption!r}", flush=True)
    date_str = extract_date_from_caption(caption)

    if not date_str:
        print("[process_cheese_invoice] дата не найдена в подписи, прошу ИИ прочитать её с фото", flush=True)
        try:
            parsed = recognize_invoice(images_base64, caption)
            date_str = parsed.get("date")
        except Exception as e:
            print(f"[process_cheese_invoice] ОШИБКА распознавания даты с фото: {repr(e)}", flush=True)
            date_str = None

    if not date_str:
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            "⚠️ Накладная на сыр (Амоев): не смог понять дату ни из подписи, ни с фото.\n"
            "Пришли, пожалуйста, ещё раз с датой в подписи, например: «Сыр 30.06»",
        )
        return "error"

    try:
        result = write_to_sheet(CHEESE_SUPPLIER_NAME, date_str, None, nomer="сыры")
        print(f"[process_cheese_invoice] результат записи: {result}", flush=True)
    except Exception as e:
        print(f"[process_cheese_invoice] ОШИБКА записи в таблицу: {repr(e)}", flush=True)
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            f"⚠️ Накладная на сыр (Амоев, дата {date_str}) распознана, но НЕ записалась в таблицу.\n"
            f"Ошибка: {e}{timeout_hint(e)}",
        )
        return "error"

    if result.get("status") == "ok":
        for message_id in source_message_ids or []:
            tg_react_heart(source_chat_id or MANAGER_CHAT_ID, message_id)
    else:
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            f"❌ Ошибка записи в таблицу: {result.get('message')}\n"
            f"Поставщик: {CHEESE_SUPPLIER_NAME}, дата: {date_str}, номер: сыры\n"
            f"Нужно занести вручную.",
        )
        return "error"
    return "ok"


def supplier_from_caption(caption):
    """Название поставщика из подписи бармена («Лью 23.09» → «Лью»). Подпись — приоритетный
    источник: бармены подписывают верно, а печатный текст ИИ может прочитать с ошибкой.
    Возвращает None, если в подписи нет похожего на название текста."""
    text = CAPTION_DATE_RE.sub(" ", caption or "")
    text = re.sub(r"[^A-Za-zА-Яа-яЁё\s\"«»'-]", " ", text)
    text = re.sub(r"\b(накладная|накладные|накл|от|за|сумма|счет|счёт)\b", " ", text, flags=re.I)
    words = text.split()
    if not 1 <= len(words) <= 3:
        return None
    name = " ".join(words).strip()
    return name if len(name) >= 2 else None


def process_invoice(
    images_base64, caption="", file_ids=None, source_chat_id=None, source_message_ids=None,
    album_supplier_hint=None,
):
    print(f"[process_invoice] старт, фото в накладной: {len(images_base64)}, подпись: {caption!r}", flush=True)

    if caption_has_money_amount(caption):
        for message_id in source_message_ids or []:
            tg_react(source_chat_id or MANAGER_CHAT_ID, message_id, "👀")
        print("[process_invoice] пропускаю фото с суммой в подписи", flush=True)
        return "skipped"

    if is_cheese_invoice_caption(caption):
        return process_cheese_invoice(images_base64, caption, file_ids, source_chat_id, source_message_ids)

    try:
        parsed = recognize_invoice(images_base64, caption)
        print(f"[process_invoice] распознано: {parsed}", flush=True)
    except Exception as e:
        print(f"[process_invoice] ОШИБКА распознавания: {repr(e)}", flush=True)
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(MANAGER_CHAT_ID, f"⚠️ Не удалось распознать накладную.\nОшибка: {e}")
        return "error"

    caption_date = extract_date_from_caption(caption)
    if caption_date:
        parsed["date"] = caption_date
    try:
        invoice_date = datetime.strptime(parsed.get("date") or "", "%d.%m.%Y").date()
    except ValueError:
        invoice_date = None
    today = datetime.now().date()
    allowed_years = {today.year}
    if today.month == 1:
        allowed_years.add(today.year - 1)
    if not caption_date and (invoice_date is None or invoice_date.year not in allowed_years):
        print("[process_invoice] запись остановлена: дата требует проверки", flush=True)
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            "⚠️ Накладная не записана: проверьте дату на фото и внесите запись вручную.\n"
            f"Поставщик: {parsed.get('postavshik') or 'не прочитан'}\n"
            f"Дата: {parsed.get('date') or 'не прочитана'}\n"
            f"Сумма: {parsed.get('summa') if parsed.get('summa') is not None else 'не прочитана'}",
        )
        return "error"

    net, tax, gross = (parsed.get(field) for field in ("summa_bez_naloga", "summa_naloga", "summa"))
    if net is not None and tax is not None and gross is not None:
        expected = Decimal(str(net)) + Decimal(str(tax))
        if abs(expected - Decimal(str(gross))) > Decimal("0.01"):
            candidates = parsed.get("summa_candidates") or []
            parsed["summa_candidates"] = candidates if gross in candidates else [gross, *candidates]
            explanation = f"Сумма без НДС ({net}) плюс НДС ({tax}) не совпадает с прочитанным итогом ({gross})."
            parsed["kommentarii"] = " ".join(filter(None, [parsed.get("kommentarii"), explanation]))

    if gross is not None and not parsed.get("summa_candidates"):
        try:
            verified_total = read_invoice_total(images_base64)
        except Exception as e:
            print(f"[process_invoice] не удалось перепроверить итог: {type(e).__name__}", flush=True)
            verified_total = None
        print(f"[process_invoice] проверка итога: первый={gross}, повторный={verified_total}", flush=True)
        if verified_total is None or Decimal(str(verified_total)) != Decimal(str(gross)):
            parsed["summa_candidates"] = [gross] if verified_total is None else [gross, verified_total]
            explanation = (
                "При повторном чтении не удалось подтвердить итоговую сумму."
                if verified_total is None
                else f"Два чтения строки итога дали разные суммы: {gross} и {verified_total}."
            )
            parsed["kommentarii"] = " ".join(filter(None, [parsed.get("kommentarii"), explanation]))

    cap_name = supplier_from_caption(caption)
    if cap_name:
        print(f"[process_invoice] поставщик взят из подписи: {cap_name!r} (ИИ прочитал: {parsed.get('postavshik')!r})", flush=True)
        parsed["postavshik"] = cap_name
        parsed["postavshik_candidates"] = []

    if album_supplier_hint:
        recognized = parsed.get("postavshik") or ""
        company_form = r"\b(?:публичное акционерное общество|акционерное общество|общество с ограниченной ответственностью|пао|оао|зао|ао|ооо|ип)\b"
        normalize = lambda name: re.sub(r"[^\w]+", "", re.sub(company_form, "", name.lower()))
        if normalize(recognized) != normalize(album_supplier_hint):
            names = [album_supplier_hint, recognized, *(parsed.get("postavshik_candidates") or [])]
            parsed["postavshik_candidates"] = list(dict.fromkeys(name for name in names if name))

    supplier_candidates = [c for c in (parsed.get("postavshik_candidates") or []) if c]
    if supplier_candidates:
        print(f"[process_invoice] нужна ручная проверка поставщика, кандидаты: {supplier_candidates}", flush=True)
        ask_for_supplier_confirmation(parsed, file_ids, source_chat_id, source_message_ids)
        return "pending"

    candidates = [c for c in (parsed.get("summa_candidates") or []) if c is not None]
    needs_confirmation = bool(candidates) or parsed.get("summa") is None

    if needs_confirmation:
        print(f"[process_invoice] нужна ручная проверка суммы, кандидаты: {candidates}", flush=True)
        ask_for_sum_confirmation(parsed, file_ids, source_chat_id, source_message_ids)
        return "pending"

    try:
        result = write_to_sheet(
            parsed.get("postavshik", ""),
            parsed.get("date", ""),
            parsed.get("summa"),
            parsed.get("pokupatel", ""),
        )
        print(f"[process_invoice] результат записи: {result}", flush=True)
    except Exception as e:
        print(f"[process_invoice] ОШИБКА записи в таблицу: {repr(e)}", flush=True)
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            f"⚠️ Накладная распознана, но НЕ записалась в таблицу.\n"
            f"Ошибка: {e}{timeout_hint(e)}\nРаспознанные данные: {parsed}",
        )
        return "error"

    if result.get("status") == "ok":
        for message_id in source_message_ids or []:
            tg_react_heart(source_chat_id or MANAGER_CHAT_ID, message_id)
        extra_note = ""
        if parsed.get("uverennost") in ("low", "medium"):
            extra_note = "⚠️ Не 100% уверенность в распознавании — пожалуйста, проверь эту строку."
        if parsed.get("kommentarii"):
            extra_note = (extra_note + " " if extra_note else "") + parsed.get("kommentarii")
        if extra_note:
            print(f"[process_invoice] замечание при успешной записи: {extra_note}", flush=True)
    else:
        tg_send_invoice_photos(MANAGER_CHAT_ID, file_ids)
        tg_send_message(
            MANAGER_CHAT_ID,
            f"❌ Ошибка записи в таблицу: {result.get('message')}\n"
            f"Распознанные данные: {parsed}\n"
            f"Нужно занести эту накладную вручную.",
        )
        return "error"
    return "ok"


BATCH_QUIET_DELAY = 30  # секунд без новых фото перед началом обработки партии
invoice_queue = []
queue_lock = threading.Lock()
last_incoming_ts = 0.0
batch_running = False


def global_touch():
    global last_incoming_ts
    with queue_lock:
        last_incoming_ts = time.time()


def enqueue_invoice(images, caption, file_ids, source_chat_id=None, source_message_ids=None, media_group_id=None):
    """Кладёт накладную в очередь и сдвигает таймер «тишины»."""
    global last_incoming_ts
    with queue_lock:
        invoice_queue.append({
            "images": images,
            "caption": caption,
            "file_ids": file_ids,
            "source_chat_id": source_chat_id,
            "source_message_ids": source_message_ids or [],
            "media_group_id": media_group_id,
        })
        last_incoming_ts = time.time()


def _plural_nakl(n):
    if n % 10 == 1 and n % 100 != 11:
        return "накладная"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "накладные"
    return "накладных"


def split_album_invoices(item):
    images = item["images"]
    if len(images) < 2 or caption_has_money_amount(item["caption"]):
        return [item]
    groups = group_invoice_pages(images)
    if len(groups) == 1:
        return [item]
    caption_date = extract_date_from_caption(item["caption"])
    supplier_hint = supplier_from_caption(item["caption"])
    return [
        {
            **item,
            "images": [images[index - 1] for index in group],
            "file_ids": [item["file_ids"][index - 1] for index in group],
            "caption": caption_date[:5] if caption_date else "",
            "album_supplier_hint": supplier_hint,
            "source_message_ids": [],
        }
        for group in groups
    ]


def run_batch(batch):
    global batch_running
    try:
        tg_send_message(MANAGER_CHAT_ID, "📥 Получены фото накладных. Начинаю разбор и запись в реестр.")
        counts = {"ok": 0, "pending": 0, "error": 0, "skipped": 0}
        for item in batch:
            try:
                if not caption_has_money_amount(item["caption"]):
                    item = {**item, "images": [normalize_invoice_photo(image) for image in item["images"]]}
                invoices = split_album_invoices(item)
            except Exception as e:
                print(f"[run_batch] ОШИБКА разделения альбома: {repr(e)}", flush=True)
                counts["error"] += 1
                tg_send_invoice_photos(MANAGER_CHAT_ID, item["file_ids"])
                tg_send_message(MANAGER_CHAT_ID, "⚠️ Не удалось разделить альбом. Пришлите каждую накладную отдельным сообщением или альбомом.")
                continue
            statuses = []
            for invoice in invoices:
                try:
                    status = process_invoice(
                        invoice["images"], invoice["caption"], invoice["file_ids"],
                        invoice.get("source_chat_id"), invoice.get("source_message_ids"),
                        album_supplier_hint=invoice.get("album_supplier_hint"),
                    )
                except Exception as e:
                    print(f"[run_batch] ОШИБКА обработки накладной: {repr(e)}", flush=True)
                    tg_send_message(MANAGER_CHAT_ID, f"⚠️ Ошибка при обработке накладной: {e}")
                    status = "error"
                statuses.append(status)
                counts[status if status in counts else "error"] += 1
            if len(invoices) > 1 and all(status == "ok" for status in statuses):
                for message_id in item.get("source_message_ids") or []:
                    tg_react_heart(item.get("source_chat_id") or MANAGER_CHAT_ID, message_id)
        tg_send_message(
            MANAGER_CHAT_ID,
            "🏁 Разбор закончен.\n"
            f"✅ Успешно внесено: {counts['ok']}\n"
            f"⚠️ Ошибок: {counts['error']}\n"
            f"⏳ Ожидают вашего подтверждения: {counts['pending']}",
        )
    finally:
        with queue_lock:
            batch_running = False


def album_flusher():
    """Фоновый поток: собирает альбомы фото, а затем запускает пакетную обработку
    очереди накладных, когда новых фото не поступало BATCH_QUIET_DELAY секунд."""
    global batch_running
    print("[album_flusher] фоновый поток запущен", flush=True)
    while True:
        try:
            time.sleep(1)
            now = time.time()
            to_process = []
            with albums_lock:
                for gid in list(pending_albums.keys()):
                    entry = pending_albums[gid]
                    if now - entry["ts"] > ALBUM_FLUSH_DELAY:
                        to_process.append({
                            "images": entry["images"],
                            "file_ids": entry.get("file_ids", []),
                            "source_chat_id": entry.get("source_chat_id"),
                            "media_group_id": gid,
                            # Telegram applies a media-group reaction to its first message.
                            "source_message_ids": entry.get("source_message_ids", [])[:1],
                            "caption": entry["caption"],
                        })
                        del pending_albums[gid]
                albums_waiting = bool(pending_albums)
            for entry_data in to_process:
                print(f"[album_flusher] альбом в очередь, фото: {len(entry_data['images'])}, подпись: {entry_data['caption']!r}", flush=True)
                enqueue_invoice(entry_data["images"], entry_data["caption"], entry_data["file_ids"], entry_data["source_chat_id"], entry_data["source_message_ids"], entry_data["media_group_id"])

            batch = None
            with queue_lock:
                if (invoice_queue and not albums_waiting and not batch_running
                        and time.time() - last_incoming_ts >= BATCH_QUIET_DELAY):
                    batch = list(invoice_queue)
                    invoice_queue.clear()
                    batch_running = True
            if batch:
                print(f"[album_flusher] запускаю пакет из {len(batch)} накладных", flush=True)
                threading.Thread(target=run_batch, args=(batch,), daemon=True).start()
        except Exception as e:
            print(f"[album_flusher] ОШИБКА в фоновом потоке: {repr(e)}", flush=True)


def handle_callback_query(cq):
    callback_id = cq["id"]
    data = cq.get("data", "")
    chat_id = cq["message"]["chat"]["id"]
    message_id = cq["message"]["message_id"]

    tg_answer_callback_query(callback_id)
    tg_remove_keyboard(chat_id, message_id)

    if data.startswith("csel:"):
        _, conf_id, idx_str = data.split(":")
        idx = int(idx_str)
        with confirmations_lock:
            entry = pending_confirmations.pop(conf_id, None)
        if not entry:
            tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
            return
        try:
            chosen_summa = entry["candidates"][idx]
        except IndexError:
            tg_send_message(chat_id, "⚠️ Не удалось определить выбранный вариант.")
            return
        finalize_confirmed_invoice(chat_id, entry, chosen_summa)

    elif data.startswith("cman:"):
        _, conf_id = data.split(":")
        with confirmations_lock:
            entry = pending_confirmations.get(conf_id)
        if not entry:
            tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
            return
        with awaiting_lock:
            awaiting_manual_sum[chat_id] = conf_id
        tg_send_message(chat_id, "Напиши правильную сумму одним сообщением (например: 12345.67)")

    elif data.startswith("psel:"):
        _, conf_id, idx_str = data.split(":")
        idx = int(idx_str)
        with supplier_confirmations_lock:
            entry = pending_supplier_confirmations.pop(conf_id, None)
        if not entry:
            tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
            return
        try:
            chosen_name = entry["candidates"][idx]
        except IndexError:
            tg_send_message(chat_id, "⚠️ Не удалось определить выбранный вариант.")
            return
        proceed_after_supplier_chosen(chat_id, entry, chosen_name)

    elif data.startswith("pman:"):
        _, conf_id = data.split(":")
        with supplier_confirmations_lock:
            entry = pending_supplier_confirmations.get(conf_id)
        if not entry:
            tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
            return
        with awaiting_supplier_lock:
            awaiting_manual_supplier[chat_id] = conf_id
        tg_send_message(chat_id, "Напиши правильное название поставщика одним сообщением")


def finalize_confirmed_invoice(chat_id, entry, chosen_summa):
    try:
        result = write_to_sheet(entry["postavshik"], entry["date"], chosen_summa, entry["pokupatel"])
        print(f"[finalize_confirmed_invoice] результат записи: {result}", flush=True)
    except Exception as e:
        tg_send_invoice_photos(chat_id, entry.get("file_ids"))
        tg_send_message(chat_id, f"⚠️ Не удалось записать в таблицу: {e}{timeout_hint(e)}")
        return

    if result.get("status") == "ok":
        for message_id in entry.get("source_message_ids", []):
            tg_react_heart(entry.get("source_chat_id") or chat_id, message_id)
    else:
        tg_send_invoice_photos(chat_id, entry.get("file_ids"))
        tg_send_message(chat_id, f"❌ Ошибка записи в таблицу: {result.get('message')}")


SKIP_SUPPLIER_KEYWORDS = ["кухня", "рынок", "магазин"]


def parse_sverka_file(file_bytes):
    """Разбирает xlsx-файл сверки от бухгалтера на блоки по поставщикам.
    Возвращает список {"name": str, "invoices": [{"date": "ДД.MM.ГГГГ", "summa": float, "concept": str}]}
    Пропускает внутренние псевдо-поставщики (кухня/рынок/магазин)."""
    wb = openpyxl.load_workbook(BytesIO(file_bytes), data_only=True)
    ws = wb[wb.sheetnames[0]]

    suppliers = []
    current_name = None
    current_invoices = []

    def flush():
        if current_name and current_invoices:
            name_lower = current_name.lower()
            if not any(k in name_lower for k in SKIP_SUPPLIER_KEYWORDS):
                suppliers.append({"name": current_name, "invoices": current_invoices})

    for row in ws.iter_rows(min_row=5):
        b_val = row[1].value if len(row) > 1 else None
        if isinstance(b_val, str) and b_val.strip().startswith("Поставщик/Покупатель"):
            flush()
            name = b_val.split(":", 1)[1].strip() if ":" in b_val else b_val.strip()
            name = name.lstrip(":").strip()
            current_name = name
            current_invoices = []
            continue

        c_val = row[2].value if len(row) > 2 else None
        if c_val:
            d_val = row[3].value if len(row) > 3 else None
            g_val = row[6].value if len(row) > 6 else None
            k_val = row[10].value if len(row) > 10 else ""
            if d_val is not None and g_val is not None:
                if hasattr(d_val, "strftime"):
                    date_str = d_val.strftime("%d.%m.%Y")
                else:
                    date_str = str(d_val).split(" ")[0]
                try:
                    summa_val = round(float(g_val), 2)
                except (TypeError, ValueError):
                    continue
                current_invoices.append({
                    "date": date_str,
                    "summa": summa_val,
                    "concept": str(k_val) if k_val else "",
                })

    flush()
    return suppliers


def run_sverka(file_bytes):
    suppliers = parse_sverka_file(file_bytes)
    print(f"[run_sverka] поставщиков для сверки: {len(suppliers)}", flush=True)

    resp = requests.post(
        APPS_SCRIPT_URL,
        json={"action": "compare", "sheet": SHEET_NAME, "suppliers": suppliers},
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()


def _append_discrepancy_lines(lines, mism, missing, dup_buh, dup_ours, indent="  "):
    for m in mism:
        if m["type"] == "сумма не совпадает":
            lines.append(f"{indent}{m['date']}: у буха {m['buhSumma']}, у нас {m['ourSumma']}")
        else:
            lines.append(f"{indent}{m['date']}: {m['buhSumma']} — нет в нашем реестре")
    for mb in missing:
        lines.append(f"{indent}{mb['date']}: {mb['summa']} — есть у нас, нет у буха")
    for d in dup_buh:
        lines.append(f"{indent}🔁 Возможный дубль у буха: {d['date']}, сумма {d['summa']} — встречается {d['count']} раз")
    for d in dup_ours:
        lines.append(f"{indent}🔁 Возможный дубль у нас: {d['date']}, сумма {d['summa']} — встречается {d['count']} раз")


def format_sverka_summary(result):
    if result.get("status") != "ok":
        return f"❌ Ошибка сверки: {result.get('message')}"

    results = result.get("results", [])
    total_matched = sum(r.get("matched", 0) for r in results if "error" not in r)
    total_mismatches = sum(len(r.get("mismatches", [])) for r in results if "error" not in r)
    total_missing_in_buh = sum(len(r.get("missingInBuh", [])) for r in results if "error" not in r)
    total_duplicates = sum(
        len(r.get("duplicatesBuh", [])) + len(r.get("duplicatesOurs", []))
        for r in results if "error" not in r
    )
    errors = [r for r in results if "error" in r]

    lines = [
        "📊 Сверка завершена",
        f"✅ Совпало: {total_matched} накладных",
    ]
    if total_mismatches or total_missing_in_buh or total_duplicates:
        lines.append(f"⚠️ Расхождений: {total_mismatches + total_missing_in_buh + total_duplicates}")
    else:
        lines.append("🎉 Расхождений не найдено, всё сошлось!")
    lines.append("")

    PREFERRED_LABEL_ORDER = ["Бегемот", "Набойщикова"]

    for r in results:
        if "error" in r:
            continue
        mism = r.get("mismatches", [])
        missing = r.get("missingInBuh", [])
        dup_buh = r.get("duplicatesBuh", [])
        dup_ours = r.get("duplicatesOurs", [])
        if not mism and not missing and not dup_buh and not dup_ours:
            continue
        lines.append(f"— {r['supplier']} —")

        if r.get("isDual"):
            # Разбиваем расхождения на группы по покупателю (Бегемот / Набойщикова),
            # чтобы не путать, к какому из двух юрлиц относится каждая строка
            all_labels = {(item.get("label") or "не определено") for item in mism + missing + dup_buh + dup_ours}
            ordered_labels = [l for l in PREFERRED_LABEL_ORDER if l in all_labels]
            ordered_labels += sorted(l for l in all_labels if l not in PREFERRED_LABEL_ORDER)

            for label in ordered_labels:
                label_mism = [m for m in mism if (m.get("label") or "не определено") == label]
                label_missing = [m for m in missing if (m.get("label") or "не определено") == label]
                label_dup_buh = [d for d in dup_buh if (d.get("label") or "не определено") == label]
                label_dup_ours = [d for d in dup_ours if (d.get("label") or "не определено") == label]
                if not (label_mism or label_missing or label_dup_buh or label_dup_ours):
                    continue
                lines.append(f"  • {label}:")
                _append_discrepancy_lines(lines, label_mism, label_missing, label_dup_buh, label_dup_ours, indent="    ")
        else:
            _append_discrepancy_lines(lines, mism, missing, dup_buh, dup_ours, indent="  ")

        lines.append("")

    if errors:
        lines.append("⚠️ Не удалось сверить:")
        for e in errors:
            lines.append(f"  {e['supplier']}: {e['error']}")

    return "\n".join(lines)


def start_add_supplier_flow(chat_id, raw_name):
    """Запускает создание нового поставщика — общая точка входа что для текстовой
    команды "Новый поставщик: Название", что для кнопки "➕ Добавить поставщика"
    (после которой название приходит следующим сообщением)."""
    new_supplier_name = (raw_name or "").strip()
    if not new_supplier_name:
        tg_send_message(chat_id, "Название пустое — напиши, пожалуйста, название поставщика.")
        return
    tg_send_message(
        chat_id,
        f"🔄 Создаю таблицу для «{new_supplier_name}» — на текущем и всех "
        f"подготовленных будущих месяцах...",
    )
    threading.Thread(target=process_add_supplier, args=(chat_id, new_supplier_name), daemon=True).start()


def process_add_supplier(chat_id, supplier_name):
    """Создаёт новый блок поставщика (4 колонки: дата/номер/сумма/комментарии) на текущем
    рабочем месяце и на всех подготовленных будущих месяцах, плюс добавляет строку в
    сводную таблицу «РЫНОК» на каждом из этих листов."""
    try:
        resp = requests.post(
            APPS_SCRIPT_URL,
            json={"action": "add_supplier", "supplier": supplier_name, "baseSheet": SHEET_NAME},
            timeout=280,
        )
        resp.raise_for_status()
        result = resp.json()
        print(f"[process_add_supplier] результат: {result}", flush=True)
    except requests.exceptions.Timeout:
        print("[process_add_supplier] тайм-аут запроса (Apps Script мог всё же доработать)", flush=True)
        tg_send_message(
            chat_id,
            "⚠️ Не дождался ответа от Google Таблиц за отведённое время. Операция может "
            "быть долгой (обрабатывает сразу несколько листов-месяцев) — она могла "
            "выполниться, несмотря на тайм-аут. Проверь, пожалуйста, таблицу вручную, "
            "прежде чем пробовать снова — чтобы не создать поставщика дважды.",
        )
        return
    except Exception as e:
        print(f"[process_add_supplier] ОШИБКА запроса: {repr(e)}", flush=True)
        tg_send_message(chat_id, f"⚠️ Не удалось создать поставщика: {e}")
        return

    if result.get("status") != "ok":
        tg_send_message(chat_id, f"❌ Ошибка: {result.get('message')}")
        return

    lines = [f"✅ Поставщик «{supplier_name}» добавлен:"]
    for sh in result.get("sheets", []):
        name = sh.get("sheet")
        status = sh.get("status")
        if status == "ok":
            lines.append(f"  • {name}: колонка {sh.get('column')} ✅")
        elif status == "skipped":
            lines.append(f"  • {name}: {sh.get('message')}")
        else:
            lines.append(f"  • {name}: ошибка — {sh.get('message')}")
    tg_send_message(chat_id, "\n".join(lines))


def process_cleanup_sheet(chat_id):
    """Убирает пустые строки внутри блоков всех поставщиков на текущем рабочем листе —
    накладные внутри каждого блока становятся подряд по дате, без дыр. Полезно после
    сверки с бухгалтером, если много дублей удалялось вручную."""
    try:
        resp = requests.post(
            APPS_SCRIPT_URL,
            json={"action": "cleanup", "sheet": SHEET_NAME},
            timeout=120,
        )
        resp.raise_for_status()
        result = resp.json()
        print(f"[process_cleanup_sheet] результат: {result}", flush=True)
    except requests.exceptions.Timeout:
        print("[process_cleanup_sheet] тайм-аут запроса", flush=True)
        tg_send_message(
            chat_id,
            "⚠️ Не дождался ответа от Google Таблиц за отведённое время. Проверь, "
            "пожалуйста, таблицу вручную — операция могла всё же выполниться.",
        )
        return
    except Exception as e:
        print(f"[process_cleanup_sheet] ОШИБКА запроса: {repr(e)}", flush=True)
        tg_send_message(chat_id, f"⚠️ Не удалось почистить таблицу: {e}")
        return

    if result.get("status") != "ok":
        tg_send_message(chat_id, f"❌ Ошибка: {result.get('message')}")
        return

    fixed = result.get("gapsFixed", [])
    if not fixed:
        tg_send_message(
            chat_id,
            f"✅ Проверил лист «{result.get('sheet')}» ({result.get('totalBlocks')} блоков) — "
            f"пустых строк внутри данных не нашёл, всё уже подряд.",
        )
        return

    lines = [
        f"✅ Причесал лист «{result.get('sheet')}»: "
        f"{len(fixed)} из {result.get('totalBlocks')} блоков содержали пустые строки — убрал:",
    ]
    for f in fixed:
        label = f" ({f['label']})" if f.get("label") else ""
        lines.append(f"  • {f['supplier']}{label}: {f['count']} накладных, теперь подряд")
    tg_send_message(chat_id, "\n".join(lines))


def process_sverka_file(chat_id, file_id):
    """Фоновая обработка присланного файла сверки — вынесена из webhook, чтобы
    сам webhook отвечал Telegram мгновенно и не провоцировал повторную отправку update."""
    try:
        file_path = tg_get_file_path(file_id)
        file_bytes = tg_download_file(file_path)
        result = run_sverka(file_bytes)
        summary = format_sverka_summary(result)
        send_long_message(chat_id, summary)
    except Exception as e:
        print(f"[process_sverka_file] ОШИБКА сверки: {repr(e)}", flush=True)
        tg_send_message(chat_id, f"⚠️ Не удалось выполнить сверку: {e}")


def send_long_message(chat_id, text):
    """Telegram режет сообщения длиннее ~4096 символов — разбиваем по частям."""
    LIMIT = 3800
    while text:
        chunk = text[:LIMIT]
        tg_send_message(chat_id, chunk)
        text = text[LIMIT:]


@app.route("/webhook", methods=["POST"])
def webhook():
    ensure_flusher_started()
    update = request.get_json(silent=True) or {}
    update_kind = "callback_query" if "callback_query" in update else "message" if "message" in update else "other"
    print(f"[webhook] получено обновление update_id={update.get('update_id')}, type={update_kind}", flush=True)

    if is_duplicate_update(update.get("update_id")):
        print(f"[webhook] update_id={update.get('update_id')} уже обработан ранее — это повтор от Telegram, пропускаю", flush=True)
        return "ok"

    if "callback_query" in update:
        handle_callback_query(update["callback_query"])
        return "ok"

    msg = update.get("message")

    if not msg:
        print("[webhook] в обновлении нет message, пропускаю", flush=True)
        return "ok"

    chat_id = msg["chat"]["id"]

    is_manager_chat = str(chat_id) == str(MANAGER_CHAT_ID)
    is_source_group = bool(SOURCE_GROUP_CHAT_ID) and str(chat_id) == SOURCE_GROUP_CHAT_ID
    if SOURCE_GROUP_CHAT_ID and not (is_manager_chat or is_source_group):
        print(f"[webhook] игнорирую обновление из неразрешённого чата {chat_id}", flush=True)
        return "ok"

    if "text" in msg:
        text = msg["text"].strip()
        sender_id = msg.get("from", {}).get("id")
        chat_type = msg.get("chat", {}).get("type")
        if (text.split("@", 1)[0] == "/chatid"
                and str(sender_id) == str(MANAGER_CHAT_ID)
                and chat_type in ("group", "supergroup")):
            tg_send_message(MANAGER_CHAT_ID, f"ID группы для SOURCE_GROUP_CHAT_ID: {chat_id}")
            return "ok"

    if "text" in msg:
        if not is_manager_chat:
            print(f"[webhook] игнорирую текстовое сообщение из чата {chat_id}", flush=True)
            return "ok"
        text = msg["text"].strip()

        WAKE_BUTTON_TEXT = "☕ Разбудить бота"
        ADD_SUPPLIER_BUTTON_TEXT = "➕ Добавить поставщика"
        is_manager = str(chat_id) == str(MANAGER_CHAT_ID)

        WAKE_KEYBOARD = {
            "keyboard": [[{"text": WAKE_BUTTON_TEXT}]],
            "resize_keyboard": True,
            "is_persistent": True,
        }
        MANAGER_KEYBOARD = {
            "keyboard": [[{"text": WAKE_BUTTON_TEXT}], [{"text": ADD_SUPPLIER_BUTTON_TEXT}]],
            "resize_keyboard": True,
            "is_persistent": True,
        }
        active_keyboard = MANAGER_KEYBOARD if is_manager else WAKE_KEYBOARD

        if text == "/start":
            extra = (
                "\n\nКнопка «➕ Добавить поставщика» — создать новую колонку в таблице "
                "для нового поставщика." if is_manager else ""
            )
            tg_send_message(
                chat_id,
                "Привет! Присылай сюда фото накладных — я распознаю и сам занесу в реестр. "
                "Если накладная на несколько страниц — отправляй фото как альбом (выбери все сразу).\n\n"
                "Если давно не пользовался ботом — нажми кнопку «☕ Разбудить бота» внизу и подожди "
                "ответ, прежде чем слать накладные (сервер иногда «засыпает» после простоя)." + extra,
                reply_markup=active_keyboard,
            )
            return "ok"

        if text == WAKE_BUTTON_TEXT or text == "/wake":
            # Раз этот код вообще выполняется — значит процесс уже проснулся и прогрелся.
            # Это специально ничего не пишет в таблицу, поэтому даже если Telegram
            # повторит доставку из-за холодного старта — вреда не будет, только
            # придёт два одинаковых сообщения "Готов принимать".
            tg_send_message(
                chat_id,
                "✅ Готов принимать накладные — можешь скидывать фото.",
                reply_markup=active_keyboard,
            )
            return "ok"

        if is_manager:
            with awaiting_new_supplier_lock:
                was_awaiting_name = chat_id in awaiting_new_supplier_name
                awaiting_new_supplier_name.discard(chat_id)
            if was_awaiting_name:
                start_add_supplier_flow(chat_id, text)
                return "ok"

            if text == ADD_SUPPLIER_BUTTON_TEXT:
                with awaiting_new_supplier_lock:
                    awaiting_new_supplier_name.add(chat_id)
                tg_send_message(chat_id, "Напиши название нового поставщика:")
                return "ok"

            m = NEW_SUPPLIER_RE.match(text)
            if m:
                start_add_supplier_flow(chat_id, m.group(1))
                return "ok"

            if CLEANUP_RE.match(text):
                tg_send_message(chat_id, "🔄 Проверяю таблицу на пустые строки...")
                threading.Thread(
                    target=process_cleanup_sheet, args=(chat_id,), daemon=True
                ).start()
                return "ok"

        with awaiting_lock:
            conf_id = awaiting_manual_sum.pop(chat_id, None)
        if conf_id:
            try:
                manual_summa = float(text.replace(",", ".").replace(" ", ""))
            except ValueError:
                tg_send_message(chat_id, "Не получилось понять число. Напиши просто сумму, например: 12345.67")
                with awaiting_lock:
                    awaiting_manual_sum[chat_id] = conf_id
                return "ok"
            with confirmations_lock:
                entry = pending_confirmations.pop(conf_id, None)
            if not entry:
                tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
                return "ok"
            finalize_confirmed_invoice(chat_id, entry, manual_summa)
            return "ok"

        with awaiting_supplier_lock:
            conf_id_supplier = awaiting_manual_supplier.pop(chat_id, None)
        if conf_id_supplier:
            with supplier_confirmations_lock:
                entry = pending_supplier_confirmations.pop(conf_id_supplier, None)
            if not entry:
                tg_send_message(chat_id, "⚠️ Эта накладная уже обработана или устарела.")
                return "ok"
            proceed_after_supplier_chosen(chat_id, entry, text)
            return "ok"

    if "photo" not in msg:
        if "document" in msg and (is_manager_chat or is_source_group):
            doc = msg["document"]
            file_name = doc.get("file_name", "")
            if file_name.lower().endswith(".xlsx"):
                tg_send_message(MANAGER_CHAT_ID, "🔄 Получил файл сверки, сравниваю с реестром...")
                threading.Thread(
                    target=process_sverka_file, args=(MANAGER_CHAT_ID, doc["file_id"]), daemon=True
                ).start()
            elif is_manager_chat or file_name.lower().endswith(".xls"):
                tg_send_message(MANAGER_CHAT_ID, "Пришли файл сверки в формате .xlsx.")
        else:
            print(f"[webhook] игнорирую не-фото сообщение из чата {chat_id}", flush=True)
        return "ok"

    file_id = msg["photo"][-1]["file_id"]  # самое крупное по размеру фото
    media_group_id = msg.get("media_group_id")
    caption = (msg.get("caption") or "").strip()
    print(f"[webhook] фото получено, media_group_id={media_group_id}, caption={caption!r}", flush=True)

    if SOURCE_GROUP_CHAT_ID and str(chat_id) not in {SOURCE_GROUP_CHAT_ID, str(MANAGER_CHAT_ID)}:
        print(f"[webhook] игнорирую фото из неразрешённого чата {chat_id}", flush=True)
        return "ok"

    if media_group_id:
        with albums_lock:
            for old_group_id, seen_at in list(ignored_media_groups.items()):
                if time.time() - seen_at > 3600:
                    del ignored_media_groups[old_group_id]
            if media_group_id in ignored_media_groups:
                ignored_media_groups[media_group_id] = time.time()
                global_touch()
                return "ok"

    if caption_has_money_amount(caption):
        if media_group_id:
            with albums_lock:
                pending_albums.pop(media_group_id, None)
                ignored_media_groups[media_group_id] = time.time()
            with queue_lock:
                invoice_queue[:] = [item for item in invoice_queue if item.get("media_group_id") != media_group_id]
        tg_react(chat_id, msg["message_id"], "👀")
        global_touch()
        print("[webhook] фото с суммой в подписи пропущено", flush=True)
        return "ok"

    try:
        file_path = tg_get_file_path(file_id)
        img_bytes = tg_download_file(file_path)
        img_b64 = base64.b64encode(img_bytes).decode()
        print(f"[webhook] фото скачано, размер base64: {len(img_b64)}", flush=True)
    except Exception as e:
        print(f"[webhook] ОШИБКА скачивания фото: {repr(e)}", flush=True)
        tg_send_message(MANAGER_CHAT_ID, f"⚠️ Не удалось загрузить фото из Telegram: {e}")
        return "ok"

    if media_group_id:
        with albums_lock:
            entry = pending_albums.setdefault(
                media_group_id, {"images": [], "file_ids": [], "source_chat_id": chat_id, "source_message_ids": [], "caption": "", "ts": time.time()}
            )
            entry["images"].append(img_b64)
            entry["file_ids"].append(file_id)
            entry["source_message_ids"].append(msg["message_id"])
            if caption:
                entry["caption"] = caption
            entry["ts"] = time.time()
        global_touch()
        print(f"[webhook] фото добавлено в альбом {media_group_id}, всего в альбоме: {len(entry['images'])}", flush=True)
    else:
        print("[webhook] одиночное фото, кладу в очередь", flush=True)
        enqueue_invoice([img_b64], caption, [file_id], chat_id, [msg["message_id"]], media_group_id)

    return "ok"


@app.route("/", methods=["GET"])
def health():
    return "Бот работает"


_flusher_started = False
_flusher_lock = threading.Lock()


def ensure_flusher_started():
    global _flusher_started
    if _flusher_started:
        return
    with _flusher_lock:
        if not _flusher_started:
            threading.Thread(target=album_flusher, daemon=True).start()
            _flusher_started = True
            print("[ensure_flusher_started] фоновый поток запущен внутри воркера", flush=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
