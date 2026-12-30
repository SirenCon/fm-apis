import base64
import hashlib
import hmac
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from registration.forms import AttendeeForm
from registration.models import (
    Attendee,
    AttendeeOptions,
    Badge,
    Cashdrawer,
    EmergencyContact,
    Event,
    Firebase,
    OnsiteBadgeAssignment,
    Order,
    OrderItem,
    PaymentWebhookNotification,
    PriceLevel,
    PriceLevelOption,
)
from registration.views.common import one_submission_per_key
from registration.views.onsite_admin import combine_orders
from registration.views.waiver import waiver_s3_key


class SirenConTestCase(TestCase):
    def setUp(self):
        now = timezone.now()
        window = {
            f"{kind}Reg{edge}": now + timedelta(days=days)
            for kind in ("attendee", "dealer", "staff", "onsite")
            for edge, days in (("Start", -10), ("End", 10))
        }
        self.event = Event.objects.create(
            default=True,
            name="SirenCon Test",
            eventStart=date.today() + timedelta(days=20),
            eventEnd=date.today() + timedelta(days=22),
            **window,
        )
        self.level = PriceLevel.objects.create(
            name="Attendee",
            description="",
            basePrice=Decimal("8.00"),
            startDate=now - timedelta(days=10),
            endDate=now + timedelta(days=10),
            public=True,
            available_to_attendee=True,
        )
        self.option = PriceLevelOption.objects.create(
            optionName="Dinner",
            optionPrice=Decimal("0.00"),
            optionExtraType="bool",
            active=True,
        )
        self.level.priceLevelOptions.add(self.option)

    def make_order(self, reference, badges=1, **kwargs):
        order = Order.objects.create(
            reference=reference,
            **{"total": Decimal("8.00"), "billingType": Order.UNPAID, **kwargs},
        )
        for n in range(badges):
            attendee = Attendee.objects.create(
                firstName=f"{reference}{n}",
                lastName="Test",
                phone="1",
                email="a@example.com",
                birthdate=date(1990, 1, 1),
            )
            badge = Badge.objects.create(
                attendee=attendee, event=self.event, badgeName=f"{reference}{n}"
            )
            item = OrderItem.objects.create(
                order=order, badge=badge, priceLevel=self.level, enteredBy="TEST"
            )
            AttendeeOptions.objects.create(
                option=self.option, orderItem=item, optionValue="true"
            )
        return order

    def add_contact(self, order, name):
        return EmergencyContact.objects.create(
            order=order, name=name, relationship="Friend", phone="555"
        )

    def pda(self, **kwargs):
        return {
            "firstName": "Ada",
            "lastName": "Test",
            "phone": "1",
            "email": "ada@example.com",
            "birthdate": "1990-01-01",
            "emailsOk": True,
            "surveyOk": False,
            "volDepts": "",
            "asl": False,
            "badgeName": "Ada",
            **kwargs,
        }

    def add_to_cart(self, pda, options=()):
        return self.client.post(
            reverse("registration:add_to_cart"),
            json.dumps(
                {
                    "attendee": pda,
                    "priceLevel": {"id": self.level.id, "options": list(options)},
                    "event": self.event.name,
                }
            ),
            content_type="application/json",
        )


