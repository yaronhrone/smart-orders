"""
Tests for apps/orders/whatsapp_webhook.py.

External dependencies mocked:
  - send_whatsapp_message  (Twilio)
  - parse_customer_order   (OpenAI)
  - update_prices_from_message (OpenAI, in supplier price-update path)

Cache is overridden to LocMemCache so tests are isolated.
"""
import json
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.contrib.auth import get_user_model
from django.utils import timezone as django_timezone

from apps.catalog.models import Product, Supplier, SupplierProduct, Region, Unit
from apps.orders.models import OrderBatch, OrderRequest, OrderRequestProduct, SupplierConfirmation
from apps.orders.tests.factories import make_order
from apps.orders.whatsapp import (
    _parse_delivery_eta,
    _parse_supplier_reply,
    save_pending_order,
    save_supplier_pending_order,
)
from apps.orders.whatsapp.cache import get_draft_order
from apps.users.models import Profile

User = get_user_model()

LOCMEM_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

_counter = 0


def _unique_phone():
    global _counter
    _counter += 1
    return f"+9720{_counter:08d}"


def make_supplier(name, region=Region.CENTER, minimum_order=0):
    phone = _unique_phone()
    return Supplier.objects.create(
        name=name, phone=phone, whatsapp_number=phone,
        region=region, minimum_order=minimum_order,
    )


def make_product(name):
    return Product.objects.create(name=name, unit=Unit.KG)


def make_user_with_profile(email="user@test.com", phone="+972501234567", region=Region.CENTER):
    user = User.objects.create_user(email=email, password="pass")
    Profile.objects.create(user=user, phone=phone, region=region)
    return user


def _flush_draft(phone, is_grace_retry=False):
    """
    A new order no longer prices/replies inline — it merges into a draft and
    schedules dispatch_draft_order_task to fire after the debounce window.
    Tests run with no Celery worker consuming the broker, so simulate "the
    debounce window elapsed" by invoking the task directly, synchronously,
    with the draft's current generation.
    """
    from apps.orders.tasks import dispatch_draft_order_task
    from apps.orders.whatsapp.cache import get_draft_order

    draft = get_draft_order(phone)
    if draft is not None:
        dispatch_draft_order_task(phone, draft["generation"], is_grace_retry=is_grace_retry)


# ─────────────────────── _parse_supplier_reply (pure) ───────────────────────

class ParseSupplierReplyTests(TestCase):

    def _products(self):
        return [
            {"orp_id": 1, "product_name": "עגבניה", "quantity": "20", "unit": 'ק"ג'},
            {"orp_id": 2, "product_name": "גזר", "quantity": "15", "unit": 'ק"ג'},
        ]

    def test_confirm_word_returns_all_products(self):
        """'אישור' returns all products at their full requested quantity."""
        confirmed, _ = _parse_supplier_reply("אישור", self._products())
        self.assertEqual(confirmed[1], Decimal("20"))
        self.assertEqual(confirmed[2], Decimal("15"))

    def test_ok_english_confirms_all(self):
        confirmed, _ = _parse_supplier_reply("ok", self._products())
        self.assertEqual(len(confirmed), 2)

    def test_thumbsup_emoji_confirms_all(self):
        confirmed, _ = _parse_supplier_reply("👍", self._products())
        self.assertEqual(len(confirmed), 2)

    def test_partial_reply_by_name(self):
        """Product name followed by number updates that product's qty."""
        confirmed, _ = _parse_supplier_reply("עגבניה: 18", self._products())
        self.assertEqual(confirmed[1], Decimal("18"))
        self.assertNotIn(2, confirmed)

    def test_single_product_lone_number(self):
        """Single product + bare number → treated as its quantity."""
        products = [{"orp_id": 5, "product_name": "עגבניה", "quantity": "10", "unit": 'ק"ג'}]
        confirmed, _ = _parse_supplier_reply("25", products)
        self.assertEqual(confirmed[5], Decimal("25"))

    def test_unrecognized_reply_returns_empty(self):
        """Gibberish → no confirmations."""
        confirmed, missing = _parse_supplier_reply("בדיקה בדיקה", self._products())
        self.assertEqual(confirmed, {})
        self.assertEqual(missing, [])

    def test_single_product_lone_number_not_applied_to_multi(self):
        """Lone number is NOT auto-applied when there are multiple products."""
        confirmed, _ = _parse_supplier_reply("25", self._products())
        self.assertEqual(confirmed, {})

    def test_missing_matches_plural_of_catalog_spelling(self):
        """
        The catalog's canonical name is "עגבנייה" (double yud) while suppliers
        write "עגבניות". The prefix heuristic cannot bridge that two-letter
        suffix, so the alias dictionary has to — otherwise the reply confirms
        the very item the supplier just declared out of stock.
        """
        products = [
            {"orp_id": 1, "product_name": "עגבנייה", "quantity": "20", "unit": 'ק"ג'},
            {"orp_id": 2, "product_name": "גזר", "quantity": "15", "unit": 'ק"ג'},
        ]
        confirmed, missing = _parse_supplier_reply("חסר עגבניות, שאר אישור", products)
        self.assertEqual([p["orp_id"] for p in missing], [1])
        self.assertNotIn(1, confirmed)
        self.assertEqual(confirmed[2], Decimal("15"))

    def test_missing_matches_plural_of_multiword_product(self):
        """Same path for a two-word product: 'אין בצלים' → 'בצל יבש' is missing."""
        products = [
            {"orp_id": 1, "product_name": "בצל יבש", "quantity": "40", "unit": 'ק"ג'},
            {"orp_id": 2, "product_name": "גזר", "quantity": "15", "unit": 'ק"ג'},
        ]
        confirmed, missing = _parse_supplier_reply("אין בצלים, השאר אישור", products)
        self.assertEqual([p["orp_id"] for p in missing], [1])
        self.assertEqual(confirmed[2], Decimal("15"))


# ─────────────────────── _parse_delivery_eta (pure) ───────────────────────

class ParseDeliveryEtaTests(TestCase):

    def test_absolute_time_with_arrival_verb(self):
        self.assertEqual(_parse_delivery_eta("אישור, יגיע עד 14:00").strftime("%H:%M"), "14:00")

    def test_absolute_time_with_different_phrasing(self):
        self.assertEqual(
            _parse_delivery_eta("אישור, המשלוח יגיע בסביבות השעה 09:30").strftime("%H:%M"), "09:30"
        )

    def test_no_eta_mentioned_returns_none(self):
        self.assertIsNone(_parse_delivery_eta("אישור"))

    def test_bare_cutoff_phrasing_is_not_mistaken_for_an_eta(self):
        """"ניתן לשנות עד 14:00" is a change-cutoff (_parse_supplier_cutoff's job), not an ETA."""
        self.assertIsNone(_parse_delivery_eta("אישור, ניתן לשנות עד 14:00"))

    def test_relative_hour_word(self):
        eta = _parse_delivery_eta("אישור, תוך שעה")
        expected = (django_timezone.localtime() + timedelta(hours=1)).time()
        self.assertEqual(eta.strftime("%H:%M"), expected.strftime("%H:%M"))

    def test_relative_two_hours_word(self):
        eta = _parse_delivery_eta("אישור, תוך שעתיים")
        expected = (django_timezone.localtime() + timedelta(hours=2)).time()
        self.assertEqual(eta.strftime("%H:%M"), expected.strftime("%H:%M"))

    def test_relative_numeric_hours(self):
        eta = _parse_delivery_eta("אישור, תוך 3 שעות")
        expected = (django_timezone.localtime() + timedelta(hours=3)).time()
        self.assertEqual(eta.strftime("%H:%M"), expected.strftime("%H:%M"))


# ─────────────────────── Webhook routing ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class WebhookRoutingTests(TestCase):

    def setUp(self):
        cache.clear()

    def test_get_returns_405(self):
        res = self.client.get("/whatsapp/webhook/")
        self.assertEqual(res.status_code, 405)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.whatsapp._handle_supplier_flow")
    def test_known_supplier_phone_routes_to_supplier_flow(self, mock_supplier, mock_send):
        mock_supplier.return_value = __import__("django.http", fromlist=["HttpResponse"]).HttpResponse(status=200)
        supplier = make_supplier("ספק א")
        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{supplier.whatsapp_number}",
            "Body": "אישור",
        })
        mock_supplier.assert_called_once()

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.whatsapp._handle_user_flow")
    def test_unknown_phone_routes_to_user_flow(self, mock_user, mock_send):
        mock_user.return_value = __import__("django.http", fromlist=["HttpResponse"]).HttpResponse(status=200)
        self.client.post("/whatsapp/webhook/", {
            "From": "whatsapp:+972509999999",
            "Body": "שלום",
        })
        mock_user.assert_called_once()


# ─────────────────────── User: new order flow ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class UserNewOrderFlowTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.carrot, price_per_unit="3.00")

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{phone}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_unknown_phone_sends_not_registered_message(self, mock_send):
        """Phone not in any Profile → 'not registered' message."""
        self._post("+972500000001", "5 עגבניות")
        mock_send.assert_called_once()
        self.assertIn("לא רשום", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_valid_order_sends_options_and_caches(self, mock_parse, mock_send):
        """Registered user sends valid order → receives both options, cache updated."""
        user = make_user_with_profile(phone="+972501111111")
        mock_parse.return_value = [
            {"product_name": "עגבניה", "quantity": Decimal("5")},
            {"product_name": "גזר", "quantity": Decimal("10")},
        ]

        self._post("+972501111111", "5 עגבניות ו-10 גזר")
        _flush_draft("+972501111111")

        mock_send.assert_called_once()
        msg = mock_send.call_args[0][1]
        self.assertIn("עגבניה", msg)
        self.assertIn("גזר", msg)

        # Cache must contain pending order
        cached = cache.get(f"whatsapp_order:+972501111111")
        self.assertIsNotNone(cached)
        data = json.loads(cached)
        self.assertIn("cheapest", data)
        self.assertNotIn("fewest", data)
        self.assertIn("user_id", data)
        self.assertEqual(data["user_id"], user.id)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_ai_parse_failure_sends_help_message(self, mock_parse, mock_send):
        """AI error → user gets a 'couldn't understand' message."""
        make_user_with_profile(phone="+972502222222")
        mock_parse.side_effect = ValueError("no_items")

        self._post("+972502222222", "בלה בלה")

        mock_send.assert_called_once()
        self.assertIn("לא הצלחתי", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_all_products_unrecognized_sends_warning(self, mock_parse, mock_send):
        """All parsed products not in catalog → 'no known products' message."""
        make_user_with_profile(phone="+972503333333")
        mock_parse.return_value = [
            {"product_name": "אבטיח ירחי", "quantity": Decimal("5")},
        ]

        self._post("+972503333333", "5 אבטיחים ירחיים")
        _flush_draft("+972503333333")

        mock_send.assert_called_once()
        self.assertIn("לא זיהיתי", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_partial_unrecognized_adds_warning_to_options(self, mock_parse, mock_send):
        """Some recognized, some not → options shown + warning about unrecognized."""
        make_user_with_profile(phone="+972504444444")
        mock_parse.return_value = [
            {"product_name": "עגבניה", "quantity": Decimal("5")},
            {"product_name": "מוצר_לא_קיים", "quantity": Decimal("3")},
        ]

        self._post("+972504444444", "5 עגבניות ו-3 מוצר_לא_קיים")
        _flush_draft("+972504444444")

        mock_send.assert_called_once()
        msg = mock_send.call_args[0][1]
        self.assertIn("עגבניה", msg)
        self.assertIn("⚠️", msg)
        self.assertIn("מוצר_לא_קיים", msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_phone_with_local_format_resolved(self, mock_parse, mock_send):
        """Profile with 0XXXXXXXXX format is found even if WhatsApp sends +972XXXXXXXXX."""
        user = User.objects.create_user(email="local@test.com", password="pass")
        Profile.objects.create(user=user, phone="0501234567", region=Region.CENTER)
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]

        self._post("+972501234567", "5 עגבניות")
        _flush_draft("+972501234567")

        # Should reach suggest_order (not "not registered")
        msg = mock_send.call_args[0][1]
        self.assertNotIn("לא רשום", msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_one_unavailable_product_does_not_block_the_rest(self, mock_parse, mock_send):
        """
        Regression: a single product with zero suppliers in the region used
        to fail the ENTIRE order (suggest_order -> ValueError), losing every
        other perfectly orderable item along with it. The rest must still
        be offered, with the unavailable one reported alongside it.
        """
        onion = make_product("בצל")  # deliberately no SupplierProduct at all
        make_user_with_profile(phone="+972505555555")
        mock_parse.return_value = [
            {"product_name": "עגבניה", "quantity": Decimal("5")},
            {"product_name": "בצל", "quantity": Decimal("3")},
            {"product_name": "גזר", "quantity": Decimal("10")},
        ]

        self._post("+972505555555", "5 עגבניה, 3 בצל, 10 גזר")
        _flush_draft("+972505555555")

        msg = mock_send.call_args[0][1]
        self.assertIn("עגבניה", msg)
        self.assertIn("גזר", msg)
        self.assertIn("בצל", msg)
        self.assertIn("אין ספק שיכול לספק", msg)
        # The rest still priced and offered — not the generic hard-fail message.
        self.assertIn("₪", msg)

        cached = json.loads(cache.get("whatsapp_order:+972505555555"))
        cached_product_ids = {p["product_id"] for p in cached["products"]}
        self.assertNotIn(onion.id, cached_product_ids)
        self.assertEqual(cached_product_ids, {self.tomato.id, self.carrot.id})


# ─────────────────────── User: confirmation flow ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class UserConfirmationFlowTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        self.user = make_user_with_profile(phone="+972505555555")

    def _seed_cache(self, phone):
        """Put a fake pending order into the cache."""
        cheapest = {
            "scenario": "cheapest",
            "total_price": "50.00",
            "supplier_count": 1,
            "products": [
                {
                    "product_id": self.tomato.id,
                    "product_name": "עגבניה",
                    "unit": 'ק"ג',
                    "quantity": "10",
                    "unit_price": "5.00",
                    "subtotal": "50.00",
                    "supplier_id": self.supplier.id,
                    "supplier_name": "ספק א",
                }
            ],
        }
        save_pending_order(
            phone, cheapest,
            products=[{"product_id": self.tomato.id, "quantity": "10"}],
            user_id=self.user.id,
            region=Region.CENTER,
        )

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{phone}",
            "Body": body,
        })

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_reply_aleph_builds_cheapest_order(self, mock_send_webhook, mock_send_whatsapp, mock_supplier_task):
        """Replying 'א' selects cheapest scenario and builds DB order."""
        self._seed_cache("+972505555555")

        self._post("+972505555555", "א")

        order = OrderRequest.objects.filter(user=self.user).first()
        self.assertIsNotNone(order)
        self.assertEqual(order.status, OrderRequest.Status.SENT)

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_only_a_confirmation_word_confirms(self, mock_send, mock_supplier_task):
        """A confirmation word places the order, in every spelling the customer uses."""
        for word in ("אישור", "כן", "בסדר", "👍", "אישור!"):
            with self.subTest(word=word):
                OrderRequest.objects.all().delete()
                self._seed_cache("+972505555555")
                self._post("+972505555555", word)
                self.assertIsNone(cache.get("whatsapp_order:+972505555555"))
                self.assertIsNotNone(OrderRequest.objects.filter(user=self.user).first())

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_any_other_text_does_not_confirm_and_keeps_the_offer(self, mock_send, mock_supplier_task):
        """'שלום' or a complaint is not a yes: nothing is built or sent, the offer stays, the customer is told how to answer."""
        for text in ("שלום", "אני לא מרוצה מהספק", "למה זה מפוצל?", "תוסיף עוד 5 קילו מלפפון"):
            with self.subTest(text=text):
                self._seed_cache("+972505555555")
                mock_send.reset_mock()
                self._post("+972505555555", text)
                self.assertIsNotNone(cache.get("whatsapp_order:+972505555555"))
                self.assertFalse(OrderRequest.objects.filter(user=self.user).exists())
                self.assertIn("*אישור*", mock_send.call_args[0][1])
                self.assertIn("*לא*", mock_send.call_args[0][1])

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_clears_cache(self, mock_send, mock_supplier_task):
        """After confirming, pending order is removed from cache."""
        self._seed_cache("+972505555555")

        self._post("+972505555555", "א")

        self.assertIsNone(cache.get("whatsapp_order:+972505555555"))

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_sends_supplier_whatsapp(self, mock_send_webhook, mock_send_whatsapp, mock_supplier_task):
        """Supplier receives a WhatsApp order-notification message when user confirms."""
        self._seed_cache("+972505555555")

        self._post("+972505555555", "א")

        # Sent inline, before the customer is told "sent", and not queued in Celery.
        mock_supplier_task.delay.assert_not_called()
        supplier_msgs = [c[0][1] for c in mock_send_webhook.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(len(supplier_msgs), 1)
        self.assertIn("להזמין", supplier_msgs[0])

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_supplier_message_that_fails_is_not_reported_as_sent(self, mock_send_webhook, mock_send_whatsapp, mock_supplier_task):
        self._seed_cache("+972505555555")

        def fail_for_supplier(to_number, body):
            if to_number == self.supplier.whatsapp_number:
                raise Exception("exceeded the 50 daily messages limit")
        mock_send_webhook.side_effect = fail_for_supplier

        self._post("+972505555555", "א")

        customer_msg = [c[0][1] for c in mock_send_webhook.call_args_list if c[0][0] == "+972505555555"][-1]
        self.assertNotIn("✅ אושר", customer_msg)
        self.assertIn("לא הצלחנו לשלוח", customer_msg)
        self.assertIn(self.supplier.name, customer_msg)
        order = OrderRequest.objects.get(user=self.user)
        self.assertEqual(order.status, OrderRequest.Status.CANCELLED)
        self.assertIsNone(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_with_buttons")
    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_confirmation_carries_a_cancel_button(self, mock_send_webhook, mock_send_whatsapp, mock_supplier_task, mock_buttons):
        self._seed_cache("+972505555555")

        self._post("+972505555555", "א")

        customer = [c[0] for c in mock_buttons.call_args_list if c[0][0] == "+972505555555"]
        self.assertEqual(customer[-1][2], "cancelorder")
        self.assertIn("אושר", customer[-1][1])

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_saves_supplier_pending_in_cache(self, mock_send_webhook, mock_send_whatsapp, mock_supplier_task):
        """After confirmation, supplier's pending order is cached for their reply."""
        self._seed_cache("+972505555555")

        self._post("+972505555555", "א")

        supplier_cache = cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}")
        self.assertIsNotNone(supplier_cache)


# ─────────────────────── User: minimum-order scenario filtering ─────────────
#
# suggest_order() itself is mocked (its real assignment/minimum-enforcement
# logic is exercised elsewhere) — these target only what _handle_new_order
# does with the minimum_issues it gets back: whether it still offers a
# scenario that can't actually be ordered.

def _scenario(price, supplier_name="ספק"):
    return {
        "scenario": "x",
        "total_price": price,
        "supplier_count": 1,
        "products": [{
            "product_id": 1, "product_name": "עגבניה", "unit": 'ק"ג',
            "quantity": "10", "unit_price": price, "subtotal": price,
            "supplier_id": 1, "supplier_name": supplier_name,
        }],
    }


def _issue(supplier_name, missing="900.00"):
    return [{
        "supplier_id": 2, "supplier_name": supplier_name,
        "current_total": "20.00", "minimum_required": "1000.00",
        "missing_amount": missing,
    }]


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class ExpiredOfferTests(TestCase):
    """The offer waits in Redis for SESSION_TTL; after that a bare "אישור" must say so."""

    PHONE = "+972507777777"

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        self.user = make_user_with_profile(phone=self.PHONE)

    def _post(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": body})

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_offer_tells_the_customer_how_long_it_is_valid(self, mock_suggest, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00"),
            "minimum_issues": {"cheapest": []},
        }

        self._post("10 עגבניות")
        _flush_draft(self.PHONE)

        msg = mock_send.call_args[0][1]
        self.assertIn("ענה *אישור*", msg)
        self.assertIn("ההצעה תקפה לשעה", msg)
        self.assertIn("לשלוח את ההזמנה מחדש", msg)

    @patch("apps.orders.whatsapp.cache.DRAFT_DEBOUNCE_SECONDS", 0)
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_with_no_waiting_window_the_offer_comes_at_once(self, mock_suggest, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00"),
            "minimum_issues": {"cheapest": []},
        }

        self._post("10 עגבניות")  # no _flush_draft: nothing to wait for

        self.assertIn("ענה *אישור*", mock_send.call_args[0][1])
        self.assertIsNotNone(cache.get(f"whatsapp_order:{self.PHONE}"))

    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirming_after_the_offer_expired_says_to_resend(self, mock_send, mock_parse):
        # nothing in the cache: the offer expired (or never existed)
        for word in ("אישור", "אישור!", " כן ", "OK"):
            with self.subTest(word=word):
                mock_send.reset_mock()
                response = self._post(word)

                self.assertEqual(response.status_code, 200)
                msg = mock_send.call_args[0][1]
                self.assertIn("אין כרגע הזמנה שממתינה לאישור", msg)
                self.assertIn("צריך לשלוח את ההזמנה מחדש", msg)
        mock_parse.assert_not_called()  # never read as a new order
        self.assertFalse(OrderRequest.objects.filter(user=self.user).exists())

    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_stale_confirmation_is_not_read_as_an_update_to_an_open_order(self, mock_send, mock_parse):
        make_order(self.user, self.supplier, status=OrderRequest.Status.SENT)

        self._post("אישור")

        self.assertIn("אין כרגע הזמנה שממתינה לאישור", mock_send.call_args[0][1])
        mock_parse.assert_not_called()

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirming_in_time_still_creates_the_order(self, mock_send, mock_send_wa, mock_supplier_task):
        cheapest = _scenario("50.00")
        save_pending_order(
            self.PHONE, cheapest,
            products=[{"product_id": self.tomato.id, "quantity": "10"}],
            user_id=self.user.id, region=Region.CENTER,
        )

        self._post("אישור")

        order = OrderRequest.objects.get(user=self.user)
        self.assertEqual(order.status, OrderRequest.Status.SENT)
        self.assertIsNone(cache.get(f"whatsapp_order:{self.PHONE}"))

    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_ordinary_text_is_still_treated_as_a_new_order(self, mock_send, mock_parse):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]

        self._post("10 קילו עגבניות")

        mock_parse.assert_called_once()


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class MinimumScenarioFilteringTests(TestCase):

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        self.user = make_user_with_profile(phone="+972506666666")

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{phone}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_both_valid_offers_only_the_cheapest(self, mock_suggest, mock_parse, mock_send):
        """One option, not an א/ב choice: when both scenarios clear their
        minimums, the customer is offered just the cheaper one."""
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00", supplier_name="ספק זול"),
            "minimum_issues": {"cheapest": []},
        }

        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")

        msg = mock_send.call_args[0][1]
        self.assertNotIn("*א*", msg)
        self.assertNotIn("*ב*", msg)
        self.assertIn("ענה *אישור*", msg)
        self.assertIn("ספק זול", msg)
        self.assertNotIn("ספק יקר", msg)
        data = json.loads(cache.get("whatsapp_order:+972506666666"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_same_price_scenarios_still_checked_for_minimum(self, mock_suggest, mock_parse, mock_send):
        """
        Regression: the offered basket ending up at one supplier, with the exact same
        total price (the common case — one dominant supplier for everything)
        used to take the single-confirm shortcut unconditionally, without
        ever checking whether that shared total actually clears its
        supplier's minimum. The customer got a bare "✅ ... ענה אישור" and
        only found out it would be rejected after replying, losing the whole
        basket with no grace period — see _handle_user_flow's dead-code-ish
        scenario_issues safety net, which this bug is what actually reached.
        """
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("20.00", supplier_name="ספק גדול"),
            "minimum_issues": {
                "cheapest": _issue("ספק גדול"),
            },
        }

        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")

        msg = mock_send.call_args[0][1]
        self.assertIn("⛔", msg)
        self.assertNotIn("ענה *אישור*", msg)
        # Same as the "both fail minimum" path elsewhere — held as a draft
        # with a grace window, not silently confirmable, and no stale
        # whatsapp_order cache waiting to fool the old scenario_issues check.
        self.assertIsNone(cache.get("whatsapp_order:+972506666666"))

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    @patch("apps.orders.services.build_order")
    def test_single_scenario_confirms_on_the_confirmation_word(
        self, mock_build, mock_suggest, mock_parse, mock_send, mock_supplier_task
    ):
        """The single offered scenario is confirmed by an explicit confirmation word."""
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00"),
            "minimum_issues": {"cheapest": []},
        }
        order = make_order(self.user, make_supplier("ספק זול"), total_price=Decimal("50.00"))
        # Only stands in for build_order's return value; dated yesterday so it
        # isn't mistaken for an order the customer already has open today.
        OrderBatch.objects.filter(pk=order.batch_id).update(created_at=django_timezone.now() - timedelta(days=1))
        mock_build.return_value = (order.batch, [order], {})

        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")
        self._post("+972506666666", "אישור")

        self.assertIsNone(cache.get("whatsapp_order:+972506666666"))
        mock_build.assert_called_once()

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_both_failing_minimum_offers_nothing_to_confirm(self, mock_suggest, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00", supplier_name="ספק קטן"),
            "minimum_issues": {
                "cheapest": _issue("ספק קטן"),
            },
        }

        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")

        msg = mock_send.call_args[0][1]
        self.assertIn("⛔", msg)
        self.assertNotIn("*א*", msg)
        self.assertNotIn("ענה *אישור*", msg)
        self.assertIsNone(cache.get("whatsapp_order:+972506666666"))

    @patch("apps.orders.tasks.dispatch_draft_order_task.apply_async")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_both_failing_minimum_holds_a_grace_draft_instead_of_dropping(
        self, mock_suggest, mock_parse, mock_send, mock_apply_async
    ):
        """
        Regression: a basket that clears no supplier's minimum used to be
        dropped outright, forcing the customer to retype the whole order.
        It should instead be held as a draft so a top-up message can merge
        into it, with a follow-up task scheduled to give up later if nobody does.
        """
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00", supplier_name="ספק קטן"),
            "minimum_issues": {
                "cheapest": _issue("ספק קטן"),
            },
        }

        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")

        msg = mock_send.call_args[0][1]
        self.assertIn("נשמרת", msg)
        self.assertIn("2 שעות", msg)

        from apps.orders.whatsapp.cache import get_draft_order, MINIMUM_GRACE_SECONDS
        draft = get_draft_order("+972506666666")
        self.assertIsNotNone(draft)
        self.assertEqual(draft["items"][0]["product_name"], "עגבניה")

        # apply_async was also called once already for the normal short
        # debounce (_handle_new_order, on the way in) — the grace scheduling
        # is the second, distinguishable by its own countdown/kwargs.
        grace_call = mock_apply_async.call_args_list[-1]
        self.assertEqual(grace_call.kwargs["countdown"], MINIMUM_GRACE_SECONDS)
        self.assertEqual(grace_call.kwargs["kwargs"], {"is_grace_retry": True})

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_topup_message_during_grace_period_merges_into_the_held_draft(
        self, mock_suggest, mock_parse, mock_send
    ):
        """A follow-up message while the grace draft is open adds to the same basket, not a separate one."""
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00", supplier_name="ספק קטן"),
            "minimum_issues": {
                "cheapest": _issue("ספק קטן"),
            },
        }
        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")

        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("40")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("500.00"),
            "minimum_issues": {"cheapest": []},
        }
        self._post("+972506666666", "עוד 40 עגבניות")
        _flush_draft("+972506666666")

        from apps.orders.whatsapp.cache import get_draft_order
        self.assertIsNone(get_draft_order("+972506666666"))  # cleared once it actually dispatched
        msg = mock_send.call_args[0][1]
        self.assertIn("ענה *אישור*", msg)  # now orderable — offered for confirmation
        # Proves the top-up actually merged into the held draft (10 + 40),
        # rather than the second message replacing or ignoring the first.
        priced_items = mock_suggest.call_args.kwargs["products"]
        self.assertEqual(priced_items[0]["quantity"], Decimal("50"))

    @patch("apps.orders.tasks.dispatch_draft_order_task.apply_async")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.services.suggest_order")
    def test_grace_retry_still_failing_cancels_for_good(
        self, mock_suggest, mock_parse, mock_send, mock_apply_async
    ):
        """After the grace window, still under minimum -> cancel outright, no second grace period."""
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("10")}]
        mock_suggest.return_value = {
            "cheapest": _scenario("50.00", supplier_name="ספק קטן"),
            "minimum_issues": {
                "cheapest": _issue("ספק קטן"),
            },
        }
        self._post("+972506666666", "10 עגבניות")
        _flush_draft("+972506666666")
        mock_apply_async.reset_mock()
        mock_send.reset_mock()

        _flush_draft("+972506666666", is_grace_retry=True)

        msg = mock_send.call_args[0][1]
        self.assertIn("בוטלה", msg)
        mock_apply_async.assert_not_called()  # no second grace period

        from apps.orders.whatsapp.cache import get_draft_order
        self.assertIsNone(get_draft_order("+972506666666"))


