"""
Pictures and PDFs on WhatsApp (apps/orders/whatsapp/documents.py, core/vision.py).

Mocked: Twilio (sending and the media download), the model that reads pictures. Everything between
is real: the webhook checks, the worker's function, the price preview and its אישור, and the same
order flow a typed message reaches.
"""
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from apps.catalog.models import SupplierProduct
from apps.catalog.price_parser import apply_price_changes, resolve_price_message, update_prices_from_message
from apps.orders.tests.test_webhook import (
    LOCMEM_CACHE, _flush_draft, make_product, make_supplier, make_user_with_profile,
)
from apps.orders.whatsapp import documents
from apps.orders.whatsapp.cache import save_cancel_offer, save_supplier_pending_order
from core import llm, vision
from core.models import AIUsage

PHONE = "+972501234567"
SEND = "apps.orders.whatsapp.validators.send_whatsapp_message"
DELAY = "apps.orders.tasks.process_document_message_task.delay"
MEDIA = "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1"
JPEG = "image/jpeg"

def build_text_pdf(text: str) -> bytes:
    """A valid one-page PDF with a text layer (offsets and xref computed, so a real reader accepts it)."""
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 300]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        None,
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    stream = f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode()
    objects[3] = b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream"
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)
    return out


TEXT_PDF = build_text_pdf("tomato 5.5 shekel per kilo and cucumber 3 shekel today")


def blank_pdf() -> bytes:
    import io
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def sent_texts(mock_send):
    return [call.args[1] for call in mock_send.call_args_list]


# ─────────────────────── core/vision.py ───────────────────────

class VisionTests(SimpleTestCase):

    def test_kinds(self):
        self.assertEqual(vision.kind_of("image/jpeg"), "image")
        self.assertEqual(vision.kind_of("IMAGE/PNG; x=y"), "image")
        self.assertEqual(vision.kind_of("application/pdf"), "pdf")
        self.assertEqual(vision.kind_of(vision.SHEET_TYPES[0]), "sheet")
        self.assertEqual(vision.kind_of("text/csv; charset=utf-8"), "csv")
        self.assertEqual(vision.kind_of(vision.DOCX_TYPE), "docx")
        self.assertEqual(vision.kind_of("text/plain"), "text")
        for other in ("audio/ogg", "application/zip", ""):
            self.assertIsNone(vision.kind_of(other))

    def test_excel_is_read_as_text_without_the_model(self):
        import io
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.append(["מוצר", "מחיר"])
        sheet.append(["עגבניה", 5.5])
        sheet.append(["מלפפון", 3.0])
        sheet.append([None, None])
        out = io.BytesIO()
        book.save(out)
        with patch("core.llm.complete_vision") as model:
            text = vision.extract_text(out.getvalue(), vision.SHEET_TYPES[0], "prices")
        model.assert_not_called()
        self.assertEqual(text, "מוצר מחיר\nעגבניה 5.5\nמלפפון 3")

    def test_csv_in_windows_hebrew_and_semicolons(self):
        data = "מוצר;מחיר\nעגבניה;5.5\nגזר;2.8\n".encode("cp1255")
        text = vision.extract_text(data, "text/csv", "prices")
        self.assertEqual(text, "מוצר מחיר\nעגבניה 5.5\nגזר 2.8")
        # an Excel content type holding a .csv is still read
        self.assertIn("גזר 2.8", vision.extract_text(data, "application/vnd.ms-excel", "prices"))

    def test_old_xls_is_refused(self):
        with self.assertRaises(vision.DocumentError):
            vision.extract_text(b"\xd0\xcf\x11\xe0\x00\x00binary", "application/vnd.ms-excel", "prices")

    def test_word_file_with_table_and_paragraphs(self):
        import io, zipfile

        body = (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            "<w:p><w:r><w:t>הזמנה</w:t></w:r></w:p>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>עגבניה</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>20</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            "</w:body></w:document>"
        )
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("word/document.xml", body)
        text = vision.extract_text(out.getvalue(), vision.DOCX_TYPE, "order")
        self.assertIn("עגבניה 20", text)
        self.assertIn("הזמנה", text)

    def test_plain_text_file(self):
        self.assertEqual(vision.extract_text("עגבניה 5\n".encode(), "text/plain", "prices"), "עגבניה 5")

    def test_a_picture_is_read_by_the_model_with_a_hint(self):
        with patch("core.llm.complete_vision", return_value="עגבנייה 5.5\nמלפפון 3") as read:
            text = vision.extract_text(b"jpegbytes", JPEG, "prices", ["עגבנייה", "מלפפון"])
        self.assertEqual(text, "עגבנייה 5.5\nמלפפון 3")
        prompt, images = read.call_args.args
        self.assertIn("עגבנייה, מלפפון", prompt)
        self.assertEqual(images, [(JPEG, b"jpegbytes")])

    def test_the_model_saying_none_means_no_list(self):
        with patch("core.llm.complete_vision", return_value="NONE"):
            self.assertEqual(vision.extract_text(b"x", JPEG, "order"), "")

    def test_a_pdf_with_text_is_read_without_the_model(self):
        with patch("core.llm.complete_vision") as read:
            text = vision.extract_text(TEXT_PDF, "application/pdf", "prices")
        read.assert_not_called()
        self.assertIn("tomato 5.5", text)

    def test_table_cells_stuck_together_in_a_pdf_are_separated(self):
        self.assertEqual(vision._unglue("עגבניה5.50\nפלפל אדום9.5\n20ק\"ג"), "עגבניה 5.50\nפלפל אדום 9.5\n20 ק\"ג")

    def test_a_pdf_with_nothing_to_read_is_an_error(self):
        with self.assertRaises(vision.DocumentError):
            vision.extract_text(blank_pdf(), "application/pdf", "prices")

    def test_a_broken_pdf_is_an_error(self):
        with self.assertRaises(vision.DocumentError):
            vision.extract_text(b"not a pdf", "application/pdf", "prices")

    def test_a_big_file_is_refused_before_anything_is_sent(self):
        with patch("core.llm.complete_vision") as read, patch.dict("os.environ", {"DOC_MAX_BYTES": "10"}):
            with self.assertRaises(vision.DocumentError) as ctx:
                vision.extract_text(b"x" * 11, JPEG, "prices")
        read.assert_not_called()
        self.assertIn("too large", str(ctx.exception))

    def test_other_types_are_refused(self):
        with self.assertRaises(vision.DocumentError):
            vision.extract_text(b"x", "application/zip", "prices")

    def test_a_model_failure_becomes_a_document_error(self):
        with patch("core.llm.complete_vision", side_effect=RuntimeError("down")):
            with self.assertRaises(vision.DocumentError):
                vision.extract_text(b"x", JPEG, "prices")