class TestCombineOrders(SirenConTestCase):
    def test_moves_everything_to_the_first_order(self):
        first = self.make_order("FIRST", orgDonation=Decimal("5"))
        second = self.make_order(
            "SECOND",
            orgDonation=Decimal("7"),
            waiverPdfUrl="https://b.s3.us-east-1.amazonaws.com/waivers/SECOND.pdf",
            cabinAssignment="12",
            wristBandCountPickedUp=0,
            notes="allergic to bees",
        )
        self.add_contact(second, "Grace")
        OnsiteBadgeAssignment.objects.create(order=second, badge_number=42)

        result = combine_orders([first, second])

        self.assertEqual(result.pk, first.pk)
        self.assertEqual(list(Order.objects.all()), [first])
        first.refresh_from_db()
        self.assertEqual(first.orderitem_set.count(), 2)
        self.assertEqual(AttendeeOptions.objects.count(), 2)
        self.assertEqual(first.emergency_contact.name, "Grace")
        self.assertEqual(first.badge_assignments.get().badge_number, 42)
        self.assertEqual(waiver_s3_key(first), "waivers/SECOND.pdf")
        self.assertEqual(first.cabinAssignment, "12")
        self.assertEqual(first.wristBandCountPickedUp, 0)
        self.assertEqual(first.total, Decimal("16.00"))
        self.assertEqual(first.orgDonation, Decimal("12.00"))
        self.assertIn("allergic to bees", first.notes)

    def test_conflicts_are_kept_in_notes(self):
        first = self.make_order("FIRST", waiverPdfUrl="https://x/waivers/FIRST.pdf")
        second = self.make_order("SECOND", waiverPdfUrl="https://x/waivers/SECOND.pdf")
        self.add_contact(first, "Ada")
        self.add_contact(second, "Grace")

        combine_orders([first, second])

        first.refresh_from_db()
        self.assertEqual(first.emergency_contact.name, "Ada")
        self.assertEqual(first.waiverPdfUrl, "https://x/waivers/FIRST.pdf")
        self.assertIn("Grace (Friend) 555", first.notes)
        self.assertIn("https://x/waivers/SECOND.pdf", first.notes)

    def test_same_order_listed_once_per_badge(self):
        order = self.make_order("ONLY", badges=2)
        self.add_contact(order, "Ada")

        combine_orders([order, Order.objects.get(pk=order.pk)])

        order.refresh_from_db()
        self.assertEqual(order.orderitem_set.count(), 2)
        self.assertEqual(AttendeeOptions.objects.count(), 2)
        self.assertEqual(order.emergency_contact.name, "Ada")
        self.assertEqual(order.notes, "")

    def test_nothing_to_combine(self):
        self.assertIsNone(combine_orders([]))

    @patch("registration.mqtt.send_mqtt_message")
    def test_discounted_cash_payment_records_amount_collected(self, send):
        order = self.make_order(
            "ONLY", total=Decimal("14.00"), orgDonation=Decimal("6.00")
        )
        terminal = Firebase.objects.create(name="Desk 1", token="tok")
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        session = self.client.session
        session["terminal"] = terminal.id
        session["cart"] = list(Badge.objects.values_list("id", flat=True))
        session.save()
        self.client.post(
            reverse("registration:onsite_create_discount"), {"type": "Percent", "value": "50"}
        )
        cart = self.client.get(reverse("registration:onsite_admin_cart")).json()
        self.assertEqual(Decimal(cart["total"]), Decimal("10.00"))

        url = reverse("registration:complete_cash_transaction")
        response = self.client.post(f"{url}?reference=ONLY&total=ten&tendered=20")
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.billingType, Order.UNPAID)

        response = self.client.post(
            f"{url}?reference=ONLY&total={cart['total']}&tendered=20"
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("10.00"))
        self.assertEqual(Cashdrawer.objects.get().total, order.total)
        receipt = next(
            call.args[1] for call in send.call_args_list if "payment" in call.args[1]
        )
        self.assertEqual(receipt["total"], Decimal("10.00"))

    def pay_cash(self, badges, reference=None):
        terminal = Firebase.objects.create(name="Desk 1", token="tok")
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        session = self.client.session
        session["terminal"] = terminal.id
        session["cart"] = [badge.pk for badge in badges]
        session.save()
        cart = self.client.get(reverse("registration:onsite_admin_cart")).json()
        with patch("registration.mqtt.send_mqtt_message"):
            response = self.client.post(
                reverse("registration:complete_cash_transaction")
                + f"?reference={reference or cart['reference']}"
                + f"&total={cart['total']}&tendered=50"
            )
        self.assertEqual(response.status_code, 200, response.content)

    @patch("registration.mqtt.send_mqtt_message")
    def test_cash_pays_for_every_order_in_the_cart(self, send):
        for reference in ("AAA", "BBB"):
            self.add_contact(self.make_order(reference), reference)

        self.pay_cash(Badge.objects.all())

        order = Order.objects.get()
        self.assertEqual(order.billingType, Order.CASH)
        self.assertEqual(order.status, Order.COMPLETED)
        self.assertEqual(order.total, Decimal("16.00"))
        self.assertEqual(Cashdrawer.objects.get().total, order.total)
        self.assertEqual(order.orderitem_set.count(), 2)
        self.assertEqual(AttendeeOptions.objects.count(), 2)
        self.assertTrue(EmergencyContact.objects.filter(order=order).exists())
        self.assertIn("(Friend) 555", order.notes)
        for badge in Badge.objects.all():
            self.assertEqual(badge.abandoned, Badge.PAID)

    @patch("registration.mqtt.send_mqtt_message")
    def test_cash_leaves_other_orders_alone(self, send):
        self.make_order("PAID", billingType=Order.CREDIT, status=Order.COMPLETED)
        self.make_order("AAA")
        self.make_order("ELSEWHERE")

        self.pay_cash(
            Badge.objects.filter(orderitem__order__reference__in=["PAID", "AAA"]),
            reference="AAA",
        )

        billing = dict(Order.objects.values_list("reference", "billingType"))
        self.assertEqual(
            billing,
            {"PAID": Order.CREDIT, "AAA": Order.CASH, "ELSEWHERE": Order.UNPAID},
        )

    @patch("registration.mqtt.send_mqtt_message")
    def test_cash_ignores_a_cart_without_the_order(self, send):
        self.make_order("AAA")
        self.make_order("BBB")

        self.pay_cash(
            Badge.objects.filter(orderitem__order__reference="BBB"), reference="AAA"
        )

        billing = dict(Order.objects.values_list("reference", "billingType"))
        self.assertEqual(billing, {"AAA": Order.CASH, "BBB": Order.UNPAID})

    def test_discount_on_multi_badge_order(self):
        order = self.make_order("ONLY", badges=2)
        self.add_contact(order, "Ada")
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        session = self.client.session
        session["cart"] = list(Badge.objects.values_list("id", flat=True))
        session.save()

        response = self.client.post(
            reverse("registration:onsite_create_discount"),
            {"type": "Amount", "value": "1.00"},
        )

        self.assertTrue(response.json()["success"])
        order.refresh_from_db()
        self.assertEqual(order.discount.amountOff, Decimal("1.00"))
        self.assertEqual(order.orderitem_set.count(), 2)
        self.assertTrue(EmergencyContact.objects.filter(order=order).exists())