# ─────────────────────── User: ambiguous product names ──────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class AmbiguousProductWebhookTests(TestCase):
    """
    "תפוח אדמה" alone matches two catalog products (אדום/לבן) — end-to-end
    through the real webhook. An ambiguous item rides along in the draft
    like any other message (see cache.save_draft_order's `ambiguous` param)
    and is only asked about once the debounce window closes — never
    mid-message, so it can no longer split one customer's intent into two
    separate orders when another message lands in the same window (see
    test_clean_message_before_ambiguous_one_merges_into_one_order below).
    parse_customer_order itself is real here (no OpenAI call needed for
    these messages — resolves entirely via the fast dict path).
    """

    def setUp(self):
        cache.clear()
        self.red = make_product("תפוח אדמה אדום")
        self.white = make_product("תפוח אדמה לבן")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.red, price_per_unit="3.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.white, price_per_unit="2.50")
        self.user = make_user_with_profile(phone="+972508888888")

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{phone}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_ambiguous_name_does_not_ask_until_debounce_fires(self, mock_send):
        """The ambiguous item is held, not answered immediately — nothing sent yet."""
        self._post("+972508888888", "5 קילו תפוח אדמה")

        mock_send.assert_not_called()
        draft = get_draft_order("+972508888888")
        self.assertEqual(len(draft["ambiguous"]), 1)
        self.assertEqual(draft["ambiguous"][0]["query"], "תפוח אדמה")

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_debounce_asks_about_the_ambiguous_item(self, mock_send):
        self._post("+972508888888", "5 קילו תפוח אדמה")
        _flush_draft("+972508888888")

        msg = mock_send.call_args[0][1]
        self.assertIn("אדום", msg)
        self.assertIn("לבן", msg)
        # No scenario/price was computed — this is a question, not an offer.
        self.assertNotIn("₪", msg)
        self.assertIsNotNone(cache.get("whatsapp_clarify:+972508888888"))
        self.assertIsNone(cache.get("whatsapp_order:+972508888888"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_answering_the_clarification_completes_the_order(self, mock_send):
        self._post("+972508888888", "5 קילו תפוח אדמה")
        _flush_draft("+972508888888")
        self._post("+972508888888", "אדום")

        msg = mock_send.call_args[0][1]
        self.assertIn("תפוח אדמה אדום", msg)
        self.assertIn("₪", msg)
        self.assertIsNone(cache.get("whatsapp_clarify:+972508888888"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_unrecognized_answer_asks_again(self, mock_send):
        self._post("+972508888888", "5 קילו תפוח אדמה")
        _flush_draft("+972508888888")
        self._post("+972508888888", "לא יודע")

        msg = mock_send.call_args[0][1]
        self.assertIn("אדום", msg)
        self.assertIn("לבן", msg)
        self.assertIsNotNone(cache.get("whatsapp_clarify:+972508888888"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_clean_message_before_ambiguous_one_merges_into_one_order(self, mock_send):
        """
        Regression: an ambiguous item used to be asked about immediately,
        outside the draft entirely — a clean message sent moments before or
        after in the same debounce window ended up building a SEPARATE
        order instead of merging into one basket with everything else.
        """
        self._post("+972508888888", "10 קילו תפוח אדמה אדום")  # resolves cleanly
        self._post("+972508888888", "5 קילו תפוח אדמה")         # ambiguous
        _flush_draft("+972508888888")

        ask = mock_send.call_args[0][1]
        self.assertIn("אדום", ask)
        self.assertIn("לבן", ask)
        mock_send.reset_mock()

        self._post("+972508888888", "לבן")

        final = mock_send.call_args[0][1]
        # Both the already-clean item and the newly-resolved one land in ONE
        # scenario — not two separate orders from two separate timers.
        self.assertIn("תפוח אדמה אדום", final)
        self.assertIn("תפוח אדמה לבן", final)
        self.assertIn("₪", final)


# ─────────────────────── User: modifying a SENT order ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class OrderModificationTests(TestCase):
    """
    A message from a phone with an existing SENT order routes to
    _handle_order_modification instead of _handle_new_order — these exercise
    that path directly against a real DB, only parse_modification_intent
    (the OpenAI call) mocked.
    """

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.potato = make_product("תפוח אדמה אדום")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.potato, price_per_unit="3.00")
        self.user = make_user_with_profile(phone="+972507777777")
        self.order = make_order(self.user, self.supplier, status=OrderRequest.Status.SENT, total_price=Decimal("50.00")
        )
        self.orp = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        # These tests exercise the pre-cutoff modification path — pin the
        # clock well before DAILY_UPDATE_CUTOFF (23:00) so the suite isn't
        # flaky depending on what time it's actually run.
        self.time_patcher = patch(
            "apps.orders.whatsapp.user_flow.timezone.localtime",
            return_value=django_timezone.make_aware(datetime(2026, 1, 1, 10, 0)),
        )
        self.time_patcher.start()
        self.addCleanup(self.time_patcher.stop)
        cutoff_patcher = patch("apps.orders.services.before_update_cutoff", return_value=True)
        cutoff_patcher.start()
        self.addCleanup(cutoff_patcher.stop)

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{phone}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_update_intent_for_item_not_in_order_still_adds_it(self, mock_parse, mock_send):
        """
        Regression: the AI can classify "I want 5kg of red potatoes" as
        'update' even though red potatoes aren't in the order yet. That used
        to match neither the update branch (no existing_orp) nor the add
        branch (guarded to intent=="add" only), so it silently did nothing —
        no error, no confirmation, no log. It must now be added.
        """
        mock_parse.return_value = {
            "intent": "update",
            "items": [{"product_name": "תפוח אדמה אדום", "quantity": Decimal("5")}],
        }

        self._post("+972507777777", "רוצה גם 5 קילו תפוח אדמה אדום")
        self._post("+972507777777", "כן")

        self.assertTrue(
            OrderRequestProduct.objects.filter(order_request=self.order, product=self.potato).exists()
        )
        msg = mock_send.call_args_list[-1][0][1]
        self.assertNotIn("לא הצלחתי לזהות שינוי", msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_update_intent_for_existing_item_updates_quantity(self, mock_parse, mock_send):
        """Regression guard: real updates to an item already in the order still work."""
        mock_parse.return_value = {
            "intent": "update",
            "items": [{"product_name": "עגבניה", "quantity": Decimal("15")}],
        }

        self._post("+972507777777", "תעדכן את העגבניות ל-15")
        self._post("+972507777777", "כן")

        self.orp.refresh_from_db()
        self.assertEqual(self.orp.quantity, Decimal("15"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_supplier_can_actually_confirm_an_added_item(self, mock_parse, mock_send):
        """
        Regression: adding an item sent the supplier a "please confirm"
        message but never registered it as pending, so their "אישור" reply
        fell through to the free-text price-update parser and got
        "המוצר 'אישור' לא קיים בקטלוג" instead of ever confirming anything.
        """
        mock_parse.return_value = {
            "intent": "add",
            "items": [{"product_name": "תפוח אדמה אדום", "quantity": Decimal("5")}],
        }
        self._post("+972507777777", "תוסיף 5 קילו תפוח אדמה אדום")
        self._post("+972507777777", "כן")
        mock_send.reset_mock()

        response = self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}",
            "Body": "אישור",
        })

        self.assertEqual(response.status_code, 200)
        ack = mock_send.call_args_list[0][0][1]
        self.assertNotIn("לא קיים בקטלוג", ack)
        self.assertIn(f"#{self.order.id}", ack)
        new_orp = OrderRequestProduct.objects.get(order_request=self.order, product=self.potato)
        self.assertEqual(SupplierConfirmation.objects.filter(order_request_product=new_orp).count(), 1)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_multiple_additions_to_same_supplier_send_one_message(self, mock_parse, mock_send):
        """Two items added in one go must reach the supplier as one message, not two."""
        lettuce = make_product("חסה")
        SupplierProduct.objects.create(supplier=self.supplier, product=lettuce, price_per_unit="4.00")
        mock_parse.return_value = {
            "intent": "add",
            "items": [
                {"product_name": "תפוח אדמה אדום", "quantity": Decimal("5")},
                {"product_name": "חסה", "quantity": Decimal("2")},
            ],
        }

        self._post("+972507777777", "תוסיף גם תפוח אדמה אדום וגם חסה")
        self._post("+972507777777", "כן")

        supplier_calls = [
            c for c in mock_send.call_args_list
            if c[0][0] == self.supplier.whatsapp_number
        ]
        self.assertEqual(len(supplier_calls), 1)
        body = supplier_calls[0][0][1]
        self.assertIn("תפוח אדמה אדום", body)
        self.assertIn("חסה", body)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_ambiguous_addition_asks_then_completes_on_reply(self, mock_parse, mock_send):
        """
        "בצל" isn't itself a catalog product (only בצל יבש/בצל סגול are) —
        adding it must ask which one, then actually add it once answered,
        including sending the supplier a real confirmable message.
        """
        onion_dry = make_product("בצל יבש")
        onion_red = make_product("בצל סגול")
        SupplierProduct.objects.create(supplier=self.supplier, product=onion_dry, price_per_unit="2.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=onion_red, price_per_unit="2.50")
        mock_parse.return_value = {
            "intent": "add",
            "items": [{"product_name": "בצל", "quantity": Decimal("3")}],
        }

        self._post("+972507777777", "תוסיף גם 3 קילו בצל")
        ask = mock_send.call_args[0][1]
        self.assertIn("בצל", ask)
        self.assertIn("יבש", ask)
        self.assertIn("סגול", ask)
        self.assertFalse(
            OrderRequestProduct.objects.filter(order_request=self.order, product=onion_dry).exists()
        )

        mock_send.reset_mock()
        self._post("+972507777777", "יבש")
        self.assertIn("זה השינוי שהבנתי", mock_send.call_args[0][1])  # shown for confirmation first
        self.assertFalse(OrderRequestProduct.objects.filter(order_request=self.order, product=onion_dry).exists())
        self._post("+972507777777", "כן")

        self.assertTrue(
            OrderRequestProduct.objects.filter(order_request=self.order, product=onion_dry).exists()
        )
        supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(len(supplier_calls), 1)
        self.assertIn("בצל יבש", supplier_calls[0][0][1])
        pending = cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}")
        self.assertIsNotNone(pending)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_a_variant_the_customer_wrote_in_full_is_not_asked_about_again(self, mock_parse, mock_send):
        """The AI sometimes hands back only the family root ("תפוח אדמה") for "תפוח אדמה אדום"."""
        white = make_product("תפוח אדמה לבן")
        SupplierProduct.objects.create(supplier=self.supplier, product=white, price_per_unit="3.00")
        mock_parse.return_value = {
            "intent": "add", "items": [{"product_name": "תפוח אדמה", "quantity": Decimal("5")}],
        }

        self._post("+972507777777", "תוסיף 5 קילו תפוח אדמה אדום")

        shown = mock_send.call_args[0][1]
        self.assertNotIn("איזה בדיוק", shown)
        self.assertIn("זה השינוי שהבנתי", shown)
        self.assertIn("תפוח אדמה אדום", shown)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_a_family_root_with_no_variant_in_the_message_is_still_asked_about(self, mock_parse, mock_send):
        white = make_product("תפוח אדמה לבן")
        SupplierProduct.objects.create(supplier=self.supplier, product=white, price_per_unit="3.00")
        mock_parse.return_value = {
            "intent": "add", "items": [{"product_name": "תפוח אדמה", "quantity": Decimal("5")}],
        }

        self._post("+972507777777", "תוסיף 5 קילו תפוח אדמה")

        self.assertIn("איזה בדיוק", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_a_name_the_ai_returns_in_another_form_is_found_through_the_dictionary(self, mock_parse, mock_send):
        carrot = make_product("גזר")
        SupplierProduct.objects.create(supplier=self.supplier, product=carrot, price_per_unit="3.00")
        mock_parse.return_value = {
            "intent": "add", "items": [{"product_name": "גזרים", "quantity": Decimal("5")}],
        }

        self._post("+972507777777", "תוסיף 5 קילו גזרים")

        shown = mock_send.call_args[0][1]
        self.assertNotIn("לא נמצאו", shown)
        self.assertIn("גזר", shown)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_nothing_is_applied_until_the_variant_is_chosen_and_the_whole_change_confirmed(self, mock_parse, mock_send):
        """A clear item in the same message waits for the ambiguous one, and everything is shown at once."""
        onion_dry = make_product("בצל יבש")
        onion_red = make_product("בצל סגול")
        SupplierProduct.objects.create(supplier=self.supplier, product=onion_dry, price_per_unit="2.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=onion_red, price_per_unit="2.50")
        mock_parse.return_value = {
            "intent": "update",
            "items": [
                {"product_name": "עגבניה", "quantity": Decimal("20")},
                {"product_name": "בצל", "quantity": Decimal("3")},
            ],
        }
        before = OrderRequestProduct.objects.get(pk=self.orp.pk).quantity

        self._post("+972507777777", "עדכן 20 עגבניה וגם 3 בצל")
        self.orp.refresh_from_db()
        self.assertEqual(self.orp.quantity, before)  # asked which onion; nothing applied yet

        self._post("+972507777777", "יבש")
        summary = mock_send.call_args[0][1]
        self.assertIn("עגבניה", summary)
        self.assertIn("בצל יבש", summary)
        self.orp.refresh_from_db()
        self.assertEqual(self.orp.quantity, before)  # shown, still not applied

        self._post("+972507777777", "כן")
        self.orp.refresh_from_db()
        self.assertEqual(self.orp.quantity, Decimal("20"))
        supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(len(supplier_calls), 1)  # one consolidated message
        self.assertIn("עגבניה", supplier_calls[0][0][1])


# ─────────────────────── User: delivery confirmation ─────────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class DeliveryConfirmationWordTests(TestCase):
    """"קיבלתי" is literally the word a customer types to say goods arrived —
    it was missing from ARRIVAL_WORDS, so that exact message fell straight
    through delivery-flow detection instead of confirming anything."""

    def setUp(self):
        cache.clear()
        self.user = make_user_with_profile(phone="+972509999999")
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        # A supplier reply moves the order SENT -> APPROVED before delivery
        # is ever a question — APPROVED (not SENT) is the realistic starting
        # status for testing "קיבלתי", and is what the delivery_flow filter
        # fix now actually looks for.
        self.order = make_order(self.user, self.supplier, status=OrderRequest.Status.APPROVED, total_price=Decimal("50.00")
        )
        OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_receiving_word_marks_single_supplier_order_delivered(self, mock_send):
        self.client.post("/whatsapp/webhook/", {
            "From": "whatsapp:+972509999999",
            "Body": "קיבלתי",
        })

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.DELIVERED)
        mock_send.assert_called_once()
        self.assertIn("אושרה כנמסרה", mock_send.call_args[0][1])


# ─────────────────────── Customer: buttons ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class CustomerButtonTests(TestCase):
    """Buttons on the customer's questions: a tap is the same as typing its word, and a
    decline word on a waiting offer cancels it (it used to confirm a single offer)."""

    PHONE = "+972507777777"

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier_a = make_supplier("ספק א", minimum_order=0)
        self.supplier_b = make_supplier("ספק ב", minimum_order=0)
        SupplierProduct.objects.create(supplier=self.supplier_a, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier_b, product=self.tomato, price_per_unit="6.00")
        self.user = make_user_with_profile(phone=self.PHONE)

    def _tap(self, payload, body=""):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.PHONE}", "ButtonPayload": payload, "Body": body,
        })

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{phone}", "Body": body})

    def _seed_offer(self):
        cheapest = _scenario("50.00")
        save_pending_order(
            self.PHONE, cheapest,
            products=[{"product_id": self.tomato.id, "quantity": "10"}],
            user_id=self.user.id, region=Region.CENTER,
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_decline_word_cancels_a_waiting_offer_instead_of_confirming_it(self, mock_send):
        self._seed_offer()

        for word in ("ביטול", "לא"):
            with self.subTest(word=word):
                self._seed_offer()
                self._tap("cancel" if word == "ביטול" else "no")

                self.assertIsNone(cache.get(f"whatsapp_order:{self.PHONE}"))
                self.assertFalse(OrderRequest.objects.filter(user=self.user).exists())
                self.assertIn("ההזמנה בוטלה", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.fallback_flow._notify_admin")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_declining_asks_why_and_the_answer_goes_to_the_admin(self, mock_send, mock_admin):
        self._seed_offer()
        self._tap("no")
        self.assertIn("מה לא התאים", mock_send.call_args[0][1])
        self.assertFalse(OrderRequest.objects.filter(user=self.user).exists())

        self._post(self.PHONE, "אני לא מרוצה מהספק, היו בעיות בפעם שעברה")
        mock_admin.assert_called_once()
        note = mock_admin.call_args[0][0]
        self.assertIn("לא מרוצה מהספק", note)
        self.assertIn("x10", note)  # the declined basket
        self.assertIn("תודה", mock_send.call_args[0][1])
        self.assertIsNone(cache.get(f"whatsapp_decline_reason:{self.PHONE}"))
        self.assertFalse(OrderRequest.objects.filter(user=self.user).exists())

    @patch("apps.orders.whatsapp.fallback_flow._notify_admin")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_skipping_the_reason_tells_no_one(self, mock_send, mock_admin):
        self._seed_offer()
        self._tap("no")
        self._post(self.PHONE, "דלג")
        mock_admin.assert_not_called()
        self.assertIsNone(cache.get(f"whatsapp_decline_reason:{self.PHONE}"))

    @patch("apps.orders.whatsapp.fallback_flow._notify_admin")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_an_order_after_declining_is_an_order_not_a_reason(self, mock_send, mock_parse, mock_admin):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]
        self._seed_offer()
        self._tap("no")
        self._post(self.PHONE, "5 עגבניות")
        mock_admin.assert_not_called()
        self.assertIsNone(cache.get(f"whatsapp_decline_reason:{self.PHONE}"))
        mock_parse.assert_called()

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_confirm_places_the_order(self, mock_send, mock_send_wa, mock_task):
        self._seed_offer()

        self._tap("confirm")

        self.assertTrue(OrderRequest.objects.filter(user=self.user).exists())

    @patch("apps.orders.whatsapp.validators.send_with_buttons")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_fallback_question_goes_out_with_yes_no_buttons_and_a_tap_answers_it(self, mock_send, mock_buttons):
        order = make_order(self.user, self.supplier_a, status=OrderRequest.Status.SENT, total_price="50.00")
        orp = OrderRequestProduct.objects.create(
            order_request=order, product=self.tomato, supplier=self.supplier_a, quantity="10", unit_price="5.00",
        )
        from apps.orders.whatsapp.fallback_flow import _handle_missing_items
        _handle_missing_items(
            self.supplier_a, [{"orp_id": orp.id, "product_name": "עגבניה", "quantity": "10", "unit": 'ק"ג'}], order.id,
        )

        args = mock_buttons.call_args
        self.assertEqual(args[0][2], "yesno")
        self.assertIn("ספק ב", args[0][1])
        self.assertIsNotNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

        self._tap("yes")

        orp.refresh_from_db()
        self.assertEqual(orp.supplier, self.supplier_b)  # "yes" moved it, as typing כן does
        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

    @patch("apps.orders.whatsapp.validators.send_with_buttons")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_shipped_notice_has_a_received_button_and_a_tap_marks_it_delivered(self, mock_send, mock_buttons):
        order = make_order(self.user, self.supplier_a, status=OrderRequest.Status.APPROVED, total_price="50.00")
        OrderRequestProduct.objects.create(
            order_request=order, product=self.tomato, supplier=self.supplier_a, quantity="10", unit_price="5.00",
        )

        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier_a.whatsapp_number}", "Body": "יצא למשלוח",
        })

        phone, text, kind = mock_buttons.call_args[0]
        self.assertEqual(kind, "received")
        self.assertIn(f"#{order.id}", text)

        self._tap("received", "קיבלתי")

        order.refresh_from_db()
        self.assertEqual(order.status, OrderRequest.Status.DELIVERED)

    @patch("apps.orders.whatsapp.validators.Client")
    def test_customer_buttons_are_sent_through_the_content_template(self, client_cls):
        from apps.orders.whatsapp import validators
        client_cls.return_value.messages.create.return_value.sid = "SM1"

        with override_settings(
            WHATSAPP_CONTENT_SID_YESNO="HXyesno", WHATSAPP_OVERRIDE_NUMBER=None,
            TWILIO_ACCOUNT_SID="t", TWILIO_AUTH_TOKEN="t", TWILIO_WHATSAPP_NUMBER="+10000000000",
        ):
            validators.send_with_buttons(self.PHONE, "שאלה\nענה *כן* או *לא*.", "yesno", strip=("ענה *כן* או *לא*.",))

        kwargs = client_cls.return_value.messages.create.call_args.kwargs
        self.assertEqual(kwargs["content_sid"], "HXyesno")
        self.assertEqual(json.loads(kwargs["content_variables"]), {"1": "שאלה"})


# ─────────────────────── Supplier: buttons ───────────────────────

@override_settings(
    CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True,
    WHATSAPP_CONTENT_SID_ACTIONS="HXactions", WHATSAPP_CONTENT_SID_SHIPPED="HXshipped",
    WHATSAPP_OVERRIDE_NUMBER=None, TWILIO_ACCOUNT_SID="test", TWILIO_AUTH_TOKEN="test", TWILIO_WHATSAPP_NUMBER="+10000000000",
)
class SupplierButtonTests(TestCase):
    """Quick-reply buttons on the supplier's messages: sent through a Twilio content
    template (text fallback when that fails), and a tap does what typing the word does."""

    def setUp(self):
        cache.clear()
        self.user = make_user_with_profile()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        self.order = make_order(self.user, self.supplier, total_price="100.00", status=OrderRequest.Status.SENT)
        self.orp = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier, quantity="20", unit_price="5.00",
        )
        save_supplier_pending_order(
            supplier_phone=self.supplier.whatsapp_number, order_request_id=self.order.id,
            products=[{"orp_id": self.orp.id, "product_name": "עגבניה", "quantity": "20", "unit": 'ק"ג'}],
        )

    def _tap(self, payload, body=""):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}", "ButtonPayload": payload, "Body": body or payload,
        })

    def _type(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.supplier.whatsapp_number}", "Body": body})

    @patch("apps.orders.whatsapp.validators.Client")
    def test_the_order_message_goes_out_with_buttons_and_without_the_typed_instructions(self, client_cls):
        from apps.orders.whatsapp.supplier_flow import notify_supplier_of_items
        client_cls.return_value.messages.create.return_value.sid = "SM1"

        notify_supplier_of_items(
            self.order, [SimpleNamespace(product=self.tomato, quantity=Decimal("5"), supplier=self.supplier)],
            created=False, reopened=False,
        )

        kwargs = client_cls.return_value.messages.create.call_args.kwargs
        self.assertEqual(kwargs["content_sid"], "HXactions")
        body = json.loads(kwargs["content_variables"])["1"]
        self.assertIn("עגבניה", body)
        self.assertNotIn("ענה:", body)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.whatsapp.validators.Client")
    def test_when_twilio_refuses_the_buttons_the_supplier_gets_the_plain_text(self, client_cls, mock_send):
        from apps.orders.whatsapp.supplier_flow import notify_supplier_of_items
        client_cls.return_value.messages.create.side_effect = Exception("template not approved")

        notify_supplier_of_items(
            self.order, [SimpleNamespace(product=self.tomato, quantity=Decimal("5"), supplier=self.supplier)],
            created=False, reopened=False,
        )

        self.assertIn("*אישור* — לאישור הכל", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_confirm_confirms_the_order(self, mock_send):
        self._tap("confirm", "אישור")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_missing_asks_which_product(self, mock_send):
        self._tap("missing", "חסר")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertIn("*חסר עגבניה*", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_tap_that_arrives_with_only_the_button_text_still_works(self, mock_send):
        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}", "ButtonText": "חסר", "Body": "חסר",
        })

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertIn("*חסר עגבניה*", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_bare_missing_word_asks_which_product_instead_of_failing(self, mock_send):
        self._type("חסר")

        self.assertIn("איזה מוצר חסר", mock_send.call_args[0][1])
        self.assertNotIn("לא הצלחתי להבין", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_missing_product_typed_after_the_tap_is_handled_as_before(self, mock_send):
        self._tap("missing", "חסר")
        with patch("apps.orders.whatsapp.supplier_flow._handle_missing_items") as handler:
            self._type("חסר עגבניה")

        handler.assert_called_once()

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_cancel_only_asks_and_a_yes_cancels(self, mock_send):
        self._tap("cancel", "ביטול")

        self.supplier.refresh_from_db()
        self.assertIsNone(self.supplier.blocked_until)  # nothing cancelled by the tap
        self.assertIn("ענה *כן* לביטול", mock_send.call_args[0][1])

        with patch("apps.orders.whatsapp.supplier_flow.process_reroute") as reroute:
            self._type("כן")

        reroute.assert_called_once()
        self.supplier.refresh_from_db()
        self.assertIsNone(self.supplier.blocked_until)  # only an admin blocks a supplier

    @patch("apps.orders.whatsapp.validators.send_with_buttons")
    def test_the_cancel_question_is_asked_with_yes_no_buttons(self, mock_buttons):
        self._tap("cancel", "ביטול")

        phone, text, kind = mock_buttons.call_args[0]
        self.assertEqual(kind, "yesno")
        self.assertIn("לבטל את כל הזמנה", text)
        from apps.orders.whatsapp.supplier_flow import CANCEL_PROMPT
        self.assertEqual(mock_buttons.call_args.kwargs["strip"], (CANCEL_PROMPT,))  # left out when buttons carry the answer

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_no_to_the_cancel_question_keeps_the_order(self, mock_send):
        self._tap("cancel", "ביטול")

        self._tap("no", "לא")

        self.order.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertIsNone(self.supplier.blocked_until)
        self.assertIn("ההזמנה נשארת", mock_send.call_args[0][1])
        self.assertNotIn("לא הצלחתי להבין", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_yes_to_the_cancel_question_cancels(self, mock_send):
        self._tap("cancel", "ביטול")

        with patch("apps.orders.whatsapp.supplier_flow.process_reroute") as reroute:
            self._tap("yes", "כן")

        reroute.assert_called_once()
        self.supplier.refresh_from_db()
        self.assertIsNone(self.supplier.blocked_until)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_any_other_answer_after_the_cancel_tap_keeps_the_order(self, mock_send):
        self._tap("cancel", "ביטול")

        with patch("apps.orders.whatsapp.supplier_flow.process_reroute") as reroute:
            self._type("אישור")

        reroute.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_tapping_shipped_marks_an_approved_order_shipped(self, mock_send):
        self._tap("confirm", "אישור")
        mock_send.reset_mock()

        self._tap("shipped", "יצא למשלוח")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SHIPPED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_tap_with_nothing_waiting_says_so(self, mock_send):
        cache.clear()

        self._tap("missing", "חסר")

        self.assertIn("אין כרגע הזמנה שממתינה", mock_send.call_args[0][1])


# ─────────────────────── Supplier: confirmation flow ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class SupplierConfirmationFlowTests(TestCase):

    def setUp(self):
        cache.clear()
        self.user = make_user_with_profile()
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.supplier = make_supplier("ספק א")
        self.order = make_order(self.user, self.supplier, total_price="100.00", status=OrderRequest.Status.SENT,
        )
        self.orp1 = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity="20", unit_price="5.00",
        )
        self.orp2 = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.carrot, supplier=self.supplier,
            quantity="15", unit_price="3.00",
        )
        save_supplier_pending_order(
            supplier_phone=self.supplier.whatsapp_number,
            order_request_id=self.order.id,
            products=[
                {"orp_id": self.orp1.id, "product_name": "עגבניה", "quantity": "20", "unit": 'ק"ג'},
                {"orp_id": self.orp2.id, "product_name": "גזר", "quantity": "15", "unit": 'ק"ג'},
            ],
        )

    def _post_supplier(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_full_confirmation_word_creates_supplier_confirmations(self, mock_send):
        """'אישור' creates SupplierConfirmation for all products."""
        self._post_supplier("אישור")

        self.assertEqual(SupplierConfirmation.objects.filter(order_request_product__order_request=self.order).count(), 2)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_full_confirmation_marks_order_approved(self, mock_send):
        """Once every item is confirmed, the order moves from SENT to APPROVED."""
        self._post_supplier("אישור")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_full_confirmation_clears_cache(self, mock_send):
        """After full confirmation, supplier pending cache is cleared."""
        self._post_supplier("אישור")

        self.assertIsNone(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_shortage_report_without_confirm_word_keeps_the_rest_pending(self, mock_send):
        """
        Regression, found live: a supplier reporting a shortage with no
        explicit confirm word in the same message ("חסר גזר", no "שאר
        אישור") used to leave the OTHER item neither confirmed nor missing —
        and since the pending cache was cleared unconditionally regardless,
        there was no way to ever confirm it afterward. The order stayed
        SENT forever with no sign anything was still needed.
        """
        self._post_supplier("חסר גזר")

        # Tomato is neither confirmed nor missing yet.
        self.assertFalse(
            SupplierConfirmation.objects.filter(order_request_product=self.orp1).exists()
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)

        ack = mock_send.call_args_list[0][0][1]
        self.assertIn("טרם אושר", ack)
        self.assertIn("עגבניה", ack)

        # The pending state must still be alive, trimmed to just the tomato,
        # so a follow-up reply can actually confirm it.
        pending = cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}")
        self.assertIsNotNone(pending)
        self.assertEqual(json.loads(pending)["products"], [
            {"orp_id": self.orp1.id, "product_name": "עגבניה", "quantity": "20", "unit": 'ק"ג'}
        ])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_shortage_then_followup_confirm_completes_the_order(self, mock_send):
        """The follow-up reply left possible by the fix above actually finishes the order."""
        self._post_supplier("חסר גזר")

        self._post_supplier("אישור")

        self.assertTrue(
            SupplierConfirmation.objects.filter(order_request_product=self.orp1).exists()
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertIsNone(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_full_confirmation_mentions_shipping_keyword(self, mock_send):
        """
        Nothing told a supplier the "יצא למשלוח" feature exists at all once
        an order is fully confirmed — it's otherwise a completely
        undocumented keyword.
        """
        self._post_supplier("אישור")

        ack = mock_send.call_args_list[0][0][1]
        self.assertIn("יצא למשלוח", ack)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_partial_confirmation_by_name(self, mock_send):
        """Partial reply (name: quantity) creates SupplierConfirmation only for matched products."""
        self._post_supplier("עגבניה: 18")

        confirmations = SupplierConfirmation.objects.filter(order_request_product__order_request=self.order)
        self.assertEqual(confirmations.count(), 1)
        self.assertEqual(confirmations.first().confirmed_quantity, Decimal("18"))
        self.assertEqual(confirmations.first().order_request_product, self.orp1)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_unrecognized_reply_sends_help_message(self, mock_send):
        """Gibberish reply → supplier gets 'couldn't understand' message."""
        self._post_supplier("xxxxxxxxx")

        mock_send.assert_called_once()
        self.assertIn("אישור", mock_send.call_args[0][1])
        # Cache should remain
        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_sends_confirmation_summary_back_to_supplier(self, mock_send):
        """After confirming, supplier receives a summary of the confirmed quantities."""
        self._post_supplier("כן")

        # First call is the supplier ack; customer notification may add a second call
        self.assertGreaterEqual(mock_send.call_count, 1)
        msg = mock_send.call_args_list[0][0][1]
        self.assertIn("✅", msg)
        self.assertIn("עגבניה", msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_with_eta_reaches_both_supplier_ack_and_customer(self, mock_send):
        """A supplier who mentions an arrival time while confirming gets it
        echoed back, and the customer's notification carries it too."""
        self._post_supplier("אישור, יגיע עד 13:45")

        supplier_msg = mock_send.call_args_list[0][0][1]
        self.assertIn("13:45", supplier_msg)

        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == "+972501234567"]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn("13:45", customer_calls[0][0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_without_eta_mentions_none(self, mock_send):
        """No ETA phrasing at all -> no ETA line anywhere, same messages as before this feature."""
        self._post_supplier("אישור")

        for call in mock_send.call_args_list:
            self.assertNotIn("צפוי", call[0][1])
            self.assertNotIn("צפויה", call[0][1])


# ─────────────────────── Supplier: cancellation flow ───────────────────────

@override_settings(
    CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True,
    ADMIN_WHATSAPP_NUMBER="+972500000000",
)
class SupplierCancellationFlowTests(TestCase):
    """
    A supplier replying with a cancel keyword ("ביטול" etc.) to its pending
    order must: (1) get rerouted onto whichever other supplier(s) are
    cheapest, split across more than one if that's what it takes — not just
    a single all-or-nothing replacement; (2) block the cancelling supplier
    from new assignments for 10 days; (3) alert the admin; and only when
    NOTHING can be rerouted, cancel the order outright.
    """

    def setUp(self):
        cache.clear()
        self.user = make_user_with_profile()
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.supplier = make_supplier("ספק א")
        self.order = make_order(self.user, self.supplier, total_price="100.00", status=OrderRequest.Status.SENT,
        )
        self.orp1 = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity="20", unit_price="5.00",
        )
        self.orp2 = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.carrot, supplier=self.supplier,
            quantity="15", unit_price="3.00",
        )
        save_supplier_pending_order(
            supplier_phone=self.supplier.whatsapp_number,
            order_request_id=self.order.id,
            products=[
                {"orp_id": self.orp1.id, "product_name": "עגבניה", "quantity": "20", "unit": 'ק"ג'},
                {"orp_id": self.orp2.id, "product_name": "גזר", "quantity": "15", "unit": 'ק"ג'},
            ],
        )

    def _post_supplier(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_single_replacement_supplier_gets_everything(self, mock_send):
        replacement = make_supplier("מחליף")
        SupplierProduct.objects.create(supplier=replacement, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=replacement, product=self.carrot, price_per_unit="4.00")

        self._post_supplier("ביטול")

        self.orp1.refresh_from_db()
        self.orp2.refresh_from_db()
        self.assertEqual(self.orp1.supplier, replacement)
        self.assertEqual(self.orp2.supplier, replacement)
        # One order per supplier: the items now live in the replacement's own
        # order in the same checkout, which is live; the canceller's order
        # is cancelled — and ONLY it.
        new_order = self.orp1.order_request
        self.assertEqual(new_order, self.orp2.order_request)
        self.assertEqual(new_order.supplier, replacement)
        self.assertEqual(new_order.batch, self.order.batch)
        self.assertEqual(new_order.status, OrderRequest.Status.SENT)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)

        # New supplier got its own order message + pending state.
        replacement_calls = [c for c in mock_send.call_args_list if c[0][0] == replacement.whatsapp_number]
        self.assertEqual(len(replacement_calls), 1)
        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{replacement.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_splits_across_two_suppliers_when_no_single_one_covers_both(self, mock_send):
        tomato_only = make_supplier("רק עגבניה")
        carrot_only = make_supplier("רק גזר")
        SupplierProduct.objects.create(supplier=tomato_only, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=carrot_only, product=self.carrot, price_per_unit="4.00")

        self._post_supplier("ביטול")

        self.orp1.refresh_from_db()
        self.orp2.refresh_from_db()
        self.assertEqual(self.orp1.supplier, tomato_only)
        self.assertEqual(self.orp2.supplier, carrot_only)

        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{tomato_only.whatsapp_number}"))
        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{carrot_only.whatsapp_number}"))

        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == "+972501234567"]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn(tomato_only.name, customer_calls[0][0][1])
        self.assertIn(carrot_only.name, customer_calls[0][0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_no_replacement_at_all_cancels_the_order(self, mock_send):
        self._post_supplier("ביטול")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)
        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == "+972501234567"]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn("לא נמצא ספק חלופי", customer_calls[0][0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_cancelling_supplier_is_not_blocked_automatically_but_the_admin_is_told(self, mock_send):
        self._post_supplier("ביטול")

        self.supplier.refresh_from_db()
        self.assertIsNone(self.supplier.blocked_until)  # blocking is an admin decision (suppliers page)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_admin_is_notified(self, mock_send):
        self._post_supplier("ביטול")

        admin_calls = [c for c in mock_send.call_args_list if c[0][0] == "+972500000000"]
        self.assertEqual(len(admin_calls), 1)
        self.assertIn(self.supplier.name, admin_calls[0][0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_split_left_under_minimum_holds_open_for_a_customer_topup(self, mock_send):
        """
        A split across two specialist suppliers that between them cover
        everything, but neither alone clears its own minimum, must NOT be
        dispatched AND must NOT be cancelled outright — the user's rule: give
        the customer a chance to add enough to clear it first.
        """
        tomato_only = make_supplier("רק עגבניה", minimum_order=1000)
        carrot_only = make_supplier("רק גזר", minimum_order=1000)
        SupplierProduct.objects.create(supplier=tomato_only, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=carrot_only, product=self.carrot, price_per_unit="4.00")

        self._post_supplier("ביטול")

        self.orp1.refresh_from_db()
        self.orp2.refresh_from_db()
        self.assertEqual(self.orp1.supplier, self.supplier)  # untouched — still parked on the canceller
        self.assertEqual(self.orp2.supplier, self.supplier)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)  # held, not cancelled
        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == "+972501234567"]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn("לא עומד בהזמנת המינימום", customer_calls[0][0][1])
        self.assertIn("*שלח*", customer_calls[0][0][1])
        self.assertIn("*ביטול*", customer_calls[0][0][1])
        self.assertIn("רק עגבניה", customer_calls[0][0][1])
        self.assertIn("רק גזר", customer_calls[0][0][1])
        self.assertIsNotNone(cache.get("whatsapp_reroute_grace:+972501234567"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_topup_that_clears_the_minimum_dispatches_the_reroute(self, mock_parse, mock_send):
        """A customer reply that adds enough quantity clears the minimum and
        the held reroute finally gets dispatched for real."""
        tomato_only = make_supplier("רק עגבניה", minimum_order=100)
        carrot_only = make_supplier("רק גזר", minimum_order=1000)
        SupplierProduct.objects.create(supplier=tomato_only, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=carrot_only, product=self.carrot, price_per_unit="4.00")
        self._post_supplier("ביטול")  # tomato (20*6=120) clears its 100 min; carrot (15*4=60) doesn't

        mock_parse.return_value = [{"product_name": "גזר", "quantity": Decimal("250")}]
        self.client.post("/whatsapp/webhook/", {
            "From": "whatsapp:+972501234567", "Body": "עוד 250 גזר",
        })

        self.orp2.refresh_from_db()
        self.assertEqual(self.orp2.supplier, carrot_only)
        self.assertEqual(self.orp2.order_request.supplier, carrot_only)
        self.assertEqual(self.orp2.order_request.status, OrderRequest.Status.SENT)
        # Held open until now; once dispatched the canceller's order is cancelled.
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)
        self.assertIsNone(cache.get("whatsapp_reroute_grace:+972501234567"))
        carrot_supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == carrot_only.whatsapp_number]
        self.assertEqual(len(carrot_supplier_calls), 1)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_topup_still_short_reports_remaining_shortfall_and_keeps_waiting(self, mock_parse, mock_send):
        tomato_only = make_supplier("רק עגבניה", minimum_order=100)
        carrot_only = make_supplier("רק גזר", minimum_order=1000)
        SupplierProduct.objects.create(supplier=tomato_only, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=carrot_only, product=self.carrot, price_per_unit="4.00")
        self._post_supplier("ביטול")

        mock_parse.return_value = [{"product_name": "גזר", "quantity": Decimal("5")}]
        self.client.post("/whatsapp/webhook/", {
            "From": "whatsapp:+972501234567", "Body": "עוד 5 גזר",
        })

        self.orp2.refresh_from_db()
        self.assertEqual(self.orp2.supplier, self.supplier)  # still not moved — still short
        self.assertIsNotNone(cache.get("whatsapp_reroute_grace:+972501234567"))
        last_msg = mock_send.call_args_list[-1][0][1]
        self.assertIn("קיבלתי את התוספת", last_msg)
        self.assertIn("חסר 920.00", last_msg)

    def test_grace_timeout_cancels_the_order_when_never_topped_up(self):
        tomato_only = make_supplier("רק עגבניה", minimum_order=1000)
        carrot_only = make_supplier("רק גזר", minimum_order=1000)
        SupplierProduct.objects.create(supplier=tomato_only, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=carrot_only, product=self.carrot, price_per_unit="4.00")
        with patch("apps.orders.whatsapp.validators.send_whatsapp_message"):
            self._post_supplier("ביטול")

        from apps.orders.tasks import handle_reroute_grace_timeout
        with patch("apps.orders.tasks.send_whatsapp_message") as mock_send:
            handle_reroute_grace_timeout(phone="+972501234567", order_request_id=self.order.id)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)
        self.assertIsNone(cache.get("whatsapp_reroute_grace:+972501234567"))
        mock_send.assert_called_once()
        self.assertIn("פג הזמן", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_blocked_supplier_is_not_chosen_as_replacement_even_if_cheapest(self, mock_send):
        blocked = make_supplier("חסום")
        SupplierProduct.objects.create(supplier=blocked, product=self.tomato, price_per_unit="1.00")
        SupplierProduct.objects.create(supplier=blocked, product=self.carrot, price_per_unit="1.00")
        blocked.blocked_until = django_timezone.now() + timedelta(days=3)
        blocked.save(update_fields=["blocked_until"])
        pricier_available = make_supplier("זמין")
        SupplierProduct.objects.create(supplier=pricier_available, product=self.tomato, price_per_unit="9.00")
        SupplierProduct.objects.create(supplier=pricier_available, product=self.carrot, price_per_unit="9.00")

        self._post_supplier("ביטול")

        self.orp1.refresh_from_db()
        self.orp2.refresh_from_db()
        self.assertEqual(self.orp1.supplier, pricier_available)
        self.assertEqual(self.orp2.supplier, pricier_available)


# ─────────────────────── Supplier: price update flow ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class SupplierPriceUpdateFlowTests(TestCase):

    def setUp(self):
        cache.clear()
        self.supplier = make_supplier("ספק ב")

    def _post_supplier(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.catalog.price_parser.resolve_price_message")
    def test_no_pending_order_routes_to_price_update(self, mock_resolve, mock_send):
        """A typed price list is shown for אישור; nothing is written before it."""
        make_product("עגבניה")
        mock_resolve.return_value = {
            "items": [{"product_name": "עגבניה", "price": "4.00", "original": "עגבניה", "confidence": "exact"}],
            "unavailable": [], "unmatched": [],
        }

        self._post_supplier("עגבניה 4.00")

        mock_resolve.assert_called_once()
        mock_send.assert_called_once()
        self.assertIn("*אישור*", mock_send.call_args[0][1])
        self.assertIn("עגבניה: 4₪", mock_send.call_args[0][1])
        self.assertFalse(SupplierProduct.objects.filter(supplier=self.supplier).exists())

        self._post_supplier("אישור")
        self.assertEqual(SupplierProduct.objects.get(supplier=self.supplier).price_per_unit, Decimal("4.00"))
        self.assertIn("עודכנו", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.catalog.price_parser.resolve_price_message")
    def test_price_update_asks_about_a_new_product(self, mock_resolve, mock_send):
        """A name that is not in the catalog is asked about, not added."""
        mock_resolve.return_value = {"items": [], "unavailable": [], "unmatched": [{"original": "פרי חדש", "price": "7.50"}]}

        self._post_supplier("פרי חדש 7.50")

        self.assertIn("מוצר חדש", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.catalog.price_parser.resolve_price_message")
    def test_unrecognized_price_message_sends_help(self, mock_resolve, mock_send):
        """Nothing read → help message."""
        mock_resolve.return_value = {"items": [], "unavailable": [], "unmatched": []}

        self._post_supplier("שלום מה שלומך")

        mock_send.assert_called_once()
        self.assertIn("לא זיהיתי", mock_send.call_args[0][1])


# ─────────────────────── Component B: draft debounce ───────────────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class DraftDebounceTests(TestCase):
    """
    A customer's order-building messages merge into one draft instead of a
    second message ("גם 5 חסה") landing on an already-cached scenario offer
    from the first and getting silently dropped. No Celery worker runs
    during tests, so `_flush_draft` invokes dispatch_draft_order_task
    directly to simulate the debounce window elapsing.
    """

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.lettuce = make_product("חסה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.lettuce, price_per_unit="2.00")
        self.phone = "+972510000001"
        make_user_with_profile(phone=self.phone)

    def _post(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.phone}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_two_rapid_messages_merge_into_one_draft(self, mock_parse, mock_send):
        mock_parse.side_effect = [
            [{"product_name": "עגבניה", "quantity": Decimal("20")}],
            [{"product_name": "חסה", "quantity": Decimal("5")}],
        ]

        self._post("20 עגבניה")
        self._post("גם 5 חסה")

        # Still inside the debounce window — nothing sent yet, and nothing lost.
        mock_send.assert_not_called()

        draft = get_draft_order(self.phone)
        by_name = {i["product_name"]: i["quantity"] for i in draft["items"]}
        self.assertEqual(by_name["עגבניה"], Decimal("20"))
        self.assertEqual(by_name["חסה"], Decimal("5"))
        self.assertEqual(draft["generation"], 2)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_matching_generation_dispatches_and_clears_draft(self, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("20")}]

        self._post("20 עגבניה")
        _flush_draft(self.phone)

        mock_send.assert_called_once()
        self.assertIn("עגבניה", mock_send.call_args[0][1])
        self.assertIsNone(get_draft_order(self.phone))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_stale_generation_task_run_is_noop(self, mock_parse, mock_send):
        """
        A task scheduled after the first message fires only after the
        countdown — by the time it does, a second message already bumped
        the generation and scheduled its own task. The stale run must do
        nothing, since acting would price/offer an incomplete order.
        """
        mock_parse.side_effect = [
            [{"product_name": "עגבניה", "quantity": Decimal("20")}],
            [{"product_name": "חסה", "quantity": Decimal("5")}],
        ]

        self._post("20 עגבניה")
        stale_generation = get_draft_order(self.phone)["generation"]
        self._post("גם 5 חסה")

        from apps.orders.tasks import dispatch_draft_order_task
        dispatch_draft_order_task(self.phone, stale_generation)

        mock_send.assert_not_called()
        self.assertIsNotNone(get_draft_order(self.phone))  # untouched by the stale run

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_ambiguous_product_enters_the_draft_instead_of_asking_immediately(self, mock_send):
        """
        An ambiguous item rides along in the draft (cache.save_draft_order's
        `ambiguous` param) instead of being answered immediately — asking
        right away used to let it escape the debounce window and become a
        separate order from whatever else the customer was mid-typing.
        """
        red = make_product("תפוח אדמה אדום")
        white = make_product("תפוח אדמה לבן")
        SupplierProduct.objects.create(supplier=self.supplier, product=red, price_per_unit="3.00")
        SupplierProduct.objects.create(supplier=self.supplier, product=white, price_per_unit="2.50")

        self._post("5 קילו תפוח אדמה")

        mock_send.assert_not_called()
        draft = get_draft_order(self.phone)
        self.assertIsNotNone(draft)
        self.assertEqual(draft["ambiguous"][0]["query"], "תפוח אדמה")
        self.assertIsNone(cache.get(f"whatsapp_clarify:{self.phone}"))


# ─────────────────────── Component C: daily update cutoff (23:00) ──────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class DailyUpdateCutoffTests(TestCase):
    """After 23:00, a message to an already-SENT order starts a new order
    instead of tacking onto the old one — without a cutoff, "update" would
    apply indefinitely, including to an order from days ago."""

    def setUp(self):
        cache.clear()
        self.phone = "+972511111111"
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        self.user = make_user_with_profile(phone=self.phone)
        self.order = make_order(self.user, self.supplier, status=OrderRequest.Status.SENT, total_price=Decimal("50.00")
        )
        OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )

    def _post(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.phone}",
            "Body": body,
        })

    def _at(self, hour, minute):
        # The cutoff is 23:00 Israel time (the project's TIME_ZONE is UTC).
        il = ZoneInfo("Asia/Jerusalem")
        today = django_timezone.now().astimezone(il).date()
        return patch(
            "apps.orders.services.timezone.now",
            return_value=datetime.combine(today, dtime(hour, minute), tzinfo=il),
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_before_cutoff_modifies_existing_order(self, mock_parse, mock_send):
        mock_parse.return_value = {
            "intent": "update",
            "items": [{"product_name": "עגבניה", "quantity": Decimal("15")}],
        }
        with self._at(10, 0):
            self._post("תעדכן את העגבניות ל-15")
            self._post("כן")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        orp = OrderRequestProduct.objects.get(order_request=self.order, product=self.tomato)
        self.assertEqual(orp.quantity, Decimal("15"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_after_cutoff_sends_window_closed_and_starts_new_order(self, mock_parse, mock_send):
        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("5")}]
        with self._at(23, 30):
            self._post("5 עגבניה")

        msg = mock_send.call_args[0][1]
        self.assertIn("נסגר", msg)
        self.assertIn(f"#{self.order.id}", msg)

        # Routed through _handle_new_order (the draft/debounce path of
        # Component B), not a modification of the old SENT order.
        draft = get_draft_order(self.phone)
        self.assertIsNotNone(draft)
        self.assertEqual(draft["items"][0]["product_name"], "עגבניה")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)


# ─────────────────────── Component D: shipping + delivery chain ────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class ShippingAndDeliveryChainTests(TestCase):
    """
    Closes the chain: supplier marks an approved order shipped, customer
    confirms receipt — from both APPROVED (SHIPPED is optional) and SHIPPED.
    Also the direct regression guard for the pre-existing bug where
    delivery_flow only recognized SENT, so "קיבלתי" found nothing for the
    single most common case (a supplier who already confirmed).
    """

    def setUp(self):
        cache.clear()
        self.customer_phone = "+972512222222"
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        self.user = make_user_with_profile(phone=self.customer_phone)

    def _make_order(self, status):
        order = make_order(self.user, self.supplier, status=status, total_price=Decimal("50.00"))
        OrderRequestProduct.objects.create(
            order_request=order, product=self.tomato, supplier=self.supplier,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        return order

    def _post_customer(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.customer_phone}",
            "Body": body,
        })

    def _post_supplier(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}",
            "Body": body,
        })

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_receiving_word_confirms_from_approved_status(self, mock_send):
        """Regression guard: an APPROVED order (the realistic status once a
        supplier has fully confirmed) is found by "קיבלתי", where it used
        to find nothing at all."""
        order = self._make_order(OrderRequest.Status.APPROVED)

        self._post_customer("קיבלתי")

        order.refresh_from_db()
        self.assertEqual(order.status, OrderRequest.Status.DELIVERED)
        self.assertIn("אושרה כנמסרה", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_receiving_word_confirms_from_shipped_status(self, mock_send):
        order = self._make_order(OrderRequest.Status.SHIPPED)

        self._post_customer("קיבלתי")

        order.refresh_from_db()
        self.assertEqual(order.status, OrderRequest.Status.DELIVERED)
        self.assertIn("אושרה כנמסרה", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_not_arrived_is_not_misread_as_arrived(self, mock_send):
        """
        Regression: "לא הגיע" contains the bare word "הגיע", so this used to
        be silently read as confirming delivery — the opposite of what the
        customer said. It must not touch the order's status at all.
        """
        order = self._make_order(OrderRequest.Status.APPROVED)

        self._post_customer("לא הגיע")

        order.refresh_from_db()
        self.assertEqual(order.status, OrderRequest.Status.APPROVED)
        for call in mock_send.call_args_list:
            self.assertNotIn("אושרה כנמסרה", call[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_not_arrived_single_supplier_asks_for_eta_directly(self, mock_send):
        self._make_order(OrderRequest.Status.APPROVED)

        self._post_customer("לא הגיע")

        supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(len(supplier_calls), 1)
        self.assertIn("עדיין לא הגיעה", supplier_calls[0][0][1])

        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == self.customer_phone]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn(self.supplier.name, customer_calls[0][0][1])

        from apps.orders.whatsapp.cache import get_eta_request
        eta_request = get_eta_request(self.supplier.whatsapp_number)
        self.assertIsNotNone(eta_request)
        self.assertEqual(eta_request["customer_phone"], self.customer_phone)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_not_arrived_multi_supplier_asks_which_one_then_notifies_it(self, mock_send):
        carrot = make_product("גזר")
        supplier_b = make_supplier("ספק ב")
        order = self._make_order(OrderRequest.Status.APPROVED)
        order_b = make_order(self.user, supplier_b, batch=order.batch, status=OrderRequest.Status.APPROVED)
        OrderRequestProduct.objects.create(
            order_request=order_b, product=carrot, supplier=supplier_b,
            quantity=Decimal("5"), unit_price=Decimal("3.00"),
        )

        self._post_customer("לא הגיע")
        ask_msg = mock_send.call_args[0][1]
        self.assertIn(self.supplier.name, ask_msg)
        self.assertIn(supplier_b.name, ask_msg)
        mock_send.reset_mock()

        self._post_customer("1")

        supplier_a_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        supplier_b_calls = [c for c in mock_send.call_args_list if c[0][0] == supplier_b.whatsapp_number]
        self.assertEqual(len(supplier_a_calls), 1)
        self.assertEqual(len(supplier_b_calls), 0)

        from apps.orders.whatsapp.cache import get_eta_request
        self.assertIsNotNone(get_eta_request(self.supplier.whatsapp_number))
        self.assertIsNone(get_eta_request(supplier_b.whatsapp_number))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_supplier_eta_reply_updates_customer_and_clears_request(self, mock_send):
        self._make_order(OrderRequest.Status.APPROVED)
        self._post_customer("לא הגיע")
        mock_send.reset_mock()

        self._post_supplier("מצטער, יגיע עד 18:00")

        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == self.customer_phone]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn("18:00", customer_calls[0][0][1])
        self.assertIn(self.supplier.name, customer_calls[0][0][1])

        supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(len(supplier_calls), 1)
        self.assertIn("18:00", supplier_calls[0][0][1])

        from apps.orders.whatsapp.cache import get_eta_request
        self.assertIsNone(get_eta_request(self.supplier.whatsapp_number))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_supplier_reply_without_a_time_is_asked_again(self, mock_send):
        self._make_order(OrderRequest.Status.APPROVED)
        self._post_customer("לא הגיע")
        mock_send.reset_mock()

        self._post_supplier("בודק ומחזיר תשובה")

        self.assertEqual(mock_send.call_args_list[0][0][0], self.supplier.whatsapp_number)
        self.assertNotIn("18:00", mock_send.call_args_list[0][0][1])
        from apps.orders.whatsapp.cache import get_eta_request
        self.assertIsNotNone(get_eta_request(self.supplier.whatsapp_number))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_supplier_shipping_notice_marks_approved_order_shipped(self, mock_send):
        """Supplier with no pending confirmation sends a shipping keyword →
        their most recent APPROVED order moves to SHIPPED, customer notified."""
        order = self._make_order(OrderRequest.Status.APPROVED)

        self._post_supplier("יצא למשלוח")

        order.refresh_from_db()
        self.assertEqual(order.status, OrderRequest.Status.SHIPPED)

        supplier_msg = mock_send.call_args_list[0][0][1]
        self.assertIn("יצאה למשלוח", supplier_msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_shipping_notice_with_eta_forwards_it_to_customer(self, mock_send):
        self._make_order(OrderRequest.Status.APPROVED)

        self._post_supplier("יצא למשלוח, יגיע עד 16:30")

        customer_calls = [c for c in mock_send.call_args_list if c[0][0] == self.customer_phone]
        self.assertEqual(len(customer_calls), 1)
        self.assertIn("16:30", customer_calls[0][0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.whatsapp.supplier_flow.preview_document_prices")
    def test_supplier_shipping_keyword_without_approved_order_falls_back_to_price_update(
        self, mock_update, mock_send
    ):
        """A supplier with no APPROVED order at all must not crash or
        false-positive on a shipping keyword — it's ordinary free text to
        the price-update parser instead."""
        self._post_supplier("נשלח")

        mock_update.assert_called_once()


# ─────────────────────── Fallback flow (missing/partial items) ─────────────

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class OpenOrderReuseAndPricesTests(TestCase):
    """
    A shortage moves an item to another supplier of the same checkout: that supplier's OPEN order
    (even an approved one, which is reopened) is used and counted toward its minimum, instead of
    a second order that has to clear the minimum alone. Supplier messages show prices and the total.
    """

    PHONE = "+972509999999"

    def setUp(self):
        cache.clear()
        self.carrot = make_product("גזר")
        self.onion = make_product("בצל סגול")
        self.pepper = make_product("פלפל אדום")
        self.dagan = make_supplier("משק דגן", minimum_order=600)
        self.sharon = make_supplier("ירקות השרון", minimum_order=400)
        SupplierProduct.objects.create(supplier=self.dagan, product=self.carrot, price_per_unit="3.45")
        SupplierProduct.objects.create(supplier=self.sharon, product=self.carrot, price_per_unit="3.98")
        self.user = make_user_with_profile(phone=self.PHONE)
        self.dagan_order = make_order(self.user, self.dagan, status=OrderRequest.Status.SENT, total_price="138")
        self.carrot_line = OrderRequestProduct.objects.create(
            order_request=self.dagan_order, product=self.carrot, supplier=self.dagan,
            quantity="40", unit_price="3.45",
        )
        self.pepper_line = OrderRequestProduct.objects.create(
            order_request=self.dagan_order, product=self.pepper, supplier=self.dagan,
            quantity="30", unit_price="6.27",
        )
        # Sharon already approved its part of the same checkout: 288 of its 400 minimum
        self.sharon_order = make_order(
            self.user, self.sharon, batch=self.dagan_order.batch, status=OrderRequest.Status.APPROVED,
            total_price="288",
        )
        onion_line = OrderRequestProduct.objects.create(
            order_request=self.sharon_order, product=self.onion, supplier=self.sharon,
            quantity="60", unit_price="3.60",
        )
        SupplierConfirmation.objects.create(order_request_product=onion_line, confirmed_quantity=Decimal("60"))
        OrderRequestProduct.objects.create(
            order_request=self.sharon_order, product=make_product("בננה"), supplier=self.sharon,
            quantity="20", unit_price="3.60",
        )

    def _carrot_missing(self):
        from apps.orders.whatsapp.fallback_flow import _handle_missing_items
        _handle_missing_items(
            self.dagan,
            [{"orp_id": self.carrot_line.id, "product_name": "גזר", "quantity": "40", "unit": 'ק"ג'}],
            self.dagan_order.id,
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_alternative_uses_the_suppliers_approved_order_and_its_total_counts_toward_the_minimum(self, mock_send):
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self._carrot_missing()

        _handle_fallback_approval(self.PHONE, "כן")  # 288 already there + 159.20 = 447.20 >= 400

        self.assertEqual(OrderRequest.objects.filter(batch=self.dagan_order.batch, supplier=self.sharon).count(), 1)
        self.sharon_order.refresh_from_db()
        self.assertEqual(self.sharon_order.status, OrderRequest.Status.SENT)  # reopened: Sharon confirms the new total
        self.assertTrue(self.sharon_order.products.filter(product=self.carrot).exists())
        msg = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.sharon.whatsapp_number][-1]
        self.assertIn("שכבר אישרת", msg)
        self.assertIn('סה"כ: 447.20₪', msg)
        self.assertIn("גזר 40 ק\"ג × 3.98₪ = 159.20₪", msg)

    def _dagan_says(self, body):
        return self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.dagan.whatsapp_number}", "Body": body,
        })

    def _dagan_has_a_pending_answer(self):
        from apps.orders.whatsapp.cache import save_supplier_pending_order
        save_supplier_pending_order(
            supplier_phone=self.dagan.whatsapp_number, order_request_id=self.dagan_order.id,
            products=[
                {"orp_id": self.carrot_line.id, "product_name": "גזר", "quantity": "40", "unit": 'ק"ג'},
                {"orp_id": self.pepper_line.id, "product_name": "פלפל אדום", "quantity": "30", "unit": 'ק"ג'},
            ],
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_a_shortage_under_the_minimum_is_the_suppliers_to_decide_not_the_customers(self, mock_send):
        self._dagan_has_a_pending_answer()

        self._dagan_says("חסר גזר")  # Dagan keeps the pepper: 188.10 of its 600 minimum

        customer = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.PHONE]
        self.assertTrue(customer)
        self.assertFalse(any("מתחת למינימום" in m for m in customer))  # not the customer's concern
        ack = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.dagan.whatsapp_number][0]
        self.assertIn('סה"כ ההזמנה אחרי החוסר: 188.10₪', ack)
        self.assertIn("מתחת להזמנת המינימום שלך (600.00₪)", ack)
        self.assertIn("*לאשר*", ack)
        self.assertIn("*לבטל*", ack)
        self.dagan_order.refresh_from_db()
        self.assertEqual(self.dagan_order.status, OrderRequest.Status.SENT)  # the rest waits for the supplier

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_customer_is_told_what_is_missing_before_what_was_approved(self, mock_send):
        self._dagan_has_a_pending_answer()

        self._dagan_says("חסר גזר, שאר אישור")

        customer = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.PHONE]
        shortage = next(i for i, m in enumerate(customer) if "דיווח" in m and "גזר" in m)
        approved = next(i for i, m in enumerate(customer) if "אישר" in m)
        self.assertLess(shortage, approved)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_the_supplier_who_reported_the_shortage_is_not_told_what_the_customer_decided(self, mock_send):
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self._carrot_missing()
        mock_send.reset_mock()

        _handle_fallback_approval(self.PHONE, "לא")

        to_dagan = [c for c in mock_send.call_args_list if c[0][0] == self.dagan.whatsapp_number]
        self.assertEqual(to_dagan, [])

    @patch("apps.orders.whatsapp.supplier_flow.process_reroute")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_when_the_supplier_cancels_the_open_question_about_that_order_is_forgotten(self, mock_send, mock_reroute):
        self._dagan_has_a_pending_answer()
        self._dagan_says("חסר גזר")  # the customer is asked about an alternative
        self.assertIsNotNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

        self._dagan_says("ביטול")

        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

    def test_an_answer_to_a_question_about_a_cancelled_order_is_not_applied(self):
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        cache.set(f"whatsapp_fallback:{self.PHONE}", json.dumps({
            "order_request_id": self.dagan_order.id, "original_supplier_name": "משק דגן", "redirects": [],
        }))
        OrderRequest.objects.filter(pk=self.dagan_order.pk).update(status=OrderRequest.Status.CANCELLED)

        self.assertIsNone(_handle_fallback_approval(self.PHONE, "לא"))
        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_removing_the_missing_item_does_not_recheck_the_suppliers_minimum_or_move_its_other_items(self, mock_send):
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self._carrot_missing()  # Dagan keeps the pepper: 188.10 of its 600 minimum

        _handle_fallback_approval(self.PHONE, "לא")

        self.pepper_line.refresh_from_db()
        self.assertEqual(self.pepper_line.order_request_id, self.dagan_order.id)  # not moved behind its back
        self.assertEqual(self.pepper_line.supplier_id, self.dagan.id)
        told = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.PHONE][-1]
        self.assertIn("הוסרו מההזמנה", told)
        self.assertNotIn("מחפש ספק חלופי", told)
        self.assertNotIn("נפל", told)

    def test_the_supplier_sees_each_price_the_total_and_a_note_when_under_its_minimum(self):
        from apps.orders.whatsapp.supplier_flow import order_breakdown

        text = order_breakdown(self.dagan_order)

        self.assertIn("גזר 40 ק\"ג × 3.45₪ = 138.00₪", text)
        self.assertIn('סה"כ: 326.10₪', text)
        self.assertIn("מתחת להזמנת המינימום שלך (600.00₪). אפשר לאשר בכל זאת.", text)


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class CustomerCancelsOrderTests(TestCase):
    """"בטל את ההזמנה": asks כן / לא, then cancels what has not shipped and tells the suppliers."""

    PHONE = "+972508888888"

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.a = make_supplier("ספק א")
        self.b = make_supplier("ספק ב")
        self.user = make_user_with_profile(phone=self.PHONE)
        self.order_a = make_order(self.user, self.a, status=OrderRequest.Status.SENT, total_price="100")
        self.order_b = make_order(
            self.user, self.b, batch=self.order_a.batch, status=OrderRequest.Status.APPROVED, total_price="80",
        )
        patcher = patch("apps.orders.whatsapp.validators.send_whatsapp_message")
        self.mock_send = patcher.start()
        self.addCleanup(patcher.stop)

    def _say(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": body})

    def _sent_to(self, phone):
        return [c[0][1] for c in self.mock_send.call_args_list if c[0][0] == phone]

    def test_asks_first_and_changes_nothing_until_yes(self):
        self._say("בטל את ההזמנה")

        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.SENT)
        asked = self._sent_to(self.PHONE)[-1]
        self.assertIn("לבטל את כל ההזמנה הפתוחה", asked)
        self.assertIn(f"#{self.order_a.id}", asked)
        self.assertIn(f"#{self.order_b.id}", asked)

    def test_yes_cancels_every_order_and_tells_the_suppliers_who_had_it(self):
        self._say("ביטול הזמנה")
        self._say("כן")

        for order in (self.order_a, self.order_b):
            order.refresh_from_db()
            self.assertEqual(order.status, OrderRequest.Status.CANCELLED)
        for supplier in (self.a, self.b):
            self.assertIn("ביטל את הזמנה", self._sent_to(supplier.whatsapp_number)[-1])
        self.assertIn("ההזמנה בוטלה", self._sent_to(self.PHONE)[-1])

    def test_no_keeps_the_order(self):
        self._say("בטל את ההזמנה")
        self._say("לא")

        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.SENT)
        self.assertIn("נשארת", self._sent_to(self.PHONE)[-1])

    def test_an_order_that_already_shipped_is_not_cancelled(self):
        OrderRequest.objects.filter(pk=self.order_b.pk).update(status=OrderRequest.Status.SHIPPED)

        self._say("בטל את ההזמנה")
        asked = self._sent_to(self.PHONE)[-1]
        self.assertIn("כבר יצאו למשלוח", asked)
        self._say("כן")

        self.order_a.refresh_from_db()
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.CANCELLED)
        self.assertEqual(self.order_b.status, OrderRequest.Status.SHIPPED)

    def test_cancelling_also_forgets_the_open_questions_about_it(self):
        cache.set(f"whatsapp_fallback:{self.PHONE}", json.dumps({
            "order_request_id": self.order_a.id, "original_supplier_name": "ספק א", "redirects": [],
        }))

        self._say("בטל את ההזמנה")
        self._say("כן")

        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.PHONE}"))

    def test_an_order_held_under_a_minimum_is_cancelled_at_once(self):
        from apps.orders.whatsapp.cache import get_draft_order, save_draft_order
        OrderRequest.objects.all().delete()
        save_draft_order(self.PHONE, [{"product_name": "עגבניה", "quantity": Decimal("5")}])
        self.assertIsNotNone(get_draft_order(self.PHONE))

        self._say("בטל את ההזמנה")

        self.assertIsNone(get_draft_order(self.PHONE))
        self.assertIn("ההזמנה בוטלה", self._sent_to(self.PHONE)[-1])

    def test_the_cancel_button_arrives_as_the_cancel_request(self):
        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.PHONE}", "ButtonPayload": "cancel_order", "Body": "ביטול הזמנה",
        })

        self.assertIn("לבטל את כל ההזמנה הפתוחה", self._sent_to(self.PHONE)[-1])

    @patch("apps.orders.order_parser.parse_modification_intent", return_value={"intent": "none", "items": []})
    @patch("apps.orders.order_parser.parse_customer_order", side_effect=ValueError("no_items"))
    def test_a_bare_cancel_word_is_not_a_request_to_cancel_the_order(self, _parse_order, _parse_change):
        # "ביטול" alone is an answer to a question (decline), never this
        self._say("ביטול")

        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.SENT)


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class FallbackFlowTests(TestCase):
    """
    A supplier reports a product missing/partial -> the system offers a
    fallback supplier -> customer answers כן/לא. `_handle_missing_items` is
    called directly (bypassing `_parse_supplier_reply`) since these tests
    are about what happens AFTER a shortage is detected, not about
    detecting one.
    """

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier_a = make_supplier("ספק א", minimum_order=0)
        self.supplier_b = make_supplier("ספק ב", minimum_order=1000)
        SupplierProduct.objects.create(supplier=self.supplier_a, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.supplier_b, product=self.tomato, price_per_unit="6.00")
        self.customer_phone = "+972509999999"
        self.user = make_user_with_profile(phone=self.customer_phone)
        self.order = make_order(self.user, self.supplier_a, status=OrderRequest.Status.SENT, total_price="50.00"
        )
        self.orp = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier_a,
            quantity="10", unit_price="5.00",
        )

    def _report_missing(self):
        from apps.orders.whatsapp.fallback_flow import _handle_missing_items
        _handle_missing_items(
            self.supplier_a,
            [{"orp_id": self.orp.id, "product_name": "עגבניה", "quantity": "10", "unit": 'ק"ג'}],
            self.order.id,
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_missing_item_offers_fallback_and_saves_state(self, mock_send):
        self._report_missing()

        self.assertIsNotNone(cache.get(f"whatsapp_fallback:{self.customer_phone}"))
        msg = mock_send.call_args[0][1]
        self.assertIn("ספק ב", msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_failed_transfer_keeps_state_alive_for_retry(self, mock_send):
        """
        Regression, found live: the fallback pending state used to be
        cleared unconditionally regardless of whether the transfer actually
        succeeded — a customer whose "כן" failed on minimum had no way back
        to retry or answer "לא" afterward, and the shortfall silently had
        no record anywhere while the order went on to auto-approve as if
        the reduced quantity had been the whole order all along.
        """
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self._report_missing()

        resp = _handle_fallback_approval(self.customer_phone, "כן")

        self.assertIsNotNone(resp)
        msg = mock_send.call_args[0][1]
        self.assertIn("לא בוצעה", msg)
        # The actual regression check — state must still be alive.
        self.assertIsNotNone(cache.get(f"whatsapp_fallback:{self.customer_phone}"))
        # Nothing moved — still assigned to the original supplier.
        self.orp.refresh_from_db()
        self.assertEqual(self.orp.supplier, self.supplier_a)

        # A second reply must still be recognized — not return None like live.
        resp2 = _handle_fallback_approval(self.customer_phone, "לא")
        self.assertIsNotNone(resp2)
        self.assertFalse(OrderRequestProduct.objects.filter(id=self.orp.id).exists())
        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.customer_phone}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_declining_does_not_tell_the_supplier_who_reported_the_shortage(self, mock_send):
        """The customer's decision is not the supplier's business (it used to be told what was removed)."""
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self._report_missing()
        mock_send.reset_mock()

        _handle_fallback_approval(self.customer_phone, "לא")

        supplier_calls = [c for c in mock_send.call_args_list if c[0][0] == self.supplier_a.whatsapp_number]
        self.assertEqual(supplier_calls, [])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_successful_transfer_still_clears_state(self, mock_send):
        """Regression guard the other way — a genuinely successful transfer must still clear state as before."""
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        self.supplier_b.minimum_order = Decimal("10.00")
        self.supplier_b.save(update_fields=["minimum_order"])
        self._report_missing()

        _handle_fallback_approval(self.customer_phone, "כן")

        self.assertIsNone(cache.get(f"whatsapp_fallback:{self.customer_phone}"))
        self.orp.refresh_from_db()
        self.assertEqual(self.orp.supplier, self.supplier_b)
        # The item moved into supplier B's own order in the same checkout;
        # supplier A's order, now empty, is cancelled.
        self.assertNotEqual(self.orp.order_request, self.order)
        self.assertEqual(self.orp.order_request.supplier, self.supplier_b)
        self.assertEqual(self.orp.order_request.batch, self.order.batch)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_redirect_into_open_sibling_order_reregisters_all_its_items(self, mock_send):
        """
        Supplier B already has its own SENT order in this checkout. The
        redirected item joins that order, and B's pending state must cover
        the order's older unconfirmed items too — otherwise B's "אישור"
        would confirm only the new item and the order would never approve.
        """
        from apps.orders.whatsapp.fallback_flow import _handle_fallback_approval
        carrot = make_product("גזר")
        SupplierProduct.objects.create(supplier=self.supplier_b, product=carrot, price_per_unit="3.00")
        sibling = make_order(self.user, self.supplier_b, batch=self.order.batch, status=OrderRequest.Status.SENT)
        older_item = OrderRequestProduct.objects.create(
            order_request=sibling, product=carrot, supplier=self.supplier_b,
            quantity="400", unit_price="3.00",
        )
        self._report_missing()

        _handle_fallback_approval(self.customer_phone, "כן")

        self.orp.refresh_from_db()
        self.assertEqual(self.orp.order_request, sibling)
        pending = json.loads(cache.get(f"whatsapp_supplier_pending:{self.supplier_b.whatsapp_number}"))
        self.assertEqual(pending["order_request_id"], sibling.id)
        self.assertEqual({p["orp_id"] for p in pending["products"]}, {older_item.id, self.orp.id})



# ─────────────── One order per supplier: cross-order behaviour ───────────────

@override_settings(
    CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True,
    ADMIN_WHATSAPP_NUMBER="+972500000000",
)
class PerSupplierOrderTests(TestCase):
    """
    A checkout spanning two suppliers is two orders in one OrderBatch. Each
    supplier's order lives its own life — confirming, shipping, cancelling
    or being delivered never touches the sibling order.
    """

    def setUp(self):
        cache.clear()
        self.customer_phone = "+972508888888"
        self.user = make_user_with_profile(phone=self.customer_phone)
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.supplier_a = make_supplier("ספק א")
        self.supplier_b = make_supplier("ספק ב")
        self.order_a = make_order(self.user, self.supplier_a, status=OrderRequest.Status.SENT, total_price="50.00")
        self.order_b = make_order(
            self.user, self.supplier_b, batch=self.order_a.batch,
            status=OrderRequest.Status.SENT, total_price="30.00",
        )
        self.item_a = OrderRequestProduct.objects.create(
            order_request=self.order_a, product=self.tomato, supplier=self.supplier_a,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        self.item_b = OrderRequestProduct.objects.create(
            order_request=self.order_b, product=self.carrot, supplier=self.supplier_b,
            quantity=Decimal("10"), unit_price=Decimal("3.00"),
        )

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{phone}", "Body": body})

    def _pending(self, order, items):
        save_supplier_pending_order(
            supplier_phone=order.supplier.whatsapp_number,
            order_request_id=order.id,
            products=[
                {"orp_id": i.id, "product_name": i.product.name, "quantity": str(i.quantity), "unit": "kg"}
                for i in items
            ],
        )

    def _before_cutoff(self):
        return patch("apps.orders.services.before_update_cutoff", return_value=True)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_supplier_confirmation_approves_only_its_own_order(self, mock_send):
        self._pending(self.order_a, [self.item_a])

        self._post(self.supplier_a.whatsapp_number, "אישור")

        self.order_a.refresh_from_db()
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.APPROVED)
        self.assertEqual(self.order_b.status, OrderRequest.Status.SENT)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_both_suppliers_can_report_shipped_independently(self, mock_send):
        """The bug that started this redesign: the second supplier's
        "יצא למשלוח" used to find nothing once the shared status had moved on."""
        for order in (self.order_a, self.order_b):
            order.transition_to(OrderRequest.Status.APPROVED)

        self._post(self.supplier_a.whatsapp_number, "יצא למשלוח")
        self._post(self.supplier_b.whatsapp_number, "יצא למשלוח")

        self.order_a.refresh_from_db()
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.SHIPPED)
        self.assertEqual(self.order_b.status, OrderRequest.Status.SHIPPED)
        customer_msgs = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.customer_phone]
        self.assertEqual(len(customer_msgs), 2)
        self.assertTrue(any(f"#{self.order_a.id}" in m and "ספק א" in m for m in customer_msgs))
        self.assertTrue(any(f"#{self.order_b.id}" in m and "ספק ב" in m for m in customer_msgs))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_cancelling_supplier_cancels_only_its_own_order(self, mock_send):
        """Used to cancel the WHOLE order when nothing could be rerouted —
        including every other supplier's items."""
        self._pending(self.order_a, [self.item_a])  # nobody else carries tomatoes

        self._post(self.supplier_a.whatsapp_number, "ביטול")

        self.order_a.refresh_from_db()
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.CANCELLED)
        self.assertEqual(self.order_b.status, OrderRequest.Status.SENT)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_reroute_merges_into_an_open_sibling_order(self, mock_send):
        """If the replacement supplier already has an open order in this
        checkout, the items join it instead of opening a second order."""
        SupplierProduct.objects.create(supplier=self.supplier_b, product=self.tomato, price_per_unit="6.00")
        self._pending(self.order_a, [self.item_a])

        self._post(self.supplier_a.whatsapp_number, "ביטול")

        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.order_request, self.order_b)
        self.assertEqual(self.order_a.batch.orders.count(), 2)
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_b.total_price, Decimal("90.00"))  # 30 + 10*6
        b_msg = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.supplier_b.whatsapp_number][0]
        self.assertIn(f"להוסיף להזמנה #{self.order_b.id}", b_msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_delivery_menu_lists_orders_and_delivers_only_the_one_picked(self, mock_send):
        for order in (self.order_a, self.order_b):
            order.transition_to(OrderRequest.Status.APPROVED)

        self._post(self.customer_phone, "קיבלתי")
        menu = mock_send.call_args[0][1]
        self.assertIn(f"#{self.order_a.id}", menu)
        self.assertIn(f"#{self.order_b.id}", menu)

        self._post(self.customer_phone, "2")

        self.order_a.refresh_from_db()
        self.order_b.refresh_from_db()
        self.assertEqual(self.order_a.status, OrderRequest.Status.APPROVED)
        self.assertEqual(self.order_b.status, OrderRequest.Status.DELIVERED)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_adding_a_product_from_a_new_supplier_opens_a_new_order_in_the_checkout(self, mock_parse, mock_send):
        supplier_c = make_supplier("ספק ג")
        potato = make_product("תפוח אדמה אדום")
        SupplierProduct.objects.create(supplier=supplier_c, product=potato, price_per_unit="2.00")
        mock_parse.return_value = {"intent": "add", "items": [{"product_name": potato.name, "quantity": Decimal("20")}]}

        with self._before_cutoff():
            self._post(self.customer_phone, "תוסיף 20 תפוח אדמה אדום")
            self._post(self.customer_phone, "כן")

        new_order = OrderRequest.objects.get(batch=self.order_a.batch, supplier=supplier_c)
        self.assertEqual(new_order.status, OrderRequest.Status.SENT)
        self.assertEqual(new_order.products.get().quantity, Decimal("20"))
        c_msg = [c[0][1] for c in mock_send.call_args_list if c[0][0] == supplier_c.whatsapp_number][0]
        self.assertIn(f"הזמנה #{new_order.id}", c_msg)
        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{supplier_c.whatsapp_number}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_modification_intent")
    def test_reducing_an_item_the_supplier_already_approved_is_applied_and_needs_the_supplier_to_confirm(self, mock_parse, mock_send):
        self.order_a.transition_to(OrderRequest.Status.APPROVED)
        mock_parse.return_value = {"intent": "update", "items": [{"product_name": "עגבניה", "quantity": Decimal("5")}]}

        with self._before_cutoff():
            self._post(self.customer_phone, "תעדכן עגבניות ל-5")
            self._post(self.customer_phone, "כן")

        self.item_a.refresh_from_db()
        self.order_a.refresh_from_db()
        self.assertEqual(self.item_a.quantity, Decimal("5"))
        self.assertEqual(self.order_a.status, OrderRequest.Status.SENT)
        supplier_msgs = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.supplier_a.whatsapp_number]
        self.assertIn("אנא ענה *אישור*", supplier_msgs[-1])
        self.assertNotIn("אין צורך באישור נוסף", supplier_msgs[-1])


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class CheckoutConfirmationMessageTests(TestCase):
    """Confirming a scenario over WhatsApp tells the customer each order
    number and its supplier — later messages ("הזמנה #41 יצאה למשלוח")
    have to map back to something they were told."""

    @patch("apps.orders.tasks.send_supplier_order_notification_task")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirmation_lists_one_order_per_supplier(self, mock_send, mock_task):
        cache.clear()
        user = make_user_with_profile(phone="+972504444444")
        tomato = make_product("עגבניה")
        carrot = make_product("גזר")
        a = make_supplier("ספק א")
        b = make_supplier("ספק ב")
        SupplierProduct.objects.create(supplier=a, product=tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=b, product=carrot, price_per_unit="3.00")
        scenario = _scenario("62.00")
        save_pending_order(
            "+972504444444", scenario,
            products=[
                {"product_id": tomato.id, "quantity": "10"},
                {"product_id": carrot.id, "quantity": "4"},
            ],
            user_id=user.id, region=Region.CENTER,
        )

        self.client.post("/whatsapp/webhook/", {"From": "whatsapp:+972504444444", "Body": "אישור"})

        orders = list(OrderRequest.objects.filter(user=user).order_by("id"))
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0].batch, orders[1].batch)
        msg = mock_send.call_args[0][1]
        for order in orders:
            self.assertIn(f"הזמנה #{order.id} — {order.supplier.name}", msg)



