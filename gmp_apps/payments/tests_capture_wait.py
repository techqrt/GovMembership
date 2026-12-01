"""Razorpay can capture a moment AFTER Checkout returns. Verify waits briefly for that instead of showing the member an error."""
from unittest import mock

from gmp.config import Configurations
from gmp_apps.notifications.models import Notification
from gmp_apps.payments import tests as base
from gmp_apps.payments.models import Payment

ORDER, PAY = base.ORDER_ID, base.GATEWAY_PAYMENT_ID


class Clock:
    """A fake clock: sleeping moves it forward, so the tests never really wait."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class CaptureWaitTests(base.PaymentBase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = Clock()
        for name, value in (('payment_verify_capture_wait_seconds', 6), ('payment_verify_capture_poll_seconds', 1.0)):
            patcher = mock.patch.object(Configurations, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, replacement in (('time.monotonic', self.clock.monotonic), ('time.sleep', self.clock.sleep)):
            patcher = mock.patch(f'gmp_apps.payments.views.payment.{target}', replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.member = self.make_member()
        self.started(self.member)

    def authorized(self) -> dict:
        return {'order_id': ORDER, 'status': 'authorized', 'currency': 'INR', 'amount': 10000}

    def captured(self) -> dict:
        return {'order_id': ORDER, 'status': 'captured', 'currency': 'INR', 'amount': 10000}

    def unpaid_order(self) -> dict:
        return {'amount': 10000, 'amount_paid': 0, 'status': 'attempted'}

    def paid_order(self) -> dict:
        return {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}

    def test_a_capture_that_lands_a_moment_later_is_applied_without_an_error(self) -> None:
        self.client_fake.payment.fetch.side_effect = [self.authorized(), self.authorized(), self.captured()]
        self.client_fake.order.fetch.side_effect = [self.unpaid_order(), self.unpaid_order(), self.paid_order()]
        response = self.verify(self.member)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.clock.sleeps, [1.0, 1.0])                    # waited twice, then it was captured
        self.assertEqual((self.level(self.member), Payment.objects.get().status), ('active', 'paid'))
        self.assertEqual(Notification.objects.filter(kind='level_changed').count(), 1)

    def test_the_order_marked_paid_a_moment_after_the_capture_is_waited_for_too(self) -> None:
        self.client_fake.payment.fetch.side_effect = [self.captured(), self.captured()]
        self.client_fake.order.fetch.side_effect = [self.unpaid_order(), self.paid_order()]
        self.assertEqual(self.verify(self.member).status_code, 200)
        self.assertEqual(len(self.clock.sleeps), 1)

    def test_a_payment_that_stays_authorized_gets_a_clear_message_and_is_not_applied(self) -> None:
        self.client_fake.payment.fetch.return_value = self.authorized()
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        response = self.verify(self.member)
        self.assertEqual(response.status_code, 400)
        self.assertIn('being confirmed', response.content.decode())
        self.assertNotIn('could not be confirmed with the payment service', response.content.decode())
        self.assertEqual(sum(self.clock.sleeps), 6.0)                      # it waited the full window, no longer
        self.assertEqual((self.level(self.member), Payment.objects.get().status), ('general', 'pending'))
        self.client_fake.payment.refund.assert_not_called()                # nothing is refunded: the capture may still come

    def test_the_wait_is_bounded_even_if_razorpay_never_answers_ready(self) -> None:
        self.client_fake.payment.fetch.return_value = self.authorized()
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        self.verify(self.member)
        self.assertLessEqual(self.client_fake.payment.fetch.call_count, 7)  # 6 seconds at one poll a second, plus the first look

    def test_the_wait_can_be_switched_off(self) -> None:
        self.client_fake.payment.fetch.return_value = self.authorized()
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        with mock.patch.object(Configurations, 'payment_verify_capture_wait_seconds', 0):
            response = self.verify(self.member)
        self.assertEqual((response.status_code, self.clock.sleeps), (400, []))
        self.assertIn('being confirmed', response.content.decode())

    def test_the_wait_never_applies_anything_it_has_not_checked(self) -> None:
        # Captured at last, but for ANOTHER order, or the wrong amount: still refused, and with the ordinary message.
        for payment_view, order_view, name in (
            ({'order_id': 'order_OTHER', 'status': 'captured', 'currency': 'INR', 'amount': 10000}, self.paid_order(), 'other order'),
            ({'order_id': ORDER, 'status': 'captured', 'currency': 'INR', 'amount': 500}, {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}, 'wrong payment amount'),
            (self.captured(), {'amount': 500, 'amount_paid': 500, 'status': 'paid'}, 'wrong order amount'),
        ):
            self.client_fake.payment.fetch.side_effect = [self.authorized(), payment_view]
            self.client_fake.order.fetch.side_effect = [self.unpaid_order(), order_view]
            response = self.verify(self.member)
            self.assertEqual(response.status_code, 400, name)
            self.assertEqual(self.level(self.member), 'general', name)
            self.assertEqual(Payment.objects.get().status, 'pending', name)

    def test_a_payment_for_someone_elses_order_does_not_make_us_wait(self) -> None:
        self.client_fake.payment.fetch.return_value = {'order_id': 'order_OTHER', 'status': 'authorized', 'currency': 'INR', 'amount': 10000}
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        response = self.verify(self.member)
        self.assertEqual((response.status_code, self.clock.sleeps), (400, []))
        self.assertNotIn('being confirmed', response.content.decode())      # it is not our payment: no promise is made

    def test_a_failed_or_created_payment_is_not_waited_for(self) -> None:
        for status in ('failed', 'created'):
            self.client_fake.payment.fetch.return_value = {'order_id': ORDER, 'status': status, 'currency': 'INR', 'amount': 10000}
            self.client_fake.order.fetch.return_value = self.unpaid_order()
            response = self.verify(self.member)
            self.assertEqual(response.status_code, 400, status)
            self.assertNotIn('being confirmed', response.content.decode(), status)
        self.assertEqual(self.clock.sleeps, [])

    def test_the_signature_is_checked_before_any_waiting(self) -> None:
        import razorpay
        self.client_fake.utility.verify_payment_signature.side_effect = razorpay.errors.SignatureVerificationError('bad')
        self.assertEqual(self.verify(self.member).status_code, 400)
        self.client_fake.payment.fetch.assert_not_called()
        self.assertEqual(self.clock.sleeps, [])

    def test_another_members_order_never_reaches_the_gateway_or_the_wait(self) -> None:
        thief = self.make_member()
        self.assertEqual(self.verify(thief).status_code, 404)
        self.client_fake.payment.fetch.assert_not_called()
        self.assertEqual(self.clock.sleeps, [])

    def test_a_gateway_outage_while_waiting_is_the_ordinary_refusal(self) -> None:
        import razorpay
        self.client_fake.payment.fetch.side_effect = [self.authorized(), razorpay.errors.GatewayError('down')]
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        response = self.verify(self.member)
        self.assertEqual(response.status_code, 400)
        self.assertIn('could not be confirmed with the payment service', response.content.decode())
        self.assertEqual(Payment.objects.get().status, 'pending')

    def test_after_the_message_a_second_verify_succeeds_once_it_is_captured(self) -> None:
        self.client_fake.payment.fetch.return_value = self.authorized()
        self.client_fake.order.fetch.return_value = self.unpaid_order()
        self.assertEqual(self.verify(self.member).status_code, 400)
        self.client_fake.payment.fetch.return_value = self.captured()
        self.client_fake.order.fetch.return_value = self.paid_order()
        self.assertEqual(self.verify(self.member).status_code, 200)
        self.assertEqual(self.level(self.member), 'active')