class CompleteVisionTests(TestCase):

    def test_openai_gets_the_picture_as_a_data_url_and_usage_is_recorded(self):
        client = MagicMock()
        client.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content="  עגבנייה 5 "))],
            usage=MagicMock(prompt_tokens=1200, completion_tokens=40),
        )
        with patch("core.llm.openai_client", return_value=client), patch.dict("os.environ", {"LLM_PROVIDER": "openai"}):
            text = llm.complete_vision("read it", [(JPEG, b"abc")])
        self.assertEqual(text, "עגבנייה 5")
        content = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        self.assertEqual(content[0]["image_url"]["url"], "data:image/jpeg;base64,YWJj")
        self.assertEqual(content[-1], {"type": "text", "text": "read it"})
        row = AIUsage.objects.get()
        self.assertEqual((row.kind, row.input_tokens, row.ok), ("document_read", 1200, True))

    def test_deepseek_cannot_read_pictures(self):
        with patch.dict("os.environ", {"LLM_PROVIDER": "deepseek"}):
            with self.assertRaises(RuntimeError):
                llm.complete_vision("read it", [(JPEG, b"abc")])
        self.assertFalse(AIUsage.objects.get().ok)


# ─────────────────────── the price parser, now in two halves ───────────────────────

class PriceParserSplitTests(TestCase):

    def setUp(self):
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")

    def test_resolving_writes_nothing(self):
        resolved = resolve_price_message("עגבניה 4.5")
        self.assertEqual([i["product_name"] for i in resolved["items"]], ["עגבניה"])
        self.assertEqual(SupplierProduct.objects.get().price_per_unit, Decimal("5.00"))

    def test_applying_writes_what_was_resolved(self):
        resolved = resolve_price_message("עגבניה 4.5")
        result = apply_price_changes(self.supplier, resolved, "עגבניה 4.5")
        self.assertEqual(result["updated"][0]["price"], "4.5")
        self.assertEqual(SupplierProduct.objects.get().price_per_unit, Decimal("4.5"))

    def test_the_one_step_function_is_unchanged(self):
        result = update_prices_from_message(self.supplier, "עגבניה 4.5")
        self.assertEqual(result["updated"][0]["product_name"], "עגבניה")
        self.assertEqual(SupplierProduct.objects.get().price_per_unit, Decimal("4.5"))