@override_settings(
    CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True,
    ADMIN_WHATSAPP_NUMBER="+972500000000",
)
class RerouteGraceChoicesTests(TestCase):
    """
    A supplier cancels its order in a two-supplier checkout:
      • items the OTHER supplier already in the checkout carries go straight
        into that supplier's open order;
      • the rest waits (below minimum) — the customer can add more, answer
        "שלח" to send anyway, or "ביטול" to drop them.
    """

    def setUp(self):
        cache.clear()
        self.customer_phone = "+972503333333"
        self.user = make_user_with_profile(phone=self.customer_phone)
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.pear = make_product("אגס")
        self.cancelling = make_supplier("מבטל")
        self.existing = make_supplier("ספק קיים")
        self.pear_only = make_supplier("רק אגס", minimum_order=1000)
        # The supplier already in the checkout carries tomatoes; only the new one has pears.
        SupplierProduct.objects.create(supplier=self.existing, product=self.tomato, price_per_unit="6.00")
        SupplierProduct.objects.create(supplier=self.existing, product=self.carrot, price_per_unit="3.00")
        SupplierProduct.objects.create(supplier=self.pear_only, product=self.pear, price_per_unit="10.00")

        self.order = make_order(self.user, self.cancelling, status=OrderRequest.Status.SENT, total_price="0")
        self.sibling = make_order(
            self.user, self.existing, batch=self.order.batch, status=OrderRequest.Status.SENT, total_price="30.00",
        )
        OrderRequestProduct.objects.create(
            order_request=self.sibling, product=self.carrot, supplier=self.existing,
            quantity=Decimal("10"), unit_price=Decimal("3.00"),
        )
        self.tomato_item = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.cancelling,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        self.pear_item = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.pear, supplier=self.cancelling,
            quantity=Decimal("5"), unit_price=Decimal("9.00"),
        )
        save_supplier_pending_order(
            supplier_phone=self.cancelling.whatsapp_number,
            order_request_id=self.order.id,
            products=[
                {"orp_id": self.tomato_item.id, "product_name": "עגבניה", "quantity": "10", "unit": "kg"},
                {"orp_id": self.pear_item.id, "product_name": "אגס", "quantity": "5", "unit": "kg"},
            ],
        )

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{phone}", "Body": body})

    def _customer_msgs(self, mock_send):
        return [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.customer_phone]

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_items_the_existing_supplier_carries_move_there_right_away(self, mock_send):
        self._post(self.cancelling.whatsapp_number, "ביטול")

        self.tomato_item.refresh_from_db()
        self.assertEqual(self.tomato_item.order_request, self.sibling)  # merged, no new order
        self.pear_item.refresh_from_db()
        self.assertEqual(self.pear_item.order_request, self.order)  # held — pear supplier under minimum
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertIsNotNone(cache.get(f"whatsapp_reroute_grace:{self.customer_phone}"))

        msgs = self._customer_msgs(mock_send)
        self.assertEqual(len(msgs), 1)  # one consolidated message
        self.assertIn("הועבר לספק שכבר בהזמנה שלך", msgs[0])
        self.assertIn("ספק קיים", msgs[0])
        self.assertIn("רק אגס", msgs[0])
        self.assertIn("*שלח*", msgs[0])

        existing_msg = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.existing.whatsapp_number][0]
        self.assertIn(f"להוסיף להזמנה #{self.sibling.id}", existing_msg)
        pending = json.loads(cache.get(f"whatsapp_supplier_pending:{self.existing.whatsapp_number}"))
        self.assertEqual(len(pending["products"]), 2)  # carrot (original) + tomato (moved)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_send_dispatches_below_minimum_and_tells_the_supplier(self, mock_send):
        self._post(self.cancelling.whatsapp_number, "ביטול")
        mock_send.reset_mock()

        self._post(self.customer_phone, "שלח")

        self.pear_item.refresh_from_db()
        self.assertEqual(self.pear_item.supplier, self.pear_only)
        self.assertEqual(self.pear_item.order_request.status, OrderRequest.Status.SENT)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)
        self.assertIsNone(cache.get(f"whatsapp_reroute_grace:{self.customer_phone}"))
        pear_msg = [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.pear_only.whatsapp_number][0]
        self.assertIn("מתחת להזמנת המינימום", pear_msg)
        self.assertIn("שולחים כמו שזה", self._customer_msgs(mock_send)[0])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_cancel_drops_the_held_items_only(self, mock_send):
        self._post(self.cancelling.whatsapp_number, "ביטול")
        mock_send.reset_mock()

        self._post(self.customer_phone, "ביטול")

        self.order.refresh_from_db()
        self.sibling.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.CANCELLED)
        self.assertEqual(self.sibling.status, OrderRequest.Status.SENT)  # untouched, incl. the merged tomato
        self.assertEqual(self.sibling.products.count(), 2)
        self.assertIsNone(cache.get(f"whatsapp_reroute_grace:{self.customer_phone}"))
        self.assertIn("ממשיכות כרגיל", self._customer_msgs(mock_send)[0])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser.parse_customer_order")
    def test_topup_of_a_product_already_moved_to_a_sibling_merges_not_duplicates(self, mock_parse, mock_send):
        """
        Live-found bug: the tomato item moves to the sibling ("ספק קיים")
        right away as "preferred". A later top-up adding MORE tomato used to
        land as a SECOND, separate line on that same sibling order instead
        of summing into the one already there.
        """
        self._post(self.cancelling.whatsapp_number, "ביטול")
        self.tomato_item.refresh_from_db()
        self.assertEqual(self.tomato_item.order_request, self.sibling)  # moved there already

        mock_parse.return_value = [{"product_name": "עגבניה", "quantity": Decimal("8")}]
        self._post(self.customer_phone, "עוד 8 עגבניה")

        self.assertEqual(self.sibling.products.filter(product=self.tomato).count(), 1)
        merged = self.sibling.products.get(product=self.tomato)
        self.assertEqual(merged.id, self.tomato_item.id)
        self.assertEqual(merged.quantity, Decimal("18"))  # 10 + 8, one line