class TestCartForms(SirenConTestCase):
    def test_volunteer_departments_are_saved(self):
        for value, expected in (("3", "3"), (["3", "4"], "3,4"), (None, "")):
            form = AttendeeForm.from_pda(
                self.pda(volDepts=value), self.event, collect_address=False
            )
            self.assertTrue(form.is_valid(), form.errors)
            attendee = form.save()
            self.assertEqual(attendee.volunteerDepts, expected)
            self.assertEqual(attendee.volunteerContact, bool(expected))

    def test_vendor_level_needs_an_address_before_payment(self):
        Event.objects.update(collectAddress=False)
        self.assertEqual(self.add_to_cart(self.pda()).status_code, 200)

        self.level.isVendor = True
        self.level.save()
        self.assertEqual(self.add_to_cart(self.pda()).status_code, 400)

    def test_badge_name_optional_without_badges(self):
        Event.objects.update(collectAddress=False)
        pda = self.pda(badgeName=None)
        self.assertEqual(self.add_to_cart(pda).status_code, 400)

        Event.objects.update(hasBadges=False)
        self.assertEqual(self.add_to_cart(pda).status_code, 200)

    def test_free_checkout_saves_emergency_contact(self):
        Event.objects.update(collectAddress=False)
        PriceLevel.objects.update(basePrice=0)
        self.assertEqual(self.add_to_cart(self.pda()).status_code, 200)

        with patch("registration.tasks.send_registration_email_task.delay"):
            response = self.client.post(
                reverse("registration:checkout"),
                json.dumps(
                    {
                        "emergencyContact": {
                            "name": "Grace",
                            "relationship": "Friend",
                            "phone": "555",
                        }
                    }
                ),
                content_type="application/json",
                headers={"idempotency-key": str(uuid.uuid4())},
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Order.objects.get().emergency_contact.name, "Grace")

    def test_sold_out_option_is_reported_and_refused(self):
        Event.objects.update(collectAddress=False)
        PriceLevelOption.objects.update(quantity=1)
        self.make_order("SOLD")

        levels = self.client.post(
            reverse("registration:pricelevels"),
            json.dumps({"year": 1990, "month": 1, "day": 1, "form_type": "attendee"}),
            content_type="application/json",
        ).json()
        self.assertTrue(levels[0]["options"][0]["sold_out"])

        self.add_to_cart(self.pda(), [{"id": self.option.id, "value": True}])
        response = self.client.post(
            reverse("registration:checkout"),
            json.dumps({"billingData": {}}),
            content_type="application/json",
            headers={"idempotency-key": str(uuid.uuid4())},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("sold out", response.json()["reason"]["apisError"])

    def test_paid_checkout(self):
        Event.objects.update(collectAddress=False)
        self.assertEqual(self.add_to_cart(self.pda(volDepts="3")).status_code, 200)
        body = {
            "onsite": False,
            "billingData": {
                "cc_firstname": "Ada",
                "cc_lastname": "Test",
                "email": "ada@example.com",
                "address1": "1 Main St",
                "address2": "",
                "city": "Tomahawk",
                "state": "WI",
                "country": "US",
                "postal": "54487",
                "source_id": "token",
            },
            "orgDonation": "10",
            "charityDonation": "",
            "emergencyContact": {
                "name": "Grace",
                "relationship": "Friend",
                "phone": "555",
            },
        }

        def charge(order, data, request=None):
            order.status = Order.COMPLETED
            order.billingType = Order.CREDIT
            return True, None

        with (
            patch("registration.views.ordering.charge_payment", side_effect=charge),
            patch("registration.tasks.send_registration_email_task.delay") as email,
        ):
            response = self.client.post(
                reverse("registration:checkout"),
                json.dumps(body),
                content_type="application/json",
                headers={"idempotency-key": str(uuid.uuid4())},
            )

        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get()
        self.assertEqual(order.total, Decimal("18.00"))
        self.assertEqual(order.orgDonation, Decimal("10.00"))
        self.assertEqual(order.billingState, "WI")
        self.assertEqual(order.emergency_contact.name, "Grace")
        badge = order.orderitem_set.get().badge
        self.assertEqual(badge.badgeName, "Ada")
        self.assertEqual(badge.attendee.volunteerDepts, "3")
        email.assert_called_once()

    def test_pages_render(self):
        self.assertContains(self.client.get(reverse("registration:index")), "badgeName")
        Event.objects.update(collectAddress=False)
        self.add_to_cart(self.pda())
        self.assertContains(self.client.get(reverse("registration:cart")), "ecName")


class TestRepeatedSubmission(TestCase):
    """The view stands in for a checkout that is still running when it's repeated."""

    def request(self, key="abc"):
        return RequestFactory().post("/", headers={"Idempotency-Key": key})

    def setUp(self):
        cache.clear()
        self.calls = 0
        self.repeat = None

    def run_view(self, status=200, repeat_key="abc"):
        @one_submission_per_key
        def view(request):
            self.calls += 1
            if self.calls == 1:
                self.repeat = view(self.request(repeat_key))
            return HttpResponse(status=status)

        return view

    def test_repeat_while_running_is_refused(self):
        view = self.run_view()
        self.assertEqual(view(self.request()).status_code, 200)
        self.assertEqual(self.repeat.status_code, 409)
        self.assertEqual(self.calls, 1)
        self.assertEqual(view(self.request()).status_code, 409)

    def test_other_customer_is_not_refused(self):
        self.run_view(repeat_key="xyz")(self.request())
        self.assertEqual(self.repeat.status_code, 200)

    def test_can_retry_after_failure(self):
        view = self.run_view(status=400)
        self.assertEqual(view(self.request()).status_code, 400)
        self.assertEqual(view(self.request()).status_code, 400)
        self.assertEqual(self.calls, 2)

    def test_can_retry_after_crash(self):
        @one_submission_per_key
        def view(request):
            self.calls += 1
            raise ValueError

        for _ in range(2):
            self.assertRaises(ValueError, view, self.request())
        self.assertEqual(self.calls, 2)

    def test_checkouts_are_protected(self):
        for name in (
            "checkout",
            "checkout_upgrade",
            "checkout_dealer",
        ):
            url = reverse(f"registration:{name}")
            cache.add(f"submission:{resolve(url).func.__name__}:busy", True)
            response = self.client.post(url, headers={"Idempotency-Key": "busy"})
            self.assertEqual(response.status_code, 409, name)


@override_settings(MQTT_BASE_TOPIC="apis")
class TestOnsiteTerminal(SirenConTestCase):
    def setUp(self):
        super().setUp()
        self.order = self.make_order("REF")
        self.terminal = Firebase.objects.create(name="Desk 1", token="tok")
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        session = self.client.session
        session["terminal"] = self.terminal.id
        session.save()

    @patch("registration.mqtt.send_mqtt_message")
    def test_prompt_waiver(self, send):
        response = self.client.get(
            reverse("registration:onsite_prompt_waiver"), {"reference": "REF"}
        )
        self.assertTrue(response.json()["success"], response.content)
        topic, payload = send.call_args.args
        self.assertEqual(topic, "apis/desk1/payment/waiver/prompt")
        self.assertEqual(payload["replyTopic"], "apis/desk1/web/notify/waiver")

    @patch("registration.mqtt.send_mqtt_message")
    def test_relay_waiver_and_emergency_contact(self, send):
        response = self.client.post(
            reverse("registration:onsite_relay_waiver_signature"),
            json.dumps({"orderReference": "REF", "signature": "x"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(
            reverse("registration:onsite_relay_emergency_contact"),
            json.dumps(
                {
                    "orderReference": "REF",
                    "name": "Grace",
                    "relationship": "Friend",
                    "phone": "555",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.order.refresh_from_db()
        self.assertTrue(self.order.waiverPdfUrl)
        self.assertEqual(self.order.emergency_contact.name, "Grace")

    def test_search_by_assigned_badge_number(self):
        OnsiteBadgeAssignment.objects.create(order=self.order, badge_number=77)
        search = reverse("registration:onsite_admin_search")
        for query in ("REF0", "#77", "77", "num:77", "badge:77"):
            response = self.client.get(search, {"search": query})
            self.assertEqual(response.status_code, 200, query)

    def test_check_in_and_badge_numbers(self):
        def post(name, **body):
            return self.client.post(
                reverse(f"registration:{name}"),
                json.dumps({"orderReference": "REF", **body}),
                content_type="application/json",
            )

        response = post(
            "mark_checked_in", wristBandCount=0, cabinNumber="7", campsite="B"
        )
        self.assertTrue(response.json()["success"])
        self.order.refresh_from_db()
        first_time = self.order.checkedInDate
        self.assertEqual(self.order.cabinAssignment, "7")
        self.assertEqual(self.order.wristBandCountPickedUp, 0)
        post("mark_checked_in", wristBandCount=2, cabinNumber="7", campsite="B")
        self.order.refresh_from_db()
        self.assertEqual(self.order.checkedInDate, first_time)

        self.assertEqual(
            post("onsite_add_badge_number", badgeNumber=5).json()["assignedNumbers"],
            [5],
        )
        other = self.make_order("OTHER")
        OnsiteBadgeAssignment.objects.create(order=other, badge_number=6)
        response = post("onsite_add_badge_number", badgeNumber=6)
        self.assertFalse(response.json()["success"])
        self.assertIn("already assigned", response.json()["reason"])


class TestOnsiteAdminBookmark(TestCase):
    def test_trailing_slash_redirects(self):
        response = self.client.get("/registration/onsite/admin/?terminal=1")
        self.assertRedirects(
            response,
            reverse("registration:onsite_admin") + "?terminal=1",
            fetch_redirect_response=False,
        )


@override_settings(
    SQUARE_WEBHOOK_URL="https://reg.example.com/webhook",
    SQUARE_WEBHOOK_SIGNATURE_KEY="key",
)
class TestWebhookSignature(TestCase):
    def post(self, signed_url):
        body = json.dumps({"event_id": str(uuid.uuid4()), "type": "test"})
        digest = hmac.new(b"key", (signed_url + body).encode(), hashlib.sha256)
        return self.client.post(
            reverse("registration:square_webhook"),
            body,
            content_type="application/json",
            headers={
                "x-square-hmacsha256-signature": base64.b64encode(
                    digest.digest()
                ).decode()
            },
        )

    def test_configured_url_is_used(self):
        # Behind the TLS proxy the request itself looks like plain http.
        self.assertEqual(self.post("https://reg.example.com/webhook").status_code, 200)

    def test_forged_webhook_is_rejected_and_not_stored(self):
        response = self.post("https://attacker.example.com/")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PaymentWebhookNotification.objects.exists())


class TestClearWaiverAdmin(SirenConTestCase):
    @override_settings(WAIVER_S3_BUCKET="bucket")
    @patch("boto3.client")
    def test_deletes_the_stored_file(self, client):
        order = self.make_order(
            "NEWREF",
            waiverPdfUrl="https://b.s3.us-east-1.amazonaws.com/waivers/OLD.pdf",
        )
        self.client.force_login(User.objects.create_superuser("admin", password="x"))

        self.client.post(
            reverse("admin:registration_order_changelist"),
            {"action": "clear_waiver_admin", "_selected_action": [order.pk]},
        )

        client.return_value.delete_object.assert_called_once_with(
            Bucket="bucket", Key="waivers/OLD.pdf"
        )
        order.refresh_from_db()
        self.assertIsNone(order.waiverPdfUrl)