# ─────────────────────── the webhook: who may send a file ───────────────────────

class DocumentMediaTests(SimpleTestCase):

    def test_finds_the_first_picture_or_pdf_and_counts_them(self):
        post = {"NumMedia": "3", "MediaContentType0": "audio/ogg", "MediaUrl0": "u0",
                "MediaContentType1": "image/png", "MediaUrl1": "u1",
                "MediaContentType2": "application/pdf", "MediaUrl2": "u2"}
        self.assertEqual(documents.document_media(post), ("u1", "image/png", 2))

    def test_text_and_voice_are_not_documents(self):
        self.assertIsNone(documents.document_media({"Body": "5 עגבניות"}))
        self.assertIsNone(documents.document_media({"NumMedia": "1", "MediaContentType0": "audio/ogg", "MediaUrl0": "u"}))
        self.assertIsNone(documents.document_media({"NumMedia": "1", "MediaContentType0": "application/zip", "MediaUrl0": "u"}))
        self.assertEqual(documents.document_media({"NumMedia": "1", "MediaContentType0": vision.SHEET_TYPES[0], "MediaUrl0": "u"})[1], vision.SHEET_TYPES[0])


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class DocumentWebhookTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")

    def _file(self, phone, sid="SM1", content_type=JPEG, count=1):
        post = {"From": f"whatsapp:{phone}", "Body": "", "MessageSid": sid, "NumMedia": str(count)}
        for i in range(count):
            post[f"MediaContentType{i}"] = content_type
            post[f"MediaUrl{i}"] = MEDIA + str(i)
        return self.client.post("/whatsapp/webhook/", post)

    @patch(SEND)
    def test_a_customers_picture_goes_to_a_worker(self, mock_send):
        make_user_with_profile(phone=PHONE)
        with patch(DELAY) as delay:
            res = self._file(PHONE)
        self.assertEqual(res.status_code, 200)
        delay.assert_called_once_with(PHONE, None, MEDIA + "0", JPEG)
        mock_send.assert_not_called()

    @patch(SEND)
    def test_a_suppliers_pdf_goes_to_a_worker_with_the_supplier(self, mock_send):
        with patch(DELAY) as delay:
            self._file(self.supplier.whatsapp_number, content_type="application/pdf")
        delay.assert_called_once_with(self.supplier.whatsapp_number, self.supplier.id, MEDIA + "0", "application/pdf")

    @patch(SEND)
    def test_several_files_read_the_first_and_say_so(self, mock_send):
        make_user_with_profile(phone=PHONE)
        with patch(DELAY) as delay:
            self._file(PHONE, count=2)
        delay.assert_called_once()
        self.assertIn("רק את הראשון", sent_texts(mock_send)[0])

    @patch(SEND)
    def test_an_unregistered_number_is_not_read(self, mock_send):
        with patch(DELAY) as delay:
            self._file("+972500000009")
        delay.assert_not_called()
        self.assertIn("לא רשום", sent_texts(mock_send)[0])

    @patch(SEND)
    def test_turned_away_while_a_customer_has_a_question_to_answer(self, mock_send):
        make_user_with_profile(phone=PHONE)
        save_cancel_offer(PHONE, 1)
        with patch(DELAY) as delay:
            self._file(PHONE)
        delay.assert_not_called()
        self.assertEqual(sent_texts(mock_send), [documents.NOT_FOR_DOCUMENTS])

    @patch(SEND)
    def test_turned_away_while_a_supplier_has_an_order_to_answer(self, mock_send):
        save_supplier_pending_order(self.supplier.whatsapp_number, 1, [])
        with patch(DELAY) as delay:
            self._file(self.supplier.whatsapp_number)
        delay.assert_not_called()
        self.assertEqual(sent_texts(mock_send), [documents.NOT_FOR_DOCUMENTS])

    @patch(SEND)
    def test_too_many_files_in_an_hour_stop_costing_money(self, mock_send):
        make_user_with_profile(phone=PHONE)
        with patch(DELAY) as delay:
            for i in range(documents.per_hour_limit() + 3):
                self._file(PHONE, sid=f"SM{i}")
        self.assertEqual(delay.call_count, documents.per_hour_limit())
        self.assertEqual(len(sent_texts(mock_send)), 3)

    @patch(SEND)
    def test_when_the_worker_cannot_be_reached_the_sender_is_told(self, mock_send):
        make_user_with_profile(phone=PHONE)
        with patch(DELAY, side_effect=RuntimeError("broker down")):
            res = self._file(PHONE)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(sent_texts(mock_send), [documents.TRY_AGAIN])