@override_settings(
    CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True,
    ADMIN_WHATSAPP_NUMBER="+972500000000",
)
class BatchApprovedSummaryTests(TestCase):
    """One consolidated 'your whole order is confirmed' WhatsApp once every
    order in a checkout is approved — on top of the per-supplier ones."""

    def setUp(self):
        cache.clear()
        self.customer_phone = "+972507654321"
        self.user = make_user_with_profile(phone=self.customer_phone)
        self.tomato = make_product("עגבניה")
        self.carrot = make_product("גזר")
        self.a = make_supplier("ספק א")
        self.b = make_supplier("ספק ב")
        self.order_a = make_order(self.user, self.a, status=OrderRequest.Status.SENT, total_price="50.00")
        self.order_b = make_order(
            self.user, self.b, batch=self.order_a.batch, status=OrderRequest.Status.SENT, total_price="30.00",
        )
        self.item_a = OrderRequestProduct.objects.create(
            order_request=self.order_a, product=self.tomato, supplier=self.a,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        self.item_b = OrderRequestProduct.objects.create(
            order_request=self.order_b, product=self.carrot, supplier=self.b,
            quantity=Decimal("10"), unit_price=Decimal("3.00"),
        )
        save_supplier_pending_order(
            supplier_phone=self.a.whatsapp_number, order_request_id=self.order_a.id,
            products=[{"orp_id": self.item_a.id, "product_name": "עגבניה", "quantity": "10", "unit": "kg"}],
        )
        save_supplier_pending_order(
            supplier_phone=self.b.whatsapp_number, order_request_id=self.order_b.id,
            products=[{"orp_id": self.item_b.id, "product_name": "גזר", "quantity": "10", "unit": "kg"}],
        )

    def _post(self, phone, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{phone}", "Body": body})

    def _customer_msgs(self, mock_send):
        return [c[0][1] for c in mock_send.call_args_list if c[0][0] == self.customer_phone]

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_summary_sent_only_once_the_last_supplier_confirms(self, mock_send):
        self._post(self.a.whatsapp_number, "אישור")
        self.assertFalse(any("כל ההזמנה שלך אושרה" in m for m in self._customer_msgs(mock_send)))

        self._post(self.b.whatsapp_number, "אישור")
        summaries = [m for m in self._customer_msgs(mock_send) if "כל ההזמנה שלך אושרה" in m]
        self.assertEqual(len(summaries), 1)
        self.assertIn(f"ספק א (הזמנה #{self.order_a.id}) — 50.00₪", summaries[0])
        self.assertIn(f"ספק ב (הזמנה #{self.order_b.id}) — 30.00₪", summaries[0])
        self.assertIn('סה"כ: 80.00₪', summaries[0])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_single_supplier_checkout_gets_no_extra_summary(self, mock_send):
        """The per-supplier message already says it all when there's only one."""
        solo_order = make_order(self.user, self.a, status=OrderRequest.Status.SENT, total_price="20.00")
        item = OrderRequestProduct.objects.create(
            order_request=solo_order, product=self.tomato, supplier=self.a,
            quantity=Decimal("4"), unit_price=Decimal("5.00"),
        )
        save_supplier_pending_order(
            supplier_phone=self.a.whatsapp_number, order_request_id=solo_order.id,
            products=[{"orp_id": item.id, "product_name": "עגבניה", "quantity": "4", "unit": "kg"}],
        )

        self._post(self.a.whatsapp_number, "אישור")

        self.assertFalse(any("כל ההזמנה שלך אושרה" in m for m in self._customer_msgs(mock_send)))


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class OneOpenOrderWebhookTests(TestCase):
    """
    A customer with an order already open today (e.g. just placed on the
    site) who starts another order on WhatsApp is asked whether to add to the
    open one: כן adds, לא adds nothing, never a second order.
    """

    PHONE = "+972508888888"

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.lettuce = make_product("חסה")
        self.a = make_supplier("ספק א")
        self.b = make_supplier("ספק ב")
        SupplierProduct.objects.create(supplier=self.a, product=self.tomato, price_per_unit="5.00")
        SupplierProduct.objects.create(supplier=self.a, product=self.lettuce, price_per_unit="7.00")
        SupplierProduct.objects.create(supplier=self.b, product=self.lettuce, price_per_unit="4.00")
        self.user = make_user_with_profile(phone=self.PHONE)
        self.open_order = make_order(self.user, self.a, status=OrderRequest.Status.SENT, total_price=Decimal("50"))
        OrderRequestProduct.objects.create(
            order_request=self.open_order, product=self.tomato, supplier=self.a,
            quantity=Decimal("10"), unit_price=Decimal("5.00"),
        )
        cutoff = patch("apps.orders.services.before_update_cutoff", return_value=True)
        self.cutoff = cutoff.start()
        self.addCleanup(cutoff.stop)

    def _post(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": body})

    def _seed_offer(self):
        lettuce = {**_scenario("20.00")["products"][0], "product_id": self.lettuce.id, "product_name": "חסה"}
        offer = {**_scenario("20.00"), "products": [lettuce]}
        save_pending_order(
            self.PHONE, offer,
            products=[{"product_id": self.lettuce.id, "quantity": "5"}],
            user_id=self.user.id, region=Region.CENTER,
        )

    def _messages_to(self, mock_send, phone):
        return [c[0][1] for c in mock_send.call_args_list if c[0][0] == phone]

    @patch("apps.orders.services.build_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_confirming_an_offer_with_an_order_open_asks_instead_of_ordering_twice(self, mock_send, mock_build):
        self._seed_offer()

        self._post("אישור")

        mock_build.assert_not_called()
        self.assertEqual(OrderBatch.objects.filter(user=self.user).count(), 1)
        msg = mock_send.call_args[0][1]
        self.assertIn("יש לך כבר הזמנה פתוחה מהיום", msg)
        self.assertIn("עגבניה x10.00", msg)  # what's already in it
        self.assertIn("חסה x5", msg)  # what would be added
        self.assertIsNone(cache.get(f"whatsapp_order:{self.PHONE}"))

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_yes_adds_to_the_open_order_preferring_its_supplier(self, mock_send):
        self._seed_offer()
        self._post("אישור")

        self._post("כן")

        self.assertEqual(OrderBatch.objects.filter(user=self.user).count(), 1)
        line = OrderRequestProduct.objects.get(order_request__batch=self.open_order.batch, product=self.lettuce)
        self.assertEqual((line.supplier, line.quantity), (self.a, Decimal("5")))  # ספק א is on the order; ב is cheaper
        supplier_msg = self._messages_to(mock_send, self.a.whatsapp_number)[-1]
        self.assertIn(f"מבקש להוסיף להזמנה #{self.open_order.id}", supplier_msg)
        self.assertIn("חסה x5", supplier_msg)
        customer_msg = self._messages_to(mock_send, self.PHONE)[-1]
        self.assertIn("נשלחה לספקים לאישור", customer_msg)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_no_adds_nothing(self, mock_send):
        self._seed_offer()
        self._post("אישור")

        self._post("לא")

        self.assertFalse(OrderRequestProduct.objects.filter(product=self.lettuce).exists())
        self.assertIn("לא הוספנו כלום", mock_send.call_args[0][1])
        self.assertEqual(OrderBatch.objects.filter(user=self.user).count(), 1)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_other_replies_ask_again_and_keep_the_question(self, mock_send):
        self._seed_offer()
        self._post("אישור")

        self._post("מה?")

        self.assertIn("ענה *כן*", mock_send.call_args[0][1])
        self._post("כן")
        self.assertTrue(OrderRequestProduct.objects.filter(product=self.lettuce).exists())

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_yes_after_the_order_closed_adds_nothing(self, mock_send):
        self._seed_offer()
        self._post("אישור")
        self.cutoff.return_value = False  # 23:00 passed in between

        self._post("כן")

        self.assertFalse(OrderRequestProduct.objects.filter(product=self.lettuce).exists())
        self.assertIn("כבר נסגרה להוספות", mock_send.call_args[0][1])

    @patch("apps.orders.services.suggest_order")
    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_message_sent_alongside_a_site_checkout_asks_instead_of_offering(self, mock_send, mock_parse, mock_suggest):
        # The open order is "placed on the site" after this message started its
        # 3-minute debounce: move it out of today so the message drafts, then back.
        OrderBatch.objects.filter(pk=self.open_order.batch_id).update(
            created_at=django_timezone.now() - timedelta(days=1))
        mock_parse.return_value = [{"product_name": "חסה", "quantity": Decimal("5")}]
        self._post("5 חסה")
        OrderBatch.objects.filter(pk=self.open_order.batch_id).update(created_at=django_timezone.now())

        _flush_draft(self.PHONE)

        mock_suggest.assert_not_called()
        self.assertIn("יש לך כבר הזמנה פתוחה מהיום", mock_send.call_args[0][1])

    @patch("apps.orders.order_parser.parse_modification_intent")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_explicit_add_goes_straight_in_with_a_supplier_already_on_the_order(self, mock_send, mock_parse):
        mock_parse.return_value = {"intent": "add", "items": [{"product_name": "חסה", "quantity": Decimal("3")}]}

        self._post("תוסיף 3 חסה")
        self._post("כן")  # the change is applied only after the customer confirms

        line = OrderRequestProduct.objects.get(order_request__batch=self.open_order.batch, product=self.lettuce)
        self.assertEqual(line.supplier, self.a)
        self.assertIn("נשלחו לספקים לאישור", self._messages_to(mock_send, self.PHONE)[-1])

    @patch("apps.orders.order_parser.parse_customer_order")
    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    def test_an_order_from_yesterday_is_not_reopened(self, mock_send, mock_parse):
        OrderBatch.objects.filter(pk=self.open_order.batch_id).update(
            created_at=django_timezone.now() - timedelta(days=1))
        mock_parse.return_value = [{"product_name": "חסה", "quantity": Decimal("5")}]

        self._post("5 חסה")

        self.assertIsNotNone(get_draft_order(self.PHONE))  # a new order, not a change to yesterday's


@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class ModificationRulesTests(TestCase):
    """
    What happens to an open order when the customer asks for more, a
    different total, or less, with or without the supplier's approval:

    - more is always added, even after approval (own order number; the
      supplier is told it extends an approved order, with the new total);
    - "update to N" sets the total; "reduce" takes an amount off, even after
      approval (the order goes back to SENT until the supplier confirms), unless that pushes a
      supplier under its minimum, in which case nothing changes and the
      customer is told how much more is needed.
    """

    PHONE = "+972507777777"

    def setUp(self):
        cache.clear()
        self.tomato = make_product("עגבניה")
        self.supplier = make_supplier("ספק א")
        SupplierProduct.objects.create(supplier=self.supplier, product=self.tomato, price_per_unit="5.00")
        self.user = make_user_with_profile(phone=self.PHONE)
        self.order = make_order(self.user, self.supplier, status=OrderRequest.Status.SENT, total_price=Decimal("150"))
        self.line = OrderRequestProduct.objects.create(
            order_request=self.order, product=self.tomato, supplier=self.supplier,
            quantity=Decimal("30"), unit_price=Decimal("5.00"),
        )
        cutoff = patch("apps.orders.services.before_update_cutoff", return_value=True)
        cutoff.start()
        self.addCleanup(cutoff.stop)
        send = patch("apps.orders.whatsapp.validators.send_whatsapp_message")
        self.mock_send = send.start()
        self.addCleanup(send.stop)

    def _approve_first_order(self):
        SupplierConfirmation.objects.create(order_request_product=self.line, confirmed_quantity=Decimal("30"))
        OrderRequest.objects.filter(pk=self.order.pk).update(status=OrderRequest.Status.APPROVED)

    def _customer_says(self, intent, quantity, product="עגבניה"):
        self._customer_says_items(intent, [{"product_name": product, "quantity": Decimal(quantity)}])

    def _customer_says_items(self, intent, items, confirm=True):
        """The customer asks for a change; it is applied only after they answer כן (confirm=False stops before)."""
        with patch("apps.orders.order_parser.parse_modification_intent") as parse:
            parse.return_value = {"intent": intent, "items": items}
            self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": "x"})
        if confirm:
            self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": "כן"})

    def _sent_to(self, phone):
        return [c[0][1] for c in self.mock_send.call_args_list if c[0][0] == phone]

    def _new_order(self):
        return OrderRequest.objects.filter(batch=self.order.batch).exclude(pk=self.order.pk).get()

    def _set_minimum(self, amount):
        self.supplier.minimum_order = Decimal(amount)
        self.supplier.save(update_fields=["minimum_order"])

    # ─── more ───

    def test_adding_after_approval_reopens_the_same_order_and_tells_the_supplier(self):
        self._approve_first_order()

        self._customer_says("add", "20")

        self.order.refresh_from_db()
        self.line.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)  # waiting for the new total
        self.assertEqual(self.line.quantity, Decimal("50"))
        self.assertFalse(SupplierConfirmation.objects.filter(order_request_product=self.line).exists())
        self.assertEqual(OrderRequest.objects.filter(batch=self.order.batch).count(), 1)  # still one order
        msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn(f"מבקש להוסיף להזמנה #{self.order.id} שכבר אישרת", msg)
        self.assertIn('➕ עגבניה x20 ק"ג (בסך הכול 50 ק"ג)', msg)
        self.assertIn("אנא ענה *אישור*", msg)
        self.assertNotIn("נפרדת", msg)
        customer = self._sent_to(self.PHONE)[-1]
        self.assertIn(f'נוסף: עגבניה x20 ק"ג (ספק א, הזמנה #{self.order.id})', customer)
        self.assertIn("נעדכן אותך כשהספק יאשר", customer)

    def test_update_to_a_higher_total_adds_the_difference(self):
        self._approve_first_order()

        self._customer_says("update", "50")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("50"))
        self.assertIn("בסך הכול 50", self._sent_to(self.supplier.whatsapp_number)[-1])
        self.assertIn('עודכן: עגבניה 30→50 ק"ג, נוספו 20', self._sent_to(self.PHONE)[-1])

    def test_adding_before_approval_also_shows_the_total_so_the_supplier_knows_what_to_confirm(self):
        self._customer_says("add", "20")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("50"))
        msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn(f"עדכן הזמנה #{self.order.id}", msg)
        self.assertIn('➕ עגבניה x20 ק"ג (בסך הכול 50 ק"ג)', msg)

    def test_updating_the_total_again_while_the_addition_awaits_approval(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self._customer_says("update", "70")  # 70 in total

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("70"))
        self.assertEqual(OrderRequest.objects.filter(batch=self.order.batch).count(), 1)
        self.assertIn("בסך הכול 70", self._sent_to(self.supplier.whatsapp_number)[-1])
        self.assertIn("עודכן: עגבניה 50→70", self._sent_to(self.PHONE)[-1])

    def test_a_brand_new_order_still_reads_as_a_new_order(self):
        other = make_supplier("ספק ב")
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=other, product=cucumber, price_per_unit="4.00")

        self._customer_says("add", "10", product="מלפפון")

        msg = self._sent_to(other.whatsapp_number)[-1]
        self.assertIn("מבקש להזמין (הזמנה #", msg)
        self.assertNotIn("מבקש להוסיף להזמנה", msg)

    def test_a_new_supplier_below_its_minimum_tells_the_customer_how_much_is_missing(self):
        other = make_supplier("ספק ב", minimum_order=500)
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=other, product=cucumber, price_per_unit="4.00")

        self._customer_says("add", "10", product="מלפפון")  # ₪40 of a ₪500 minimum

        customer = self._sent_to(self.PHONE)[-1]
        self.assertIn("אצל ספק ב המינימום להזמנה הוא ₪500.00", customer)
        self.assertIn("חסר עוד ₪460.00", customer)
        self.assertEqual(self._sent_to(other.whatsapp_number), [])

    # ─── less ───

    def test_reducing_after_approval_is_applied_and_needs_the_supplier_to_confirm(self):
        self._approve_first_order()

        self._customer_says("update", "20")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("20"))
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertFalse(SupplierConfirmation.objects.filter(order_request_product=self.line).exists())
        supplier_msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn('🔽 עגבניה: 30 → 20 ק"ג', supplier_msg)
        self.assertIn("אנא ענה *אישור*", supplier_msg)
        self.assertNotIn("אין צורך באישור נוסף", supplier_msg)
        self.assertIsNotNone(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))
        customer = self._sent_to(self.PHONE)[-1]
        self.assertIn("נעדכן אותך כשהספק יאשר", customer)
        self.assertIn('הופחת: עגבניה 30→20 ק"ג', customer)

    # ─── the supplier refuses the change ───

    def _supplier_says(self, body):
        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.supplier.whatsapp_number}", "Body": body})

    def test_a_refused_addition_goes_to_another_supplier_and_the_approved_part_stays(self):
        other = make_supplier("ספק ב")
        SupplierProduct.objects.create(supplier=other, product=self.tomato, price_per_unit="6.00")
        self._approve_first_order()
        self._customer_says("add", "20")

        self._supplier_says("חסר עגבניה")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        moved = OrderRequestProduct.objects.get(order_request__supplier=other)
        self.assertEqual(moved.quantity, Decimal("20"))
        self.assertEqual(moved.order_request.status, OrderRequest.Status.SENT)
        self.assertIn("הועבר ל-ספק ב", self._sent_to(self.PHONE)[-1])
        self.assertIn(f"הזמנה #{moved.order_request_id}", self._sent_to(other.whatsapp_number)[-1])

    def test_a_refused_addition_with_no_other_supplier_tells_the_customer(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self._supplier_says("חסר עגבניה")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        customer = self._sent_to(self.PHONE)[-1]
        self.assertIn("לא אישר את השינויים", customer)
        self.assertIn("לא נמצא ספק חלופי", customer)
        self.assertNotIn("בעצמך", customer)

    def test_a_refused_new_product_in_an_approved_order_is_dropped_and_the_rest_stays_approved(self):
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=self.supplier, product=cucumber, price_per_unit="4.00")
        self._approve_first_order()
        self._customer_says("add", "10", product="מלפפון")

        self._supplier_says("חסר מלפפון")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertFalse(self.order.products.filter(product=cucumber).exists())
        self.assertIn("לא נמצא ספק חלופי", self._sent_to(self.PHONE)[-1])

    def test_cancelling_a_reopened_order_refuses_only_the_change_and_does_not_block_the_supplier(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self._supplier_says("ביטול")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertIsNone(self.supplier.blocked_until)

    @override_settings(ADMIN_WHATSAPP_NUMBER="+972500000999")
    def test_a_refused_reduction_is_undone_and_the_admin_alerted(self):
        self._approve_first_order()
        self._customer_says("update", "20")

        self._supplier_says("לא מאשר")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertEqual(SupplierConfirmation.objects.get(order_request_product=self.line).confirmed_quantity, Decimal("30"))
        self.assertIsNone(self.supplier.blocked_until)
        self.assertIn("ההפחתה לא אושרה, נשאר 30", self._sent_to(self.PHONE)[-1])
        admin = self._sent_to("+972500000999")[-1]
        self.assertIn("סירב להפחתה", admin)
        self.assertIn(f"#{self.order.id}", admin)

    @override_settings(ADMIN_WHATSAPP_NUMBER="+972500000999")
    def test_a_refused_removal_puts_the_line_back(self):
        cucumber = make_product("מלפפון")
        cucumber_line = OrderRequestProduct.objects.create(
            order_request=self.order, product=cucumber, supplier=self.supplier,
            quantity=Decimal("10"), unit_price=Decimal("4.00"),
        )
        SupplierConfirmation.objects.create(order_request_product=cucumber_line, confirmed_quantity=Decimal("10"))
        self._approve_first_order()
        self._customer_says("reduce", "10", product="מלפפון")
        self.assertFalse(self.order.products.filter(product=cucumber).exists())

        self._supplier_says("ביטול")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertEqual(self.order.products.get(product=cucumber).quantity, Decimal("10"))
        self.assertEqual(self.order.removed_lines, [])
        self.assertTrue(self._sent_to("+972500000999"))

    # ─── a change waits for the customer's yes ───

    def test_a_change_is_applied_once_the_customer_answers_yes(self):
        self._customer_says("add", "20")  # the helper answers כן, as a customer would
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("50"))

    def test_nothing_changes_and_the_supplier_hears_nothing_before_the_yes(self):
        sent_before = len(self._sent_to(self.supplier.whatsapp_number))

        self._customer_says_items("add", [{"product_name": "עגבניה", "quantity": Decimal("20")}], confirm=False)

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(len(self._sent_to(self.supplier.whatsapp_number)), sent_before)
        shown = self._sent_to(self.PHONE)[-1]
        self.assertIn("זה השינוי שהבנתי", shown)
        self.assertIn("עוד 20", shown)
        self.assertIn("ענה *כן*", shown)

    def test_answering_no_drops_the_change(self):
        self._customer_says_items("add", [{"product_name": "עגבניה", "quantity": Decimal("20")}], confirm=False)

        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": "לא"})

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertIn("לא שיניתי כלום", self._sent_to(self.PHONE)[-1])
        # and a later yes finds nothing waiting
        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": "כן"})
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))

    def test_the_change_is_shown_with_yes_no_buttons(self):
        with patch("apps.orders.whatsapp.validators.send_with_buttons") as buttons:
            self._customer_says_items("add", [{"product_name": "עגבניה", "quantity": Decimal("20")}], confirm=False)

        phone, text, kind = buttons.call_args[0]
        self.assertEqual((phone, kind), (self.PHONE, "yesno"))

    def test_a_change_the_supplier_could_not_be_told_about_is_not_made(self):
        self._approve_first_order()

        def fail_for_the_supplier(to_number, body):
            if to_number == self.supplier.whatsapp_number:
                raise Exception("exceeded the 50 daily messages limit")
        self.mock_send.side_effect = fail_for_the_supplier

        self._customer_says("update", "50")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))  # rolled back
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)  # still approved, not reopened
        self.assertIn("לא ביצעתי", self._sent_to(self.PHONE)[-1])
        self.assertNotIn("נשלחו לספקים", self._sent_to(self.PHONE)[-1])

    # ─── the buttons fit the situation ───

    def _supplier_taps(self, payload, body=""):
        self.client.post("/whatsapp/webhook/", {
            "From": f"whatsapp:{self.supplier.whatsapp_number}", "ButtonPayload": payload, "Body": body or payload,
        })

    def test_a_reduction_is_asked_with_approve_or_refuse_buttons(self):
        self._approve_first_order()
        with patch("apps.orders.whatsapp.validators.send_with_buttons") as buttons:
            self._customer_says("update", "20")

        phone, text, kind = [c[0] for c in buttons.call_args_list if c[0][0] == self.supplier.whatsapp_number][-1]
        self.assertEqual(kind, "reduction")
        self.assertIn("לאישור ההפחתה", text)

    def test_an_addition_is_asked_with_approve_or_missing_buttons_never_cancel(self):
        self._approve_first_order()
        with patch("apps.orders.whatsapp.validators.send_with_buttons") as buttons:
            self._customer_says("add", "20")

        kinds = [c[0][2] for c in buttons.call_args_list if c[0][0] == self.supplier.whatsapp_number]
        self.assertEqual(kinds, ["addition"])

    def test_refusing_a_reduction_with_the_button_keeps_the_approved_quantity(self):
        self._approve_first_order()
        self._customer_says("update", "20")

        self._supplier_taps("refuse", "לא להפחית")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertIsNone(self.supplier.blocked_until)

    def test_a_plain_no_to_a_reduction_is_understood(self):
        self._approve_first_order()
        self._customer_says("update", "20")

        self._supplier_says("לא")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        self.assertNotIn("לא הצלחתי להבין", self._sent_to(self.supplier.whatsapp_number)[-1])

    def test_a_cancel_tap_under_a_change_never_asks_to_cancel_the_whole_order(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self._supplier_taps("cancel", "ביטול")

        self.line.refresh_from_db()
        self.order.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))  # the addition was refused
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertIsNone(self.supplier.blocked_until)
        self.assertNotIn("לבטל את כל", self._sent_to(self.supplier.whatsapp_number)[-1])

    def test_a_blocked_supplier_still_gets_additions_to_an_order_it_already_holds(self):
        from apps.catalog.models import Supplier
        Supplier.objects.filter(pk=self.supplier.pk).update(
            blocked_until=django_timezone.now() + timedelta(days=5),
        )

        self._customer_says("add", "20")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("50"))  # it carries the order out; the admin sorts it out later

    def test_the_supplier_confirming_a_reduction_approves_the_order_again(self):
        self._approve_first_order()
        self._customer_says("update", "20")

        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.supplier.whatsapp_number}", "Body": "אישור"})

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertEqual(SupplierConfirmation.objects.get(order_request_product=self.line).confirmed_quantity, Decimal("20"))

    def test_reduce_by_an_amount(self):
        self._approve_first_order()

        self._customer_says("reduce", "10")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("20"))

    def test_reducing_an_order_not_yet_approved_still_asks_the_supplier_to_confirm(self):
        self._customer_says("reduce", "10")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("20"))
        supplier_msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn("אנא ענה *אישור*", supplier_msg)
        self.assertIn("נעדכן אותך כשהספק יאשר", self._sent_to(self.PHONE)[-1])

    def test_taking_back_an_unconfirmed_addition_still_needs_the_supplier_to_confirm(self):
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=self.supplier, product=cucumber, price_per_unit="4.00")
        self._approve_first_order()
        self._customer_says("add", "10", product="מלפפון")  # a new line in the reopened order
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)

        self._customer_says("reduce", "10", product="מלפפון")  # changed their mind

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)  # every change to an approved order is confirmed
        self.assertFalse(self.order.products.filter(product=cucumber).exists())
        msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn("אנא ענה *אישור*", msg)
        self.assertNotIn("אין צורך באישור נוסף", msg)

        self._supplier_says("אישור")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertEqual(self.order.products.get().quantity, Decimal("30"))

    def test_reducing_what_awaits_confirmation_keeps_the_order_waiting(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self._customer_says("update", "25")  # 50 -> 25

        self.order.refresh_from_db()
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("25"))
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertIn("אנא ענה *אישור*", self._sent_to(self.supplier.whatsapp_number)[-1])

    def test_a_reduction_that_drops_a_supplier_under_its_minimum_is_not_applied(self):
        self._approve_first_order()
        self._set_minimum("140")
        sent_before = len(self._sent_to(self.supplier.whatsapp_number))

        self._customer_says("reduce", "10")  # ₪150 -> ₪100, minimum ₪140

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("30"))
        customer = self._sent_to(self.PHONE)[-1]
        self.assertIn("עגבניה לא הופחת", customer)
        self.assertIn("תרד ל-₪100.00", customer)
        self.assertIn("מתחת למינימום של ₪140.00", customer)
        self.assertIn("חסר עוד ₪40.00", customer)
        self.assertEqual(len(self._sent_to(self.supplier.whatsapp_number)), sent_before)  # supplier not bothered

    def test_a_reduction_that_stays_at_or_over_the_minimum_is_applied(self):
        self._approve_first_order()
        self._set_minimum("100")

        self._customer_says("reduce", "10")  # exactly ₪100

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("20"))

    def test_an_order_already_under_the_minimum_can_still_be_reduced(self):
        self._approve_first_order()
        self._set_minimum("500")  # e.g. sent anyway earlier

        self._customer_says("reduce", "10")

        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("20"))

    def test_removing_everything_the_supplier_has_is_refused(self):
        self._approve_first_order()

        for amount in ("30", "99"):
            with self.subTest(amount=amount):
                self._customer_says("reduce", amount)
                self.line.refresh_from_db()
                self.assertEqual(self.line.quantity, Decimal("30"))
                self.assertIn("תרוקן לגמרי", self._sent_to(self.PHONE)[-1])

    def test_reducing_something_that_is_not_in_the_order(self):
        cucumber = make_product("מלפפון")

        self._customer_says("reduce", "5", product="מלפפון")

        self.assertIn("מלפפון: אין כרגע בהזמנה", self._sent_to(self.PHONE)[-1])

    def test_asking_for_the_same_total_changes_nothing(self):
        self._approve_first_order()
        sent_before = len(self.mock_send.call_args_list)

        self._customer_says("update", "30")

        self.assertIn("כבר 30 ק\"ג בהזמנה, אין שינוי", self._sent_to(self.PHONE)[-1])
        self.assertEqual(len(self._sent_to(self.supplier.whatsapp_number)), 0)
        self.assertEqual(OrderRequest.objects.filter(batch=self.order.batch).count(), 1)

    # ─── several products in one message ───

    def test_each_product_in_a_message_gets_its_own_action(self):
        other = make_supplier("ספק ב")
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=other, product=cucumber, price_per_unit="4.00")
        order_b = make_order(self.user, other, batch=self.order.batch, status=OrderRequest.Status.SENT, total_price=Decimal("40"))
        cuke_line = OrderRequestProduct.objects.create(
            order_request=order_b, product=cucumber, supplier=other, quantity=Decimal("10"), unit_price=Decimal("4.00"),
        )

        self._customer_says_items("add", [
            {"product_name": "עגבניה", "quantity": Decimal("20"), "intent": "add"},
            {"product_name": "מלפפון", "quantity": Decimal("15"), "intent": "update"},
        ])

        self.line.refresh_from_db()
        cuke_line.refresh_from_db()
        self.assertEqual(self.line.quantity, Decimal("50"))   # +20
        self.assertEqual(cuke_line.quantity, Decimal("15"))   # set to 15
        self.assertEqual(len(self._sent_to(self.supplier.whatsapp_number)), 1)
        self.assertEqual(len(self._sent_to(other.whatsapp_number)), 1)

    # ─── the supplier answers ───

    def test_supplier_approving_the_addition_approves_the_order_again_and_tells_the_customer(self):
        self._approve_first_order()
        self._customer_says("add", "20")

        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.supplier.whatsapp_number}", "Body": "אישור"})

        self.order.refresh_from_db()
        self.line.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)
        self.assertEqual(SupplierConfirmation.objects.get(order_request_product=self.line).confirmed_quantity, Decimal("50"))
        self.assertTrue(any("ספק א* אישר" in m and "x50" in m for m in self._sent_to(self.PHONE)))

    def test_a_new_product_added_to_an_approved_order_only_asks_about_the_new_line(self):
        cucumber = make_product("מלפפון")
        SupplierProduct.objects.create(supplier=self.supplier, product=cucumber, price_per_unit="4.00")
        self._approve_first_order()

        self._customer_says("add", "10", product="מלפפון")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SENT)
        self.assertTrue(SupplierConfirmation.objects.filter(order_request_product=self.line).exists())  # tomatoes stay approved
        pending = json.loads(cache.get(f"whatsapp_supplier_pending:{self.supplier.whatsapp_number}"))
        self.assertEqual([p["product_name"] for p in pending["products"]], ["מלפפון"])

        self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.supplier.whatsapp_number}", "Body": "אישור"})

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.APPROVED)

    def test_an_order_that_already_shipped_gets_a_separate_order_for_the_addition(self):
        self._approve_first_order()
        OrderRequest.objects.filter(pk=self.order.pk).update(status=OrderRequest.Status.SHIPPED)

        self._customer_says("add", "20")

        new = self._new_order()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderRequest.Status.SHIPPED)  # the goods are on the way: untouched
        self.assertEqual(new.status, OrderRequest.Status.SENT)
        msg = self._sent_to(self.supplier.whatsapp_number)[-1]
        self.assertIn(f"מבקש להוסיף להזמנה #{self.order.id}", msg)
        self.assertIn(f"הזמנה נפרדת #{new.id}", msg)

