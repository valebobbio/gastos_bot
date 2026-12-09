import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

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
    return captured["status"], b"".join(chunks).decode("utf-8")


class WebhookTests(unittest.TestCase):
    def make_runtime(self, *, secret="mi_secreto_123"):
        config = SimpleNamespace(webhook_secret=secret)
        store = Mock()
        return config, store

    def test_health_and_routing(self):
        status, body = call_wsgi("GET", "/health")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, "ok")

        status, _ = call_wsgi("GET", "/otro")
        self.assertEqual(status, "404 Not Found")

        status, _ = call_wsgi("GET", "/webhook")
        self.assertEqual(status, "405 Method Not Allowed")

    def test_webhook_rejects_missing_or_wrong_secret(self):
        runtime = self.make_runtime(secret="secreto_correcto")
        with patch.object(webhook, "get_runtime", return_value=runtime), \
             patch.object(webhook, "process_payload") as processor:
            status, _ = call_wsgi("POST", "/webhook", body=b"{}")
            self.assertEqual(status, "403 Forbidden")
            status, _ = call_wsgi(
                "POST", "/webhook", body=b"{}",
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "incorrecto"},
            )
            self.assertEqual(status, "403 Forbidden")
            status, _ = call_wsgi(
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
                status, _ = call_wsgi("POST", "/webhook", body=b"{}")
            self.assertEqual(status, "503 Service Unavailable")
            processor.assert_not_called()

    def test_webhook_rejects_invalid_json(self):
        runtime = self.make_runtime(secret="ok")
        with patch.object(webhook, "get_runtime", return_value=runtime), \
             patch.object(webhook, "process_payload") as processor:
            status, _ = call_wsgi(
                "POST", "/webhook", body=b"no-es-json",
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok"},
            )
            self.assertEqual(status, "400 Bad Request")
            processor.assert_not_called()

    def test_webhook_processes_valid_payload(self):
        config, store = self.make_runtime(secret="ok_secret")
        payload = {"update_id": 1, "message": {"message_id": 10, "text": "resumen"}}
        with patch.object(webhook, "get_runtime", return_value=(config, store)), \
             patch.object(webhook, "process_payload") as processor:
            status, body = call_wsgi(
                "POST", "/webhook",
                body=json.dumps(payload).encode("utf-8"),
                headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": "ok_secret"},
            )
            self.assertEqual(status, "200 OK")
            self.assertEqual(body, "ok")
            processor.assert_called_once_with(config, store, payload)

    def test_process_payload_reuses_initialized_application(self):
        webhook._shutdown_app()
        fake_app = Mock()
        fake_app.bot = Mock()
        fake_app.initialize = AsyncMock()
        fake_app.process_update = AsyncMock()
        fake_app.shutdown = AsyncMock()
        config, store = self.make_runtime(secret="ok_secret")
        payload = {"update_id": 1}
        try:
            with patch.object(webhook, "build_application", return_value=fake_app) as builder, \
                 patch.object(webhook.Update, "de_json", return_value="fake_update"):
                webhook.process_payload(config, store, payload)
                webhook.process_payload(config, store, {"update_id": 2})
                builder.assert_called_once_with(config, store, use_updater=False)
                fake_app.initialize.assert_awaited_once()
                self.assertEqual(fake_app.process_update.await_count, 2)
        finally:
            webhook._shutdown_app()
            fake_app.shutdown.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
