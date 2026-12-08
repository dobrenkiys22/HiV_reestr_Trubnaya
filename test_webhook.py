import os
import unittest
from unittest.mock import patch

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