# ─────────────────────── the worker: a supplier's price list ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class SupplierDocumentTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.cucumber = make_product("מלפפון")
        self.supplier = make_supplier("ספק א")
        self.phone = self.supplier.whatsapp_number
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.cucumber, price_per_unit="3.00")

    def _read(self, text):
        with patch("apps.orders.whatsapp.documents.download_media", return_value=b"x"), \
                patch("core.vision.extract_text", return_value=text):
            documents.process_document_message(self.phone, self.supplier.id, MEDIA, JPEG)

    def _say(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.phone}", "Body": body})

    def _price(self, product):
        return SupplierProduct.objects.get(supplier=self.supplier, product=product).price_per_unit

    @patch(SEND)
    def test_the_preview_shows_old_and_new_and_writes_nothing(self, mock_send):
        self._read("עגבניה 5.5\nמלפפון 3.2")
        message = sent_texts(mock_send)[-1]
        self.assertIn("עגבניה: 5.5₪ (היה 5₪)", message)
        self.assertIn("מלפפון: 3.2₪ (היה 3₪)", message)
        self.assertIn("*אישור*", message)
        self.assertEqual((self._price(self.tomato), self._price(self.cucumber)), (Decimal("5.00"), Decimal("3.00")))

    @patch(SEND)
    def test_a_big_jump_is_flagged(self, mock_send):
        self._read("עגבניה 5.5\nמלפפון 9")
        message = sent_texts(mock_send)[-1]
        self.assertIn("⚠️ מלפפון: 9₪ (היה 3₪, שינוי של 200%)", message)
        self.assertNotIn("⚠️ עגבניה", message)

    @patch(SEND)
    def test_אישור_writes_the_prices(self, mock_send):
        self._read("עגבניה 5.5\nמלפפון 3.2")
        self._say("אישור")
        self.assertEqual((self._price(self.tomato), self._price(self.cucumber)), (Decimal("5.5"), Decimal("3.2")))
        self.assertIn("מחירים עודכנו", sent_texts(mock_send)[-1])
        self._say("אישור")  # nothing waits any more: not applied twice
        self.assertEqual(self._price(self.tomato), Decimal("5.5"))

    @patch(SEND)
    def test_no_writes_nothing(self, mock_send):
        self._read("עגבניה 5.5")
        self._say("לא")
        self.assertEqual(self._price(self.tomato), Decimal("5.00"))
        self.assertEqual(sent_texts(mock_send)[-1], "בסדר, לא עודכן כלום.")

    @patch(SEND)
    def test_something_else_short_asks_again_and_keeps_the_preview(self, mock_send):
        self._read("עגבניה 5.5")
        self._say("מה?")
        self.assertIn("*אישור*", sent_texts(mock_send)[-1])
        self._say("אישור")
        self.assertEqual(self._price(self.tomato), Decimal("5.5"))

    @patch(SEND)
    def test_a_typed_price_list_replaces_the_preview(self, mock_send):
        self._read("עגבניה 5.5")
        with patch("apps.catalog.price_parser._parse_with_ai", return_value={"items": [], "unavailable": [], "unmatched": []}):
            self._say("עגבניה 4")  # a new price list, typed: it replaces the old preview (and also waits for אישור)
        self.assertEqual(self._price(self.tomato), Decimal("5.00"))
        self.assertIn("עגבניה: 4₪", sent_texts(mock_send)[-1])
        self._say("אישור")
        self.assertEqual(self._price(self.tomato), Decimal("4"))

    @patch(SEND)
    def test_an_order_waiting_for_the_supplier_wins_over_the_preview(self, mock_send):
        self._read("עגבניה 5.5")
        save_supplier_pending_order(self.phone, 999999, [])
        from apps.orders.whatsapp.supplier_flow import _handle_document_prices_reply

        # the order's אישור reaches the order's handler (None here), and must not write prices
        self.assertIsNone(_handle_document_prices_reply(self.phone, self.supplier, "אישור"))
        self.assertEqual(self._price(self.tomato), Decimal("5.00"))
        self.assertIn("הגיעה הזמנה לאישור", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_outside_the_suppliers_hours_the_file_is_turned_away_in_the_worker(self, mock_send):
        with patch("apps.orders.hours.suppliers_open", return_value=False), patch.dict("os.environ", {"HOURS_LIMIT_ENABLED": "1"}):
            self._read("עגבניה 5.5")
        self.assertEqual(self._price(self.tomato), Decimal("5.00"))
        self.assertIn("⏰", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_a_file_without_prices_gets_a_clear_answer(self, mock_send):
        self._read("")
        self.assertEqual(sent_texts(mock_send), [documents.NO_PRICES_IN_FILE])

    @patch(SEND)
    def test_text_that_matches_no_catalog_product_is_said_so(self, mock_send):
        with patch("apps.catalog.price_parser._parse_with_ai", return_value={"items": [], "unavailable": [], "unmatched": []}):
            self._read("משהו לא קשור 12")
        self.assertIn("לא זיהיתי מחירים", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_a_read_failure_is_reported_not_swallowed(self, mock_send):
        with patch("apps.orders.whatsapp.documents.download_media", return_value=b"x"), \
                patch("core.vision.extract_text", side_effect=vision.DocumentError("down")):
            documents.process_document_message(self.phone, self.supplier.id, MEDIA, JPEG)
        self.assertEqual(sent_texts(mock_send), [documents.TRY_AGAIN])

    @patch(SEND)
    def test_a_download_that_is_too_big_is_reported(self, mock_send):
        with patch("apps.orders.whatsapp.documents.download_media", side_effect=ValueError("file too large")):
            documents.process_document_message(self.phone, self.supplier.id, MEDIA, JPEG)
        self.assertIn("גדול מדי", sent_texts(mock_send)[0])


# ─────────────── a supplier's file: names the system is not sure of are asked about ───────────────

ADMIN = "+972509990000"


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True, ADMIN_WHATSAPP_NUMBER=ADMIN)
class SupplierDocumentQuestionTests(TestCase):

    def setUp(self):
        cache.clear()
        self.red = make_product("פלפל אדום")
        self.green = make_product("פלפל ירוק")
        self.dry = make_product("בצל יבש")
        self.purple = make_product("בצל סגול")
        self.lettuce = make_product("חסה")
        self.supplier = make_supplier("ספק א")
        self.phone = self.supplier.whatsapp_number

    def _read(self, items=(), unmatched=(), text="x"):
        resolved = {"items": list(items), "unavailable": [], "unmatched": list(unmatched)}
        with patch("apps.catalog.price_parser.resolve_price_message", return_value=resolved), \
                patch("apps.orders.whatsapp.documents.download_media", return_value=b"x"), \
                patch("core.vision.extract_text", return_value=text):
            documents.process_document_message(self.phone, self.supplier.id, MEDIA, JPEG)

    def _say(self, body, phone=None):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{phone or self.phone}", "Body": body})

    def _has_price(self, product):
        return SupplierProduct.objects.filter(supplier=self.supplier, product=product).exists()

    @patch(SEND)
    def test_a_pepper_without_a_colour_asks_which_pepper(self, mock_send):
        self._read([{"product_name": "פלפל אדום", "price": "9", "original": "פלפל 9", "confidence": "fuzzy"}])
        question = sent_texts(mock_send)[-1]
        self.assertIn("איזה פלפל", question)
        self.assertIn("אדום", question)
        self.assertIn("ירוק", question)
        self.assertFalse(self._has_price(self.red))
        self._say("ירוק")
        self.assertIn("פלפל ירוק: 9₪", sent_texts(mock_send)[-1])
        self._say("אישור")
        self.assertTrue(self._has_price(self.green))
        self.assertFalse(self._has_price(self.red))

    @patch(SEND)
    def test_a_generic_item_named_like_its_family_asks_which_kind(self, mock_send):
        caesar = make_product("חסה קיסר")
        make_product("חסה רומית")
        self._read([{"product_name": "חסה", "price": "4", "original": "חסה", "confidence": "exact"}])
        self.assertIn("איזה חסה", sent_texts(mock_send)[-1])
        self.assertFalse(self._has_price(self.lettuce))
        self._say("קיסר")
        self._say("אישור")
        self.assertTrue(self._has_price(caesar))
        self.assertFalse(self._has_price(self.lettuce))

    @patch(SEND)
    def test_שינוי_keeps_the_list_and_a_correction_line_is_merged_into_it(self, mock_send):
        caesar = make_product("חסה קיסר")
        make_product("חסה רומית")
        self._read([
            {"product_name": "פלפל אדום", "price": "9", "original": "פלפל אדום", "confidence": "exact"},
            {"product_name": "חסה קיסר", "price": "4", "original": "חסה קיסר", "confidence": "exact"},
        ])
        self._say("שינוי")
        self.assertIn("כתוב רק את השורות שרוצים לשנות", sent_texts(mock_send)[-1])
        correction = {"items": [{"product_name": "חסה קיסר", "price": "3.5", "original": "חסה קיסר", "confidence": "exact"}],
                      "unavailable": [], "unmatched": []}
        with patch("apps.catalog.price_parser.resolve_price_message", return_value=correction):
            self._say("חסה קיסר 3.5")
        preview = sent_texts(mock_send)[-1]
        self.assertIn("פלפל אדום: 9₪", preview)   # kept
        self.assertIn("חסה קיסר: 3.5₪", preview)  # changed
        self.assertFalse(self._has_price(self.red))  # nothing saved yet
        self._say("אישור")
        self.assertTrue(self._has_price(self.red))
        self.assertEqual(SupplierProduct.objects.get(supplier=self.supplier, product=caesar).price_per_unit, Decimal("3.5"))

    @patch(SEND)
    def test_a_correction_with_a_new_product_is_added_and_the_rest_stays(self, mock_send):
        self._read([{"product_name": "פלפל אדום", "price": "9", "original": "פלפל אדום", "confidence": "exact"}])
        correction = {"items": [{"product_name": "בצל סגול", "price": "3.8", "original": "בצל סגול", "confidence": "exact"}],
                      "unavailable": [], "unmatched": []}
        with patch("apps.catalog.price_parser.resolve_price_message", return_value=correction):
            self._say("בצל סגול 3.8")
        self._say("אישור")
        self.assertTrue(self._has_price(self.red))
        self.assertTrue(self._has_price(self.purple))

    @patch(SEND)
    def test_the_price_buttons_act_like_typing_the_word(self, mock_send):
        self._read([{"product_name": "פלפל אדום", "price": "9", "original": "פלפל אדום", "confidence": "exact"}])
        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.phone}", "Body": "אישור", "ButtonText": "אישור", "ButtonPayload": "prices_confirm"})
        self.assertTrue(self._has_price(self.red))

    @patch(SEND)
    def test_an_onion_without_a_colour_is_asked_even_when_the_dictionary_knew_it(self, mock_send):
        self._read([{"product_name": "בצל יבש", "price": "3", "original": "בצל", "confidence": "exact"}])
        self.assertIn("איזה בצל", sent_texts(mock_send)[-1])
        self._say("סגול")
        self._say("אישור")
        self.assertTrue(self._has_price(self.purple))
        self.assertFalse(self._has_price(self.dry))

    @patch(SEND)
    def test_a_named_kind_is_not_asked(self, mock_send):
        self._read([{"product_name": "בצל סגול", "price": "3.8", "original": "בצל סגול", "confidence": "exact"}])
        self.assertIn("*אישור*", sent_texts(mock_send)[-1])
        self.assertNotIn("איזה", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_a_reply_that_is_not_a_kind_asks_again(self, mock_send):
        self._read([{"product_name": "בצל יבש", "price": "3", "original": "בצל", "confidence": "exact"}])
        self._say("אולי")
        self.assertIn("לא הבנתי", sent_texts(mock_send)[-1])
        self._say("אישור")  # not an answer: the question stays
        self.assertIn("קודם צריך לענות", sent_texts(mock_send)[-1])
        self.assertFalse(self._has_price(self.dry))

    @patch(SEND)
    def test_skipping_a_pepper_leaves_it_out(self, mock_send):
        self._read([
            {"product_name": "פלפל אדום", "price": "9", "original": "פלפל", "confidence": "fuzzy"},
            {"product_name": "חסה", "price": "4", "original": "חסה", "confidence": "exact"},
        ])
        self._say("דלג")
        self._say("אישור")
        self.assertTrue(self._has_price(self.lettuce))
        self.assertFalse(self._has_price(self.red))

    @patch(SEND)
    def test_a_misspelling_asks_did_you_mean(self, mock_send):
        self._read(unmatched=[{"original": "חסא", "price": "4"}])
        self.assertIn("התכוונת ל*חסה*", sent_texts(mock_send)[-1])
        self._say("כן")
        self.assertIn("חסה: 4₪", sent_texts(mock_send)[-1])
        self._say("אישור")
        self.assertTrue(self._has_price(self.lettuce))

    @patch(SEND)
    def test_a_line_without_a_usable_price_is_not_asked_about(self, mock_send):
        self._read(
            items=[{"product_name": "חסה", "price": "4", "original": "חסה", "confidence": "exact"}],
            unmatched=[{"original": "מוצר מחיר", "price": ""}, {"original": "אפרסק 12 ב", "price": "X.XX"}],
        )
        message = sent_texts(mock_send)[-1]
        self.assertIn("*אישור*", message)
        self.assertNotIn("לא הבנתי: מוצר מחיר", message)  # a header is left out
        self.assertIn("לא הבנתי: אפרסק 12 ב", message)  # a line with digits is shown
        self._say("אישור")
        self.assertNotIn("לא זוהה", sent_texts(mock_send)[-1])  # said once, in the preview

    @patch(SEND)
    def test_a_price_the_model_lost_is_read_back_from_the_text(self, mock_send):
        self._read(unmatched=[{"original": "תפוז", "price": ""}], text="חסה 4, תפוז 6")
        self.assertIn("מוצר חדש", sent_texts(mock_send)[-1])
        self.assertIn("(6₪)", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_not_what_was_meant_becomes_a_new_product_question(self, mock_send):
        self._read(unmatched=[{"original": "חסא", "price": "4"}])
        self._say("לא")
        self.assertIn("מוצר חדש", sent_texts(mock_send)[-1])
        self.assertIn("לאישור המנהל", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_a_new_product_goes_to_the_admin_and_waits(self, mock_send):
        from apps.catalog.models import Product, ProductRequest

        self._read(
            items=[{"product_name": "חסה", "price": "4", "original": "חסה", "confidence": "exact"}],
            unmatched=[{"original": "תפוז 6", "price": "6"}],
        )
        self.assertIn("מוצר חדש", sent_texts(mock_send)[-1])
        self._say("כן")
        self.assertIn("🆕 תפוז: 6₪", sent_texts(mock_send)[-1])
        self._say("אישור")
        # the other prices are written at once; the new product only asks the admin
        self.assertTrue(self._has_price(self.lettuce))
        self.assertFalse(Product.objects.filter(name="תפוז").exists())
        request = ProductRequest.objects.get()
        self.assertEqual((request.name, request.price, request.status), ("תפוז", Decimal("6"), "pending"))
        to_admin = [call.args[1] for call in mock_send.call_args_list if call.args[0] == ADMIN]
        self.assertEqual(len(to_admin), 1)
        self.assertIn(f"#{request.id}", to_admin[0])
        self.assertIn("תפוז", to_admin[0])

    @patch(SEND)
    def test_the_admin_approves_and_the_product_and_price_appear(self, mock_send):
        from apps.catalog.models import Product, ProductRequest

        self._read(unmatched=[{"original": "תפוז", "price": "6"}])
        self._say("כן")
        self._say("אישור")
        request = ProductRequest.objects.get()
        self._say(f"אישור {request.id}", phone=ADMIN)
        product = Product.objects.get(name="תפוז")
        self.assertEqual(SupplierProduct.objects.get(supplier=self.supplier, product=product).price_per_unit, Decimal("6"))
        request.refresh_from_db()
        self.assertEqual(request.status, "approved")
        told = " ".join(call.args[1] for call in mock_send.call_args_list if call.args[0] == self.phone)
        self.assertIn("המוצר החדש אושר", told)

    @patch(SEND)
    def test_the_admin_can_rename_and_set_the_unit(self, mock_send):
        from apps.catalog.models import Product, ProductAlias, ProductRequest

        self._read(unmatched=[{"original": "כוסברא", "price": "3"}])
        self._say("כן")
        self._say("אישור")
        request = ProductRequest.objects.get()
        self._say(f"אישור {request.id} כוסברה אגודה", phone=ADMIN)
        product = Product.objects.get(name="כוסברה")
        self.assertEqual(product.unit, "bundle")
        self.assertTrue(ProductAlias.objects.filter(alias="כוסברא", product=product).exists())

    @patch(SEND)
    def test_the_admin_rejects(self, mock_send):
        from apps.catalog.models import Product, ProductRequest

        self._read(unmatched=[{"original": "תפוז", "price": "6"}])
        self._say("כן")
        self._say("אישור")
        request = ProductRequest.objects.get()
        self._say(f"דחה {request.id}", phone=ADMIN)
        request.refresh_from_db()
        self.assertEqual(request.status, "rejected")
        self.assertFalse(Product.objects.filter(name="תפוז").exists())

    @patch(SEND)
    def test_no_to_a_new_product_asks_nobody(self, mock_send):
        from apps.catalog.models import ProductRequest

        self._read(
            items=[{"product_name": "חסה", "price": "4", "original": "חסה", "confidence": "exact"}],
            unmatched=[{"original": "תפוז", "price": "6"}],
        )
        self._say("לא")
        self._say("אישור")
        self.assertFalse(ProductRequest.objects.exists())
        self.assertTrue(self._has_price(self.lettuce))

    @patch(SEND)
    def test_only_the_admin_can_decide(self, mock_send):
        from apps.catalog.models import ProductRequest

        self._read(unmatched=[{"original": "תפוז", "price": "6"}])
        self._say("כן")
        self._say("אישור")
        request = ProductRequest.objects.get()
        self._say(f"אישור {request.id}")  # the supplier, not the admin
        request.refresh_from_db()
        self.assertEqual(request.status, "pending")


# ─────────────────────── the worker: a customer's order list ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class CustomerDocumentTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        make_user_with_profile(phone=PHONE)

    def _read(self, text):
        with patch("apps.orders.whatsapp.documents.download_media", return_value=b"x"), \
                patch("core.vision.extract_text", return_value=text) as extract:
            documents.process_document_message(PHONE, None, MEDIA, JPEG)
        return extract

    @patch(SEND)
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_a_photographed_list_becomes_the_usual_offer_with_what_was_read(self, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]
        extract = self._read("5 קילו עגבניה")
        _flush_draft(PHONE)
        self.assertEqual(extract.call_args.args[2], "order")
        mock_parse.assert_called_once_with("5 קילו עגבניה", ["עגבניה"])
        message = sent_texts(mock_send)[-1]
        self.assertIn("אישור", message)
        self.assertIn("📷 קראתי מהקובץ:\n5 קילו עגבניה", message)
        self.assertIsNone(documents.read_text_for(PHONE))  # said once

    @patch(SEND)
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_nothing_is_ordered_until_אישור(self, mock_parse, mock_send):
        from apps.orders.models import OrderRequest

        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]
        self._read("5 קילו עגבניה")
        _flush_draft(PHONE)
        self.assertFalse(OrderRequest.objects.exists())

    @patch(SEND)
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_a_clean_list_still_waits_for_the_customer(self, mock_parse, mock_send):
        from apps.orders.models import OrderRequest

        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]
        self._read("5 קילו עגבניה")
        _flush_draft(PHONE)
        self.assertIn("*אישור*", sent_texts(mock_send)[-1])
        self.assertFalse(OrderRequest.objects.exists())

    @patch(SEND)
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_an_unrecognized_line_is_shown_before_asking(self, mock_parse, mock_send):
        mock_parse.return_value = [
            {"product_name": "עגבניה", "quantity": Decimal("5")}, {"product_name": "תפוזים", "quantity": Decimal("1")},
        ]
        self._read("5 עגבניה\nתפוזים")
        _flush_draft(PHONE)
        self.assertIn("לא זוהה: תפוזים", sent_texts(mock_send)[-1])

    @patch(SEND)
    def test_a_picture_without_an_order_says_so(self, mock_send):
        self._read("")
        self.assertEqual(sent_texts(mock_send), [documents.NO_ORDER_IN_FILE])

    @patch(SEND)
    def test_a_question_asked_while_reading_wins(self, mock_send):
        save_cancel_offer(PHONE, 1)
        with patch("apps.orders.whatsapp.user_flow._handle_order_text") as handler:
            self._read("5 קילו עגבניה")
        handler.assert_not_called()
        self.assertEqual(sent_texts(mock_send), [documents.NOT_FOR_DOCUMENTS])
