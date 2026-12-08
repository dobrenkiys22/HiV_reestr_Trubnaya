import base64
import os
import unittest
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

from PIL import Image

with patch.dict(os.environ, {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "OPENAI_API_KEY": "test-key",
    "APPS_SCRIPT_URL": "https://example.invalid",
    "MANAGER_CHAT_ID": "42",
    "SOURCE_GROUP_CHAT_ID": "-100123",
}):
    import bot


class WebhookTests(unittest.TestCase):
    def test_sverka_from_group_or_manager_goes_to_manager(self):
        for chat_id in (-100123, 42):
            with self.subTest(chat_id=chat_id):
                self.check_document(chat_id, "sverka.xlsx", expected_processing=True)

    def test_document_from_another_group_is_ignored(self):
        self.check_document(-100456, "sverka.xlsx", expected_processing=False)

    def test_unrelated_group_document_is_ignored(self):
        self.check_document(-100123, "notes.pdf", expected_processing=False)

    def check_document(self, chat_id, file_name, expected_processing):
        with (
            patch.object(bot, "ensure_flusher_started"),
            patch.object(bot, "tg_send_message") as send_message,
            patch.object(bot.threading, "Thread") as thread,
        ):
            response = bot.app.test_client().post("/webhook", json={
                "message": {
                    "chat": {"id": chat_id},
                    "document": {"file_id": "test-file", "file_name": file_name},
                },
            })

        self.assertEqual(response.status_code, 200)
        if expected_processing:
            send_message.assert_called_once()
            self.assertEqual(send_message.call_args.args[0], "42")
            thread.assert_called_once_with(
                target=bot.process_sverka_file, args=("42", "test-file"), daemon=True
            )
            thread.return_value.start.assert_called_once()
        else:
            send_message.assert_not_called()
            thread.assert_not_called()


class AlbumInvoiceTests(unittest.TestCase):
    def test_album_is_processed_as_one_invoice(self):
        album = {
            "images": ["page-1", "page-2"],
            "caption": "Оптиком 07.12",
            "file_ids": ["file-1", "file-2"],
            "source_chat_id": -100123,
            "source_message_ids": [123],
        }
        with (
            patch.object(bot, "normalize_invoice_photo", side_effect=["upright-1", "upright-2"]),
            patch.object(bot, "process_invoice", return_value="ok") as process,
            patch.object(bot, "tg_send_message"),
        ):
            bot.run_batch([album])

        process.assert_called_once_with(
            ["upright-1", "upright-2"], "Оптиком 07.12", ["file-1", "file-2"], -100123, [123]
        )


class InvoiceOrientationTests(unittest.TestCase):
    def make_photo(self, orientation=1):
        image = Image.new("RGB", (20, 40), "white")
        image.paste("black", (0, 0, 20, 20))
        exif = image.getexif()
        exif[274] = orientation
        output = BytesIO()
        image.save(output, format="JPEG", exif=exif)
        return base64.b64encode(output.getvalue()).decode("ascii")

    def test_rotates_clockwise_before_recognition(self):
        with patch.object(bot, "request_invoice_json", return_value={"clockwise_degrees": 90}):
            corrected = bot.normalize_invoice_photo(self.make_photo())
        with Image.open(BytesIO(base64.b64decode(corrected))) as image:
            self.assertEqual(image.size, (40, 20))
            self.assertLess(image.getpixel((34, 10))[0], 20)
            self.assertGreater(image.getpixel((5, 10))[0], 235)

    def test_applies_exif_even_if_orientation_request_fails(self):
        with patch.object(bot, "request_invoice_json", side_effect=ValueError):
            corrected = bot.normalize_invoice_photo(self.make_photo(orientation=6))
        with Image.open(BytesIO(base64.b64decode(corrected))) as image:
            self.assertEqual(image.size, (40, 20))
            self.assertNotIn(274, image.getexif())

    def test_keeps_original_when_no_rotation_is_needed(self):
        photo = self.make_photo()
        with patch.object(bot, "request_invoice_json", return_value={"clockwise_degrees": 0}):
            self.assertEqual(bot.normalize_invoice_photo(photo), photo)


