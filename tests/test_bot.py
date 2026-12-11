import asyncio
import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from telegram.error import NetworkError
from telegram.request import HTTPXRequest

import bot
from bot import (
    RetryingHTTPXRequest,
    _split_chunks,
    accounts_command,
    handle_receipt_photo,
    identity,
    register,
    types_command,
)
from messages import RECEIPT_DRAFT_HEADER, InputError, Movement, format_show_header
from ocr import OcrError
from sheets import SummaryRow


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setup_context(self, text, *, user_id=123, chat_type="private", reply_text=None):
        reply_to = SimpleNamespace(text=reply_text) if reply_text is not None else None
        message = SimpleNamespace(text=text, message_id=45, reply_text=AsyncMock(), reply_to_message=reply_to)
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=123, type=chat_type),
            effective_user=SimpleNamespace(id=user_id),
        )
        store = Mock()
        store.save.return_value = True
        store.expense_balances.return_value = []
        config = SimpleNamespace(
            allowed_users=frozenset({123}), timezone=ZoneInfo("UTC"), spreadsheet_name="2026",
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "config": config, "store": store, "write_lock": asyncio.Lock(),
        }))
        return update, context, store

    async def test_authorized_message_saves_multiple_rows(self):
        update, context, store = self.setup_context(
            "gasto | Leche | Comida | 2 | 1000 | Banco\n"
            "gasto | Pan | Comida | 1 | 2000 | Banco"
        )
        await register(update, context)
        store.save.assert_called_once()
        movements, key = store.save.call_args.args
        self.assertEqual(len(movements), 2)
        self.assertEqual(key, "123:45")
        self.assertIn("Guardados 2", update.effective_message.reply_text.call_args.args[0])

    async def test_invalid_message_does_not_save(self):
        update, context, store = self.setup_context(
            "gasto | Pan | Comida | 1 | 2000 | Banco\n"
            "ingreso | Trabajo | Banco | -100 | -"
        )
        await register(update, context)
        store.save.assert_not_called()
        self.assertIn("Línea 2", update.effective_message.reply_text.call_args.args[0])

    async def test_unauthorized_or_group_message_does_not_save(self):
        for user_id, chat_type in [(456, "private"), (123, "group")]:
            update, context, store = self.setup_context(
                "ingreso | Trabajo | Banco | 500 | -", user_id=user_id, chat_type=chat_type,
            )
            await register(update, context)
            store.save.assert_not_called()

    async def test_identity_available_before_authorizing_user(self):
        update, context, store = self.setup_context("/id", user_id=456)
        await identity(update, context)
        self.assertIn("456", update.effective_message.reply_text.call_args.args[0])
        store.save.assert_not_called()

    async def test_duplicate_response(self):
        update, context, store = self.setup_context("ingreso | Trabajo | Banco | 500 | -")
        store.save.return_value = False
        await register(update, context)
        self.assertIn("no se duplicó", update.effective_message.reply_text.call_args.args[0])

    async def test_connection_error_does_not_claim_success(self):
        update, context, store = self.setup_context("ingreso | Trabajo | Banco | 500 | -")
        store.save.side_effect = RuntimeError("Connection lost")
        with self.assertLogs("bot", level="ERROR"):
            await register(update, context)
        self.assertIn("No pude confirmar", update.effective_message.reply_text.call_args.args[0])

    async def test_sheet_input_error_is_shown_to_user(self):
        update, context, store = self.setup_context("gasto | Pan | Comida | 1 | 100 | itau")
        store.save.side_effect = InputError("Origen inválido: 'itau'.")
        await register(update, context)
        self.assertEqual(update.effective_message.reply_text.call_args.args[0], "Origen inválido: 'itau'.")

    async def test_resolved_origins_reported_in_confirmation(self):
        update, context, store = self.setup_context(
            "gasto | Pan | Comida | 1 | 100 | ita\n"
            "ingreso | Venta | mp | 200 | -"
        )

        def fake_save(movements, key):
            movements[0] = Movement(movements[0].sheet, (*movements[0].values[:6], "Itaú"))
            movements[1] = Movement(movements[1].sheet, (movements[1].values[0], "MercadoPago", *movements[1].values[2:]))
            return True

        store.save.side_effect = fake_save
        await register(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Cuentas resueltas: ita → Itaú, mp → MercadoPago", reply)

    async def test_accounts_command_lists_origins_and_shortcuts(self):
        update, context, store = self.setup_context("/cuentas")
        store.expense_origins.return_value = ["Itaú", "MercadoPago", "Brou/Beca", "Brou/Semanal-Beca"]
        await accounts_command(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Itaú (por defecto) → ita", reply)
        self.assertIn("MercadoPago → mp", reply)
        self.assertIn("Brou/Beca → bb, beca", reply)
        self.assertIn("Brou/Semanal-Beca → bsb, semanal", reply)

    async def test_accounts_command_when_no_validation_list(self):
        update, context, store = self.setup_context("/cuentas")
        store.expense_origins.return_value = None
        await accounts_command(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("No encontré una lista desplegable", reply)

    async def test_expense_save_includes_monthly_balance_summary(self):
        update, context, store = self.setup_context(
            "gasto | Pan | Comida | 1 | 100 | Itaú\n"
            "gasto | Agua | Comida | 1 | 50 | MercadoPago"
        )
        store.expense_balances.return_value = [
            ("Octubre", "Itaú", "$ 12.500,00"),
            ("Octubre", "MercadoPago", "$ 4.300,00"),
        ]
        await register(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Guardados 2 movimientos", reply)
        self.assertIn("Balance total (Octubre):\n- Itaú: $ 12.500,00\n- MercadoPago: $ 4.300,00", reply)

    async def test_balance_read_error_still_confirms_save(self):
        update, context, store = self.setup_context("gasto | Pan | Comida | 1 | 100 | Itaú")
        store.expense_balances.side_effect = RuntimeError("Temporary read error")
        with self.assertLogs("bot", level="WARNING"):
            await register(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Guardados 1 movimientos", reply)

    async def test_summary_plain_text_and_detailed_flag(self):
        update, context, store = self.setup_context("resumen")
        store.query_summary.return_value = [
            SummaryRow("Diciembre", "Itaú", "$ 400", "$ 1.000", "$ 200", "$ 800", "$ 1.200"),
            SummaryRow("Diciembre", "MercadoPago", "$ 100", "$ 50", "$ 20", "$ 30", "$ 130"),
        ]
        await register(update, context)
        store.save.assert_not_called()
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertEqual(reply, "Balance total (Diciembre):\n- Itaú: $ 1.200\n- MercadoPago: $ 130")

        update2, context2, store2 = self.setup_context("/resumen ita dic -c")
        store2.query_summary.return_value = [
            SummaryRow("Diciembre", "Itaú", "$ 400", "$ 1.000", "$ 200", "$ 800", "$ 1.200"),
        ]
        await register(update2, context2)
        reply2 = update2.effective_message.reply_text.call_args.args[0]
        self.assertIn("Resumen completo (Diciembre):", reply2)
        self.assertIn("Anterior: $ 400 | Ingresos: $ 1.000 | Egresos: $ 200", reply2)
        self.assertIn("Mensual: $ 800 | Balance total: $ 1.200", reply2)

    async def test_adjustment_plain_text_and_command(self):
        update, context, store = self.setup_context("ajuste ita 12000")
        created = Movement("Egresos", ("Ajuste", "Otros", date(2026, 12, 8), None, Decimal("3000.00"), None, "Itaú"))
        store.save_adjustment.return_value = (True, created)
        store.expense_balances.return_value = [("Diciembre", "Itaú", "$ 12.000,00")]
        await register(update, context)
        store.save.assert_not_called()
        store.save_adjustment.assert_called_once()
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Ajuste guardado", reply)
        self.assertIn("Cuenta: Itaú | Ajuste: 3000.00", reply)
        self.assertIn("Balance total (Diciembre):\n- Itaú: $ 12.000,00", reply)

        update2, context2, store2 = self.setup_context("/ajuste mp 5000")
        created2 = Movement("Egresos", ("Ajuste", "Otros", date(2026, 12, 8), None, Decimal("-500.00"), None, "MercadoPago"))
        store2.save_adjustment.return_value = (True, created2)
        await register(update2, context2)
        reply2 = update2.effective_message.reply_text.call_args.args[0]
        self.assertIn("Cuenta: MercadoPago | Ajuste: -500.00", reply2)

    async def test_types_command_lists_types_and_shortcuts(self):
        update, context, store = self.setup_context("/tipos")
        store.expense_types.return_value = ["Alimentos", "Transporte", "Salud Pública", "Otros"]
        await types_command(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Tipos disponibles para Egresos:", reply)
        self.assertIn("Alimentos → ali", reply)
        self.assertIn("Transporte → tra", reply)
        self.assertIn("Salud Pública → sp", reply)

    async def test_types_command_when_no_validation_list(self):
        update, context, store = self.setup_context("/tipos")
        store.expense_types.return_value = None
        await types_command(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("No encontré una lista desplegable de tipos", reply)

    async def test_resolved_types_reported_in_confirmation(self):
        update, context, store = self.setup_context("gasto | Pan | ali | 1 | 100 | ita")

        def fake_save(movements, key):
            movements[0] = Movement(movements[0].sheet, (
                movements[0].values[0], "Alimentos", *movements[0].values[2:6], "Itaú",
            ))
            return True

        store.save.side_effect = fake_save
        await register(update, context)
        reply = update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Tipos resueltos: ali → Alimentos", reply)
        self.assertIn("Cuentas resueltas: ita → Itaú", reply)

    async def test_show_command_and_reply_edit(self):
        update, context, store = self.setup_context("/mostrar - 2")
        store.last_rows.return_value = [
            (4, ["Café", "Alimentos", "", "200", "MercadoPago", "02/10/2026"]),
            (5, ["Bondi", "Transporte", "2", "50", "Efectivo", "03/10/2026"]),
        ]
        await register(update, context)
        shown_text = update.effective_message.reply_text.call_args.args[0]
        self.assertTrue(shown_text.startswith(format_show_header("Egresos")))
        self.assertIn("4- Café | Alimentos |  | 200 | MercadoPago | 02/10/2026", shown_text)
        self.assertIn("5- Bondi | Transporte | 2 | 50 | Efectivo | 03/10/2026", shown_text)

        # Responder al mensaje mostrado edita las filas correspondientes.
        update2, context2, store2 = self.setup_context("4- | tra | 1 | | ita", reply_text=shown_text)

        def fake_apply(edits, key):
            edits[0].updates[1] = "Transporte"
            edits[0].updates[6] = "Itaú"
            return True

        store2.apply_edits.side_effect = fake_apply
        await register(update2, context2)
        store2.save.assert_not_called()
        store2.apply_edits.assert_called_once()
        reply2 = update2.effective_message.reply_text.call_args.args[0]
        self.assertIn("Actualizadas 1 fila(s) en Egresos (4).", reply2)
        self.assertIn("Tipos resueltos: tra → Transporte", reply2)
        self.assertIn("Cuentas resueltas: ita → Itaú", reply2)

        # También funciona enviando '<fila>- ...' directo si hay una hoja recordada en el chat.
        update3, context3, store3 = self.setup_context("5- prueba3  trans  3  2")
        store3.apply_edits.return_value = True
        await register(update3, context3)
        store3.save.assert_not_called()
        store3.apply_edits.assert_called_once()
        edits_arg = store3.apply_edits.call_args.args[0]
        self.assertEqual(edits_arg[0].sheet, "Egresos")
        self.assertEqual(edits_arg[0].row, 5)

        # Responder a un mensaje de mostrar con otro comando (ej. resumen) NO lo secuestra como edición.
        update4, context4, store4 = self.setup_context("resumen", reply_text=shown_text)
        store4.query_summary.return_value = [
            SummaryRow("Diciembre", "Itaú", "$ 400", "$ 1.000", "$ 200", "$ 800", "$ 1.200"),
        ]
        await register(update4, context4)
        store4.apply_edits.assert_not_called()
        store4.query_summary.assert_called_once()

        # Sin Responder y sin hoja recordada (ej. tras reinicio), NO asume Egresos.
        bot._last_shown_sheet.clear()
        update5, context5, store5 = self.setup_context("5- -q")
        await register(update5, context5)
        store5.apply_edits.assert_not_called()
        self.assertIn("No puedo saber qué hoja", update5.effective_message.reply_text.call_args.args[0])

    def test_split_chunks_preserves_lines_and_repeats_header(self):
        header = format_show_header("Egresos")
        lines = [f"{i}- Producto {i} | Otros | 1 | 100 | Itaú | 01/12/2026" for i in range(2, 12)]
        chunks = _split_chunks("\n".join(lines), limit=220, header=header)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 220)
            self.assertTrue(chunk.startswith(header + "\n"))

    async def test_retrying_httpx_request_recovers_from_proxy_errors(self):
        req = RetryingHTTPXRequest(retry_delays=(0.0, 0.0, 0.0))
        with (
            patch.object(
                HTTPXRequest,
                "do_request",
                new=AsyncMock(side_effect=[NetworkError("503"), (503, b"unavailable"), (200, b"ok")]),
            ) as mocked,
            self.assertLogs("bot", level="WARNING"),
        ):
            result = await req.do_request("https://api.telegram.org/botX/sendMessage", "POST")
        self.assertEqual(result, (200, b"ok"))
        self.assertEqual(mocked.await_count, 3)

    async def test_retrying_httpx_request_raises_after_exhausting_retries(self):
        req = RetryingHTTPXRequest(retry_delays=(0.0, 0.0))
        with (
            patch.object(
                HTTPXRequest,
                "do_request",
                new=AsyncMock(side_effect=NetworkError("503")),
            ) as mocked,
            self.assertLogs("bot", level="WARNING"),
            self.assertRaises(NetworkError),
        ):
            await req.do_request("https://api.telegram.org/botX/getMe", "POST")
        self.assertEqual(mocked.await_count, 3)

    async def test_receipt_photo_creates_draft_and_confirms_or_cancels(self):
        bot._pending_receipts.clear()
        photo_msg = SimpleNamespace(
            text=None,
            caption="mp",
            photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="large_id")],
            document=None,
            message_id=70,
            reply_text=AsyncMock(),
            reply_to_message=None,
        )
        update = SimpleNamespace(
            effective_message=photo_msg,
            effective_chat=SimpleNamespace(id=123, type="private"),
            effective_user=SimpleNamespace(id=123),
        )
        store = Mock()
        store.resolve_account.return_value = "MercadoPago"
        store.infer_expense_types.return_value = ["Gustito", "Comida"]
        store.save.return_value = True
        store.expense_balances.return_value = [("Diciembre", "MercadoPago", "$ 1.000,00")]
        config = SimpleNamespace(
            allowed_users=frozenset({123}),
            timezone=ZoneInfo("UTC"),
            spreadsheet_name="2026",
            telegram_token="123:fake",
        )
        context = SimpleNamespace(
            bot=None,
            application=SimpleNamespace(bot_data={
                "config": config, "store": store, "write_lock": asyncio.Lock(),
            }),
        )
        ocr_sample = (
            "10/12/2026\n"
            "BIZCOCHOS KG 44.81\n"
            "0.066 KG x 679.00\n"
            "YERBA CAMPOCLARO 150.00\n"
            "1.000 UN x 150.00\n"
            "TOTAL $ 194.81\n"
        )
        with (
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"fake-jpg")),
            patch.object(bot, "extract_text_from_image", return_value=ocr_sample),
        ):
            await handle_receipt_photo(update, context)

        draft_reply = photo_msg.reply_text.call_args.args[0]
        self.assertTrue(draft_reply.startswith(RECEIPT_DRAFT_HEADER))
        self.assertIn("bizcochos kg | Gustito | 0,066 | 679 | MercadoPago | 10/12/2026", draft_reply)
        self.assertIn("yerba campoclaro | Comida | 1 | 150 | MercadoPago | 10/12/2026", draft_reply)
        store.save.assert_not_called()

        # Confirmar con "ok" guarda los movimientos del borrador con clave unificada por foto.
        confirm_update, confirm_context, _ = self.setup_context("ok")
        confirm_context.application.bot_data["store"] = store
        await register(confirm_update, confirm_context)
        store.save.assert_called_once()
        movements, saved_key = store.save.call_args.args
        self.assertEqual(saved_key, "123:draft:70")
        self.assertEqual(len(movements), 2)
        self.assertEqual(movements[0].values[0], "bizcochos kg")
        self.assertEqual(movements[0].values[3], Decimal("0.066"))
        self.assertEqual(movements[0].values[4], Decimal(679))
        self.assertNotIn(123, bot._pending_receipts)

        # Responder "si" al mismo borrador usa la MISMA clave de idempotencia (evita duplicar).
        store.save.reset_mock()
        store.save.return_value = False
        reply_ok_update, reply_ok_context, _ = self.setup_context("si", reply_text=draft_reply)
        reply_ok_context.application.bot_data["store"] = store
        await register(reply_ok_update, reply_ok_context)
        store.save.assert_called_once()
        self.assertEqual(store.save.call_args.args[1], "123:draft:70")
        self.assertIn("no se duplicó", reply_ok_update.effective_message.reply_text.call_args.args[0])

        # Cancelar descarta el borrador pendiente.
        bot._pending_receipts[123] = [("pan | Comida | 1 | 100 | Itaú", "123:draft:80")]
        cancel_update, cancel_context, cancel_store = self.setup_context("cancelar")
        await register(cancel_update, cancel_context)
        cancel_store.save.assert_not_called()
        self.assertNotIn(123, bot._pending_receipts)
        self.assertIn("descartado", cancel_update.effective_message.reply_text.call_args.args[0])

    async def test_confirm_or_cancel_without_pending_draft_gives_helpful_ux(self):
        bot._pending_receipts.clear()
        for word, expected_fragment in (("ok", "No hay ningún borrador"), ("cancelar", "No hay ningún borrador")):
            with self.subTest(word=word):
                update, context, store = self.setup_context(word)
                await register(update, context)
                store.save.assert_not_called()
                reply = update.effective_message.reply_text.call_args.args[0]
                self.assertIn(expected_fragment, reply)

    async def test_reply_cancel_old_draft_does_not_clear_newer_pending_draft(self):
        bot._pending_receipts[123] = [("nuevo | Comida | 1 | 200 | Itaú", "123:draft:99")]
        old_draft = "Ticket detectado (borrador): #50\nviejo | Comida | 1 | 100 | Itaú\n\nRespondé \"ok\"."
        update, context, _ = self.setup_context("cancelar", reply_text=old_draft)
        await register(update, context)
        self.assertIn(123, bot._pending_receipts)
        self.assertEqual(bot._pending_receipts[123][0][1], "123:draft:99")

    async def test_mobile_copy_paste_of_full_draft_saves_cleanly(self):
        bot._pending_receipts.clear()
        pasted = (
            "Ticket detectado (borrador): #70\n"
            "pan flauta | Comida | 1 | 85 | Itaú | 10/12/2026\n"
            "leche | Comida | 2 | 50 | Itaú | 10/12/2026\n\n"
            'Respondé "ok" (o "si") para guardar, "cancelar" para descartar, '
            "o enviá el borrador corregido directamente."
        )
        update, context, store = self.setup_context(pasted)
        await register(update, context)
        store.save.assert_called_once()
        movements = store.save.call_args.args[0]
        self.assertEqual(len(movements), 2)
        self.assertEqual(movements[0].values[0], "pan flauta")

    async def test_large_receipt_and_reserved_keyword_product_save_cleanly(self):
        bot._pending_receipts.clear()
        # 55 ítems + un producto llamado "gasto" -> se divide en 2 borradores <= 50 ítems.
        ocr_lines = ["10/12/2026", "GASTO 100.00"] + [f"PRODUCTO NUM {i} 10.00" for i in range(1, 55)]
        photo_msg = SimpleNamespace(
            text=None,
            caption="",
            photo=[SimpleNamespace(file_id="large_id", file_size=1024)],
            document=None,
            message_id=90,
            reply_text=AsyncMock(),
            reply_to_message=None,
        )
        update = SimpleNamespace(
            effective_message=photo_msg,
            effective_chat=SimpleNamespace(id=123, type="private"),
            effective_user=SimpleNamespace(id=123),
        )
        store = Mock()
        store.infer_expense_types.return_value = ["Otros"] * 55
        store.save.return_value = True
        store.expense_balances.return_value = []
        config = SimpleNamespace(
            allowed_users=frozenset({123}),
            timezone=ZoneInfo("UTC"),
            spreadsheet_name="2026",
            telegram_token="123:fake",
        )
        context = SimpleNamespace(
            bot=None,
            application=SimpleNamespace(bot_data={
                "config": config, "store": store, "write_lock": asyncio.Lock(),
            }),
        )
        with (
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"jpg")),
            patch.object(bot, "extract_text_from_image", return_value="\n".join(ocr_lines)),
        ):
            await handle_receipt_photo(update, context)

        sent_chunks = [call.args[0] for call in photo_msg.reply_text.call_args_list]
        self.assertEqual(len(sent_chunks), 2)
        self.assertTrue(sent_chunks[0].startswith("Ticket detectado (borrador): #90 (1/2)"))
        self.assertTrue(sent_chunks[1].startswith("Ticket detectado (borrador): #90 (2/2)"))
        self.assertIn("gasto | gasto | Otros | 1 | 100 | Itaú | 10/12/2026", sent_chunks[0])
        for chunk in sent_chunks:
            self.assertLessEqual(len(chunk), 3500)

        # Confirmar con "ok" guarda ambos lotes con claves separadas.
        ok_update, ok_context, _ = self.setup_context("ok")
        ok_context.application.bot_data["store"] = store
        await register(ok_update, ok_context)
        self.assertEqual(store.save.call_count, 2)
        self.assertEqual(store.save.call_args_list[0].args[1], "123:draft:90-p1")
        self.assertEqual(store.save.call_args_list[1].args[1], "123:draft:90-p2")
        self.assertEqual(store.save.call_args_list[0].args[0][0].values[0], "gasto")
        self.assertNotIn(123, bot._pending_receipts)

    async def test_handle_receipt_photo_error_paths_and_image_document(self):
        config = SimpleNamespace(
            allowed_users=frozenset({123}),
            timezone=ZoneInfo("UTC"),
            spreadsheet_name="2026",
            telegram_token="123:fake",
            ocr_lang="spa",
            tesseract_cmd="/usr/bin/tesseract",
        )

        def make_update(*, photo=None, document=None, caption=None, message_id=101):
            msg = SimpleNamespace(
                text=None,
                caption=caption,
                photo=photo,
                document=document,
                message_id=message_id,
                reply_text=AsyncMock(),
                reply_to_message=None,
            )
            store = Mock()
            store.resolve_account.return_value = "Itaú"
            store.infer_expense_types.return_value = ["Comida"]
            ctx = SimpleNamespace(
                bot=None,
                application=SimpleNamespace(bot_data={
                    "config": config, "store": store, "write_lock": asyncio.Lock(),
                }),
            )
            upd = SimpleNamespace(
                effective_message=msg,
                effective_chat=SimpleNamespace(id=123, type="private"),
                effective_user=SimpleNamespace(id=123),
            )
            return upd, ctx, store, msg

        # 1. Documento > 15 MB rechazado antes de descargar.
        upd, ctx, _, msg = make_update(
            document=SimpleNamespace(file_id="d1", mime_type="image/jpeg", file_size=20 * 1024 * 1024),
        )
        with patch.object(bot, "_download_telegram_file", new=AsyncMock()) as dl:
            await handle_receipt_photo(upd, ctx)
        dl.assert_not_awaited()
        self.assertIn("15 MB", msg.reply_text.call_args.args[0])

        # 2. Bytes descargados > 15 MB (cuando file_size venía None) rechazado tras descarga.
        upd, ctx, _, msg = make_update(
            document=SimpleNamespace(file_id="d2", mime_type="image/jpeg", file_size=None),
        )
        with patch.object(
            bot,
            "_download_telegram_file",
            new=AsyncMock(return_value=b"x" * (bot.MAX_RECEIPT_IMAGE_BYTES + 1)),
        ):
            await handle_receipt_photo(upd, ctx)
        self.assertIn("15 MB", msg.reply_text.call_args.args[0])

        # 3. Cuenta inválida en caption rechazada antes de descargar.
        upd, ctx, store, msg = make_update(
            photo=[SimpleNamespace(file_id="p1", file_size=100)],
            caption="invalida",
        )
        store.resolve_account.side_effect = InputError("Origen inválido: 'invalida'.")
        with patch.object(bot, "_download_telegram_file", new=AsyncMock()) as dl:
            await handle_receipt_photo(upd, ctx)
        dl.assert_not_awaited()
        self.assertIn("Origen inválido", msg.reply_text.call_args.args[0])

        # 4. OcrError mostrado al usuario.
        upd, ctx, _, msg = make_update(photo=[SimpleNamespace(file_id="p2", file_size=100)])
        with (
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"img")),
            patch.object(bot, "extract_text_from_image", side_effect=OcrError("Falta Tesseract")),
        ):
            await handle_receipt_photo(upd, ctx)
        self.assertEqual(msg.reply_text.call_args.args[0], "Falta Tesseract")

        # 5. Ticket sin ítems detectados.
        upd, ctx, _, msg = make_update(photo=[SimpleNamespace(file_id="p3", file_size=100)])
        with (
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"img")),
            patch.object(bot, "extract_text_from_image", return_value="TOTAL $ 0.00"),
        ):
            await handle_receipt_photo(upd, ctx)
        self.assertIn("No pude detectar productos", msg.reply_text.call_args.args[0])

        # 6. Imagen enviada como document image/jpeg + fallback si infer_expense_types falla.
        upd, ctx, store, msg = make_update(
            document=SimpleNamespace(file_id="d3", mime_type="image/jpeg", file_size=5000),
            message_id=106,
        )
        store.infer_expense_types.side_effect = RuntimeError("Sheets timeout")
        with (
            patch.object(bot, "_download_telegram_file", new=AsyncMock(return_value=b"img")),
            patch.object(bot, "extract_text_from_image", return_value="10/12/2026\nPAN FLAUTA 85.00") as ocr_mock,
            self.assertLogs("bot", level="WARNING"),
        ):
            await handle_receipt_photo(upd, ctx)
        ocr_mock.assert_called_once_with(b"img", lang="spa", tesseract_cmd="/usr/bin/tesseract")
        reply = msg.reply_text.call_args.args[0]
        self.assertIn("pan flauta | Otros | 1 | 85 | Itaú | 10/12/2026", reply)

    async def test_cancel_old_draft_with_same_text_keeps_newer_pending_draft(self):
        same_text = "pan flauta | Comida | 1 | 85 | Itaú | 10/12/2026"
        bot._pending_receipts[123] = [(same_text, "123:draft:99")]
        old_reply = f"Ticket detectado (borrador): #50\n{same_text}\n\nRespondé ok."
        update, context, _ = self.setup_context("cancelar", reply_text=old_reply)
        await register(update, context)
        self.assertEqual(bot._pending_receipts.get(123), [(same_text, "123:draft:99")])

    async def test_pasted_first_chunk_of_split_draft_keeps_second_chunk_pending(self):
        part1 = "pan flauta | Comida | 1 | 85 | Itaú | 10/12/2026"
        part2 = "leche | Comida | 2 | 50 | Itaú | 10/12/2026"
        bot._pending_receipts[123] = [
            (part1, "123:draft:90-p1"),
            (part2, "123:draft:90-p2"),
        ]
        pasted_part1 = (
            "Ticket detectado (borrador): #90 (1/2)\n"
            "pan flauta | Gustito | 1 | 85 | Itaú | 10/12/2026\n\n"
            'Respondé "ok" (o "si") para guardar.'
        )
        update, context, store = self.setup_context(pasted_part1)
        await register(update, context)
        store.save.assert_called_once()
        # Solo se eliminó la parte 1; la parte 2 sigue pendiente.
        self.assertEqual(bot._pending_receipts.get(123), [(part2, "123:draft:90-p2")])

        ok_update, ok_context, ok_store = self.setup_context("ok")
        await register(ok_update, ok_context)
        ok_store.save.assert_called_once()
        self.assertEqual(ok_store.save.call_args.args[1], "123:draft:90-p2")
        self.assertNotIn(123, bot._pending_receipts)


if __name__ == "__main__":
    unittest.main()
