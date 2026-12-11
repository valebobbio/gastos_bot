import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import bot
import webhook


def call_wsgi(method: str, path: str, *, body: bytes = b"", headers: dict[str, str] | None = None):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    for key, value in (headers or {}).items():
        environ[key] = value
    captured = {}

    def start_response(status, response_headers):
        captured["status"] = status
        captured["headers"] = dict(response_headers)

    chunks = webhook.application(environ, start_response)
    return captured["status"], b"".join(chunks).decode("utf-8"), captured["headers"]


class WebhookTests(unittest.TestCase):
    def make_runtime(self, *, secret="mi_secreto_123"):
        config = SimpleNamespace(
            webhook_secret=secret,
            telegram_token="123:fake",
            allowed_users=frozenset({123}),
            timezone=ZoneInfo("UTC"),
            spreadsheet_name="2026",
        )
        store = Mock()
        store.save.return_value = True
        store.expense_balances.return_value = []
        return config, store

    def test_health_and_routing(self):
        status, body, _ = call_wsgi("GET", "/health")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, "ok")

        status, _, _ = call_wsgi("GET", "/otro")
        self.assertEqual(status, "404 Not Found")

        status, _, _ = call_wsgi("GET", "/webhook")
        self.assertEqual(status, "405 Method Not Allowed")

    def test_webhook_rejects_missing_or_wrong_secret(self):
        runtime = self.make_runtime(secret="secreto_correcto")
        with patch.object(webhook, "get_runtime", return_value=runtime), \
             patch.object(webhook, "process_payload") as processor:
            status, _, _ = call_wsgi("POST", "/webhook", body=b"{}")
            self.assertEqual(status, "403 Forbidden")
            status, _, _ = call_wsgi(
                "POST", "/webhook", body=b"{}",
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "incorrecto"},
            )
            self.assertEqual(status, "403 Forbidden")
            status, _, _ = call_wsgi(
                "POST", "/webhook", body=b"{}",
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ñandú"},
            )
            self.assertEqual(status, "403 Forbidden")
            processor.assert_not_called()

    def test_webhook_requires_configured_secret(self):
        runtime = self.make_runtime(secret="")
        with patch.object(webhook, "get_runtime", return_value=runtime), \
             patch.object(webhook, "process_payload") as processor:
            with self.assertLogs("webhook", level="ERROR"):
                status, _, _ = call_wsgi("POST", "/webhook", body=b"{}")
            self.assertEqual(status, "503 Service Unavailable")
            processor.assert_not_called()

    def test_webhook_rejects_invalid_json(self):
        runtime = self.make_runtime(secret="ok")
        with patch.object(webhook, "get_runtime", return_value=runtime), \
             patch.object(webhook, "process_payload") as processor:
            status, _, _ = call_wsgi(
                "POST", "/webhook", body=b"no-es-json",
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok"},
            )
            self.assertEqual(status, "400 Bad Request")
            processor.assert_not_called()

    def test_webhook_returns_inline_json_without_outbound_telegram_call(self):
        config, store = self.make_runtime(secret="ok_secret")
        store.last_rows.return_value = [(5, ["Trabajo", "Itaú", "850000", "Sueldo", "01/12/2026"])]
        payload = {
            "update_id": 1,
            "message": {
                "message_id": 42,
                "date": 1700000000,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Valen"},
                "text": "mostrar ingresos 2",
            },
        }
        with patch.object(webhook, "get_runtime", return_value=(config, store)), \
             patch.object(webhook, "_send_extra_chunks", new=AsyncMock()) as extra:
            status, body, headers = call_wsgi(
                "POST", "/webhook",
                body=json.dumps(payload).encode("utf-8"),
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok_secret"},
            )
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        data = json.loads(body)
        self.assertEqual(data["method"], "sendMessage")
        self.assertEqual(data["chat_id"], 123)
        self.assertEqual(data["reply_parameters"]["message_id"], 42)
        self.assertIn("Ingresos (fila-", data["text"])
        self.assertIn("5- Trabajo | Itaú | 850000 | Sueldo | 01/12/2026", data["text"])
        extra.assert_not_awaited()

    def test_webhook_routes_slash_commands_inline(self):
        config, store = self.make_runtime(secret="ok_secret")
        payload = {
            "update_id": 2,
            "message": {
                "message_id": 43,
                "date": 1700000000,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Valen"},
                "text": "/help",
            },
        }
        with patch.object(webhook, "get_runtime", return_value=(config, store)):
            status, body, _ = call_wsgi(
                "POST", "/webhook",
                body=json.dumps(payload).encode("utf-8"),
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok_secret"},
            )
        self.assertEqual(status, "200 OK")
        data = json.loads(body)
        self.assertEqual(data["method"], "sendMessage")
        self.assertIn("/ayuda", data["text"])

    def test_webhook_multi_chunk_falls_back_to_first_chunk_if_outbound_fails(self):
        config, store = self.make_runtime(secret="ok_secret")
        payload = {
            "update_id": 3,
            "message": {
                "message_id": 44,
                "date": 1700000000,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Valen"},
                "text": "mostrar - 50",
            },
        }
        with patch.object(webhook, "dispatch_webhook_update", new=AsyncMock(return_value=["parte 1", "parte 2"])), \
             patch.object(webhook, "_send_extra_chunks", new=AsyncMock(return_value=False)):
            result = webhook.process_payload(config, store, payload)
        self.assertEqual(result["text"], "parte 1")

        with patch.object(webhook, "dispatch_webhook_update", new=AsyncMock(return_value=["parte 1", "parte 2"])), \
             patch.object(webhook, "_send_extra_chunks", new=AsyncMock(return_value=True)):
            result2 = webhook.process_payload(config, store, payload)
        self.assertEqual(result2["text"], "parte 2")

    def test_webhook_routes_photo_message_to_ocr_and_replies_inline(self):
        config, store = self.make_runtime(secret="ok_secret")
        store.infer_expense_types.return_value = ["Comida"]
        payload = {
            "update_id": 4,
            "message": {
                "message_id": 45,
                "date": 1700000000,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Valen"},
                "photo": [
                    {"file_id": "p1", "file_unique_id": "u1", "width": 100, "height": 100},
                    {"file_id": "p2", "file_unique_id": "u2", "width": 800, "height": 1200},
                ],
            },
        }
        ocr_text = "10/12/2026\nYERBA CAMPOCLARO 150.00\n1.000 UN x 150.00\nTOTAL $ 150.00"
        with (
            patch.object(webhook, "get_runtime", return_value=(config, store)),
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"img")),
            patch.object(bot, "extract_text_from_image", return_value=ocr_text),
        ):
            status, body, _ = call_wsgi(
                "POST",
                "/webhook",
                body=json.dumps(payload).encode("utf-8"),
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok_secret"},
            )
        self.assertEqual(status, "200 OK")
        data = json.loads(body)
        self.assertEqual(data["method"], "sendMessage")
        self.assertIn("Ticket detectado (borrador):", data["text"])
        self.assertIn("yerba campoclaro | Comida | 1 | 150 | Itaú | 10/12/2026", data["text"])


if __name__ == "__main__":
    unittest.main()