@override_settings(CACHES=LOCMEM_CACHE, DEBUG=True, TWILIO_SKIP_SIGNATURE_VALIDATION=True)
class ClarificationKeepsEveryItemTests(TestCase):
    """
    The live bug: "30 קילו בצל לבן" + other items + an ambiguous "חסה". The
    customer answered the lettuce question and the offer came back without
    the onion, and with no warning (found testing in production).
    """

    PHONE = "+972508888111"
    MESSAGE = "30 קילו בצל לבן\n40 קילו מלפפון\n30 יחידות חסה"

    def setUp(self):
        cache.clear()
        self.supplier = make_supplier("ספק א")
        self.supplier_b = make_supplier("ספק ב")
        for name in ("בצל לבן", "מלפפון", "חסה סלנובה", "חסה קיסר"):
            product = make_product(name)
            SupplierProduct.objects.create(supplier=self.supplier, product=product, price_per_unit="5.00")
        self.user = make_user_with_profile(phone=self.PHONE)

    def _post(self, body):
        return self.client.post("/whatsapp/webhook/", {"From": f"whatsapp:{self.PHONE}", "Body": body})

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_the_offer_after_the_clarification_still_has_every_item(self, mock_client, mock_send):
        self._post(self.MESSAGE)
        _flush_draft(self.PHONE)
        self.assertIn("איזה בדיוק", mock_send.call_args[0][1])
        self.assertIn("חסה", mock_send.call_args[0][1])

        self._post("קיסר")

        offer = mock_send.call_args[0][1]
        for expected in ("בצל לבן x30", "מלפפון x40", "חסה קיסר x30"):
            self.assertIn(expected, offer)
        self.assertFalse(mock_client.return_value.chat.completions.create.called)  # the product's own name was enough

    def _ai_reads(self, mock_client, items):
        mock_client.return_value.chat.completions.create.return_value = MagicMock()
        mock_client.return_value.chat.completions.create.return_value.choices[0].message.content = json.dumps(
            {"items": items}
        )

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_שינוי_replaces_only_the_lines_written_and_keeps_the_rest(self, mock_client, mock_send):
        self._post("30 קילו בצל לבן\n40 קילו מלפפון")
        _flush_draft(self.PHONE)
        self.assertIn("מלפפון x40", mock_send.call_args[0][1])
        self._post("שינוי")
        self.assertIn("כתוב רק מה לשנות", mock_send.call_args[0][1])
        self._post("50 קילו מלפפון")
        offer = mock_send.call_args[0][1]
        self.assertIn("מלפפון x50", offer)  # replaced, not added to
        self.assertIn("בצל לבן x30", offer)  # kept
        self.assertNotIn("מלפפון x40", offer)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_a_quantity_in_the_wrong_unit_is_noted_in_the_offer(self, mock_client, mock_send):
        Product.objects.filter(name="חסה קיסר").update(unit="unit")
        self._post("5 קילו חסה קיסר\n40 קילו מלפפון")
        _flush_draft(self.PHONE)
        offer = mock_send.call_args[0][1]
        self.assertIn("חסה קיסר x5", offer)
        self.assertIn("חסה קיסר נמכר ביחידות, לא בק\"ג", offer)
        self.assertNotIn("מלפפון נמכר", offer)  # kilos are right for cucumbers

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_a_unit_note_also_follows_a_family_question(self, mock_client, mock_send):
        Product.objects.filter(name__startswith="חסה").update(unit="unit")
        self._post("5 קילו חסה")
        _flush_draft(self.PHONE)
        self._post("קיסר")
        offer = mock_send.call_args[0][1]
        self.assertIn("חסה קיסר x5", offer)
        self.assertIn("חסה נמכר ביחידות, לא בק\"ג", offer)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_the_same_product_on_two_lines_is_one_line(self, mock_client, mock_send):
        self._post("10 קילו מלפפון\n5 קילו בצל לבן\n30 יחידות חסה")
        _flush_draft(self.PHONE)
        self._post("קיסר")
        self._post("שינוי")
        self._post("20 קילו מלפפון")  # replaces, it does not add
        offer = mock_send.call_args[0][1]
        self.assertEqual(offer.count("מלפפון x"), 1)
        self.assertIn("מלפפון x20", offer)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_a_misspelled_name_is_confirmed_before_it_is_ordered(self, mock_client, mock_send):
        self._ai_reads(mock_client, [{"product_name": "מלפפון", "quantity": "40", "written": "מלפפן"}])
        self._post("40 קילו מלפפן\n30 קילו בצל לבן")
        _flush_draft(self.PHONE)
        question = mock_send.call_args[0][1]
        self.assertIn("מלפפן", question)
        self.assertIn("התכוונת ל*מלפפון*", question)
        self._post("כן")
        offer = mock_send.call_args[0][1]
        self.assertIn("מלפפון x40", offer)
        self.assertIn("בצל לבן x30", offer)

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_saying_no_to_a_guessed_name_leaves_it_out(self, mock_client, mock_send):
        self._ai_reads(mock_client, [{"product_name": "מלפפון", "quantity": "40", "written": "מלפפן"}])
        self._post("40 קילו מלפפן\n30 קילו בצל לבן")
        _flush_draft(self.PHONE)
        self._post("לא")
        sent = [c[0][1] for c in mock_send.call_args_list]
        self.assertTrue(any("השמטתי: מלפפן" in text for text in sent))
        self.assertIn("בצל לבן x30", sent[-1])
        self.assertNotIn("מלפפון x40", sent[-1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_a_name_written_correctly_is_not_asked_about(self, mock_client, mock_send):
        self._ai_reads(mock_client, [{"product_name": "מלפפון", "quantity": "40", "written": "מלפפון"}])
        self._post("40 קילו מלפפונים")
        _flush_draft(self.PHONE)
        self.assertNotIn("התכוונת", mock_send.call_args[0][1])

    @patch("apps.orders.whatsapp.validators.send_whatsapp_message")
    @patch("apps.orders.order_parser._get_client")
    def test_an_item_only_the_ai_can_read_is_not_lost_either(self, mock_client, mock_send):
        make_product("סלק אדום")
        SupplierProduct.objects.create(
            supplier=self.supplier, product=Product.objects.get(name="סלק אדום"), price_per_unit="6.00",
        )
        mock_client.return_value.chat.completions.create.return_value = MagicMock()
        mock_client.return_value.chat.completions.create.return_value.choices[0].message.content = json.dumps(
            {"items": [{"product_name": "סלק אדום", "quantity": "20"}]}
        )

        self._post("20 קילו סלק מיוחד\n30 יחידות חסה")
        _flush_draft(self.PHONE)
        self._post("קיסר")

        offer = mock_send.call_args[0][1]
        self.assertIn("סלק אדום x20", offer)
        self.assertIn("חסה קיסר x30", offer)