class InvoiceValidationTests(unittest.TestCase):
    def test_caption_date_overrides_missing_or_wrong_date_from_photo(self):
        for photo_date in ("", "23.06.2023"):
            parsed = {"postavshik": "Оптиком", "date": photo_date, "summa": 18184.09}
            with (
                self.subTest(photo_date=photo_date),
                patch.object(bot, "SHEET_NAME", "Декабрь 2026"),
                patch.object(bot, "recognize_invoice", return_value=parsed),
                patch.object(bot, "read_invoice_total", return_value=18184.09),
                patch.object(bot, "write_to_sheet", return_value={"status": "ok"}) as write,
            ):
                self.assertEqual(bot.process_invoice(["photo"], "Оптиком 7.12"), "ok")
                write.assert_called_once_with("Оптиком", "07.12.2026", 18184.09, "")

    def test_old_year_blocks_write_even_with_high_confidence(self):
        parsed = {
            "postavshik": "Оптиком", "date": "07.12.2020",
            "summa": 17725.53, "uverennost": "high",
        }
        with (
            patch.object(bot, "recognize_invoice", return_value=parsed),
            patch.object(bot, "write_to_sheet") as write,
            patch.object(bot, "tg_send_message"),
            patch.object(bot, "tg_send_invoice_photos") as send_photos,
        ):
            self.assertEqual(bot.process_invoice(["photo"], file_ids=["file"]), "error")
        write.assert_not_called()
        send_photos.assert_called_once_with("42", ["file"])

    def test_inconsistent_amounts_require_confirmation(self):
        parsed = {
            "postavshik": "Оптиком", "date": datetime.now().strftime("%d.%m.%Y"),
            "summa_bez_naloga": 14505.61, "summa_naloga": 3191.23,
            "summa": 17725.53, "uverennost": "high",
        }
        with (
            patch.object(bot, "recognize_invoice", return_value=parsed),
            patch.object(bot, "write_to_sheet") as write,
            patch.object(bot, "ask_for_sum_confirmation") as confirm,
        ):
            self.assertEqual(bot.process_invoice(["photo"]), "pending")
        write.assert_not_called()
        self.assertEqual(confirm.call_args.args[0]["summa_candidates"], [17725.53])

    def test_second_read_catches_plausible_but_wrong_total(self):
        parsed = {
            "postavshik": "АО Оптиком", "date": datetime.now().strftime("%d.%m.%Y"),
            "summa_bez_naloga": 16664.20, "summa_naloga": 3332.84, "summa": 19997.04,
        }
        with (
            patch.object(bot, "recognize_invoice", return_value=parsed),
            patch.object(bot, "read_invoice_total", return_value=18184.09),
            patch.object(bot, "write_to_sheet") as write,
            patch.object(bot, "ask_for_sum_confirmation") as confirm,
        ):
            self.assertEqual(bot.process_invoice(["photo"]), "pending")
        write.assert_not_called()
        self.assertEqual(confirm.call_args.args[0]["summa_candidates"], [19997.04, 18184.09])

    def test_milari_disagreement_uses_confirmed_row_on_last_page(self):
        parsed = {
            "postavshik": "Милари", "date": datetime.now().strftime("%d.%m.%Y"),
            "summa_bez_naloga": 180658.87, "summa_naloga": 1865.89, "summa": 182524.76,
        }
        with (
            patch.object(bot, "recognize_invoice", return_value=parsed),
            patch.object(bot, "request_invoice_json", side_effect=[
                {"total": 21074.10},
                {"row_label": "Всего к оплате", "net": 19109.15, "tax": 1964.95, "total": 21074.10},
            ]) as request,
            patch.object(bot, "write_to_sheet", return_value={"status": "ok"}) as write,
        ):
            self.assertEqual(bot.process_invoice(["page1", "page2"]), "ok")
        self.assertEqual(write.call_args.args[2], 21074.10)
        self.assertEqual(len(request.call_args.args[0]), 1)
        self.assertTrue(request.call_args.args[0][0]["image_url"].endswith(",page2"))

    def test_milari_row_with_tax_from_breakdown_is_rejected(self):
        row = {"row_label": "Всего к оплате", "net": 19109.15, "tax": 1865.89, "total": 21074.10}
        with patch.object(bot, "request_invoice_json", return_value=row):
            self.assertIsNone(bot.read_invoice_total(["page2"], require_total_row=True))
