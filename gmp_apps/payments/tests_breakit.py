"""How real users (and their networks) break a payment system: five attacks, each with a test, plus a full journey through the
real HTTP stack with real JWT logins. Razorpay is mocked by a small ledger that behaves like the real gateway, and its signature
check ALWAYS passes, so every refusal below comes from OUR checks, not from the SDK."""
import hashlib
import hmac
import json
from datetime import timedelta
from unittest import mock

import razorpay
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from gmp.config import Configurations
from gmp_apps.authentication.models import User
from gmp_apps.authentication.otp_delivery import LocMemOtpBackend
from gmp_apps.content.models import ContentCategory, ContentItem
from gmp_apps.membership.models.referral import Referral, ReferralStatus
from gmp_apps.notifications.models import Notification
from gmp_apps.payments import service
from gmp_apps.payments import tests as base
from gmp_apps.payments.gateway import RazorpayGateway
from gmp_apps.payments.models import Payment
from gmp_apps.payments.service import PaymentService

LOCMEM = 'gmp_apps.authentication.otp_delivery.LocMemOtpBackend'


class Ledger(base.FakeClient):
    """A pretend Razorpay that remembers orders, payments and refunds, so tests can pay the wrong order, pay twice or refund."""

    def __init__(self) -> None:
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.refunds: list[tuple[str, dict]] = []
        self.counter = 0
        self.order.create.side_effect = self._create
        self.order.fetch.side_effect = self._order_fetch
        self.order.payments.side_effect = self._order_payments
        self.payment.fetch.side_effect = self._payment_fetch
        self.payment.refund.side_effect = self._refund

    def _create(self, data: dict) -> dict:
        self.counter += 1
        order_id = f'order_L{self.counter}'
        self.orders[order_id] = {'amount': data['amount'], 'paid': False}
        return {'id': order_id}

    def _order_fetch(self, order_id: str) -> dict:
        if order_id not in self.orders:
            raise razorpay.errors.BadRequestError('no such order')
        order = self.orders[order_id]
        return {'amount': order['amount'], 'amount_paid': order['amount'] if order['paid'] else 0, 'status': 'paid' if order['paid'] else 'created'}

    def _payment_fetch(self, payment_id: str) -> dict:
        if payment_id not in self.payments:
            raise razorpay.errors.BadRequestError('no such payment')
        return dict(self.payments[payment_id])

    def _order_payments(self, order_id: str) -> dict:
        return {'items': [{'id': pid, **p} for pid, p in self.payments.items() if p['order_id'] == order_id]}

    def _refund(self, payment_id: str, data: dict) -> dict:
        self.refunds.append((payment_id, data))
        return {'id': f'rfnd_L{len(self.refunds)}'}

    def pay(self, order_id: str, payment_id: str | None = None, captured: bool = True) -> str:
        """The customer pays this order in Checkout. Returns the gateway payment id."""
        payment_id = payment_id or f'pay_L{len(self.payments) + 1}'
        amount = self.orders[order_id]['amount']
        self.payments[payment_id] = {'order_id': order_id, 'status': 'captured' if captured else 'authorized', 'currency': 'INR', 'amount': amount}
        self.orders[order_id]['paid'] = captured
        return payment_id


@override_settings(OTP_DELIVERY_BACKEND=LOCMEM)
class BreakBase(base.PaymentBase):
    def setUp(self) -> None:
        super().setUp()
        LocMemOtpBackend.outbox.clear()
        self.gateway = Ledger()
        patcher = mock.patch.object(RazorpayGateway, 'get_client', return_value=self.gateway)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- helpers ----
    def start(self, member: User, purpose: str = 'activation') -> tuple[Payment, str]:
        response = self.as_user(member).post(f'/payments/{purpose}/initiate/', {}, format='json')
        self.assertIn(response.status_code, (200, 201), response.content)
        order_id = response.json()['data']['gatewayOrderId']
        return Payment.objects.get(gateway_order_id=order_id), order_id

    def verify_with(self, user: User, order_id: str, payment_id: str):
        return self.as_user(user).post('/payments/verify/', {
            'razorpay_order_id': order_id, 'razorpay_payment_id': payment_id, 'razorpay_signature': 'whatever_the_attacker_wants',
        }, format='json')

    def capture_webhook(self, order_id: str, payment_id: str, **kwargs):
        amount = self.gateway.orders[order_id]['amount']
        body = json.dumps({'event': 'payment.captured', 'payload': {'payment': {'entity': {
            'id': payment_id, 'order_id': order_id, 'amount': amount, 'currency': 'INR', 'status': 'captured'}}}}).encode()
        return self.send_webhook(body, **kwargs)

    def abandon(self, payment: Payment) -> None:
        Payment.objects.filter(pk=payment.pk).update(created_date_time=timezone.now() - timedelta(minutes=45))

    def active_member(self) -> User:
        member = self.make_member(level='active', referrals=0)
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid', paid_date_time=timezone.now())
        return member

    def paid_count(self, member: User, purpose: str) -> int:
        return Payment.objects.filter(user=member, purpose=purpose, status='paid').count()


# ====================================================================================================================
# 1. THE USER PAYS TWICE: a second tab, a Checkout left open past the 30 minute window, a double tap on a slow network
# ====================================================================================================================
class BreakWay1PayTwiceTests(BreakBase):
    def test_two_orders_both_paid_apply_once_and_refund_the_other_in_either_order(self) -> None:
        for first_paid in ('old', 'new'):
            member = self.make_member()
            old, old_order = self.start(member)
            self.abandon(old)                           # the first Checkout tab is still open, but its order is now "abandoned"
            new, new_order = self.start(member)         # the user starts again in a second tab
            self.assertNotEqual(old_order, new_order)
            old.refresh_from_db()
            self.assertEqual(old.status, 'failed')
            pay_old, pay_new = self.gateway.pay(old_order), self.gateway.pay(new_order)   # money leaves the bank TWICE
            order = [(old_order, pay_old), (new_order, pay_new)] if first_paid == 'old' else [(new_order, pay_new), (old_order, pay_old)]
            first = self.verify_with(member, *order[0])
            second = self.verify_with(member, *order[1])
            self.assertEqual(first.status_code, 200, (first_paid, first.content))
            self.assertEqual(second.status_code, 400, (first_paid, second.content))         # told it was not applied, money is coming back
            self.assertEqual(self.level(member), 'active')
            self.assertEqual(self.paid_count(member, 'activation'), 1)
            refunded = [pid for pid, _ in self.gateway.refunds]
            self.assertEqual(refunded, [order[1][1]], first_paid)                          # exactly the second payment, exactly once
            self.assertEqual(Payment.objects.filter(user=member, status='refunded').count(), 1)
            self.assertEqual(Notification.objects.filter(user=member, kind='level_changed').count(), 1)
            self.gateway.refunds.clear()

    def test_a_late_capture_on_an_abandoned_order_still_activates_when_it_is_the_only_payment(self) -> None:
        member = self.make_member()
        old, order = self.start(member)
        self.abandon(old)
        self.start(member)                              # a new attempt closes the old one...
        self.assertEqual(self.verify_with(member, order, self.gateway.pay(order)).status_code, 200)   # ...but the money for it is not lost
        self.assertEqual(self.level(member), 'active')

    def test_double_tap_and_webhook_plus_verify_for_the_same_payment_charge_and_apply_once(self) -> None:
        member = self.make_member()
        _, order = self.start(member)
        self.start(member)
        self.start(member)                              # three taps, one order
        self.assertEqual(Payment.objects.filter(user=member).count(), 1)
        pay = self.gateway.pay(order)
        self.assertEqual(self.capture_webhook(order, pay).status_code, 200)
        self.assertEqual(self.capture_webhook(order, pay).status_code, 200)
        self.assertEqual(self.verify_with(member, order, pay).status_code, 200)
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.assertEqual((self.paid_count(member, 'activation'), self.gateway.refunds), (1, []))

    def test_paying_training_twice_through_two_orders_refunds_the_duplicate(self) -> None:
        member = self.active_member()
        first, order_one = self.start(member, 'training')
        self.abandon(first)
        _, order_two = self.start(member, 'training')
        pay_one, pay_two = self.gateway.pay(order_one), self.gateway.pay(order_two)
        self.assertEqual(self.verify_with(member, order_two, pay_two).status_code, 200)
        self.assertEqual(self.verify_with(member, order_one, pay_one).status_code, 400)
        self.assertEqual(self.paid_count(member, 'training'), 1)
        self.assertEqual([(pid, data['amount']) for pid, data in self.gateway.refunds], [(pay_one, 500000)])
        self.assertEqual(self.level(member), 'active')


# ====================================================================================================================
# 2. MONEY MOVES WHILE THE ACCOUNT CHANGES: suspended, demoted or un-referred mid-payment, and old events replayed
# ====================================================================================================================
class BreakWay2StateChangesTests(BreakBase):
    def test_suspended_after_paying_the_money_comes_back_and_nothing_is_granted(self) -> None:
        member = self.make_member()
        payment, order = self.start(member)
        pay = self.gateway.pay(order)                                           # card charged
        User.objects.filter(pk=member.pk).update(is_active=False)                # an admin suspends the account before verify
        member.refresh_from_db()
        self.assertIn(self.verify_with(member, order, pay).status_code, (401, 403))   # the app's verify call is refused
        self.assertEqual(self.gateway.refunds, [])                                # nothing decided yet: the webhook is the route
        self.assertEqual(self.capture_webhook(order, pay).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual((payment.status, [p for p, _ in self.gateway.refunds]), ('refunded', [pay]))
        self.assertEqual(self.level(member), 'general')
        User.objects.filter(pk=member.pk).update(is_active=True)                  # the account is reinstated, then the old events replay
        member.refresh_from_db()
        calls = self.gateway.payment.fetch.call_count + self.gateway.order.fetch.call_count
        replay = self.verify_with(member, order, pay)
        self.assertEqual(replay.status_code, 400)
        self.assertIn('no longer be verified', replay.content.decode())            # refused up front...
        self.assertEqual(self.gateway.payment.fetch.call_count + self.gateway.order.fetch.call_count, calls)   # ...without spending gateway calls
        self.assertEqual(self.capture_webhook(order, pay).status_code, 200)
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.assertEqual((self.level(member), len(self.gateway.refunds)), ('general', 1))   # never activated, never refunded twice

    def test_referrals_rejected_after_paying_refunds_and_a_later_replay_cannot_resurrect_it(self) -> None:
        member = self.make_member()
        payment, order = self.start(member)
        pay = self.gateway.pay(order)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        self.assertEqual(self.verify_with(member, order, pay).status_code, 400)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.VERIFIED)   # eligible again: the replay must still not work
        for _ in range(2):
            self.capture_webhook(order, pay)
            self.verify_with(member, order, pay)
        payment.refresh_from_db()
        self.assertEqual((payment.status, self.level(member), len(self.gateway.refunds)), ('refunded', 'general', 1))

    def test_an_admin_demotion_is_not_undone_by_replaying_old_payment_events(self) -> None:
        member = self.make_member()
        _, order = self.start(member)
        pay = self.gateway.pay(order)
        self.assertEqual(self.verify_with(member, order, pay).status_code, 200)
        User.objects.filter(pk=member.pk).update(membership_level='general')       # an admin demotes the member by hand
        self.assertEqual(self.capture_webhook(order, pay).status_code, 200)
        self.assertEqual(self.verify_with(member, order, pay).status_code, 200)    # "already verified"
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.assertEqual(self.level(member), 'general')                           # a replay never re-activates
        self.assertEqual(self.gateway.refunds, [])                                # and never refunds a payment that was applied

    def test_a_paid_member_who_was_demoted_is_told_the_truth_not_asked_to_pay_again(self) -> None:
        member = self.make_member()
        _, order = self.start(member)
        self.verify_with(member, order, self.gateway.pay(order))
        User.objects.filter(pk=member.pk).update(membership_level='general')
        card = self.as_user(member).get('/payments/activation/get/').json()['data']
        self.assertEqual((card['paid'], card['canPay']), (True, False))
        self.assertNotIn('Pay the one-time', card['message'])                     # the card must not say "pay" while the button is off
        self.assertEqual(self.as_user(member).post('/payments/activation/initiate/', {}, format='json').status_code, 400)

    def test_a_member_downgraded_before_paying_for_training_is_refunded_and_training_stays_locked(self) -> None:
        member = self.active_member()
        _, order = self.start(member, 'training')
        pay = self.gateway.pay(order)
        Payment.objects.filter(user=member, purpose='activation').update(status='refunded')   # the Rs 100 payment is undone first
        self.assertEqual(self.verify_with(member, order, pay).status_code, 400)
        self.assertFalse(Payment.is_paid(member.user_id, 'training'))
        self.assertEqual([p for p, _ in self.gateway.refunds], [pay])


# ====================================================================================================================
# 3. STEALING AND FORGING: someone else's order or payment, one payment on two orders, a forged webhook
# ====================================================================================================================
class BreakWay3ForgeryTests(BreakBase):
    def setUp(self) -> None:
        super().setUp()
        self.alice, self.eve = self.make_member(), self.make_member()
        self.alice_payment, self.alice_order = self.start(self.alice)
        self.eve_payment, self.eve_order = self.start(self.eve)
        self.alice_pay = self.gateway.pay(self.alice_order)   # Alice really paid

    def untouched(self) -> None:
        self.assertEqual((self.level(self.eve), self.paid_count(self.eve, 'activation')), ('general', 0))
        self.eve_payment.refresh_from_db()
        self.assertEqual(self.eve_payment.status, 'pending')

    def test_eve_using_alices_order_and_payment_gets_a_404_without_touching_the_gateway(self) -> None:
        for name in ('fetch',):
            getattr(self.gateway.payment, name).reset_mock()
        response = self.verify_with(self.eve, self.alice_order, self.alice_pay)
        self.assertEqual(response.status_code, 404)
        self.gateway.payment.fetch.assert_not_called()
        self.gateway.order.fetch.assert_not_called()
        self.assertEqual(self.level(self.alice), 'general')   # and Eve did not settle Alice's order for her either
        self.untouched()

    def test_eve_pairing_her_own_order_with_alices_payment_is_refused_even_if_the_signature_check_passes(self) -> None:
        # Worst case: Eve's own order really IS paid at the gateway (so only the payment-to-order link can stop her).
        eve_real_payment = self.gateway.pay(self.eve_order)
        response = self.verify_with(self.eve, self.eve_order, self.alice_pay)
        self.assertEqual(response.status_code, 400)
        self.untouched()
        self.assertEqual(self.gateway.refunds, [])
        self.assertEqual(eve_real_payment, 'pay_L2')
        self.alice_payment.refresh_from_db()
        self.assertEqual(self.alice_payment.status, 'pending')   # Alice's order is still hers to settle
        self.assertEqual(self.verify_with(self.alice, self.alice_order, self.alice_pay).status_code, 200)

    def test_a_payment_the_gateway_has_only_authorized_is_refused_even_when_the_order_looks_paid(self) -> None:
        pay = self.gateway.pay(self.eve_order, captured=False)
        self.gateway.orders[self.eve_order]['paid'] = True                     # the order says paid, the payment itself is not captured
        self.assertEqual(self.verify_with(self.eve, self.eve_order, pay).status_code, 400)
        self.untouched()

    def test_one_gateway_payment_cannot_pay_two_orders(self) -> None:
        # Eve pays her order E1, abandons it, starts E2, and sends the SAME payment id for E2.
        self.abandon(self.eve_payment)
        _, second_order = self.start(self.eve)
        pay = self.gateway.pay(self.eve_order)
        self.assertEqual(self.verify_with(self.eve, second_order, pay).status_code, 400)
        self.assertEqual(self.paid_count(self.eve, 'activation'), 0)
        self.assertEqual(self.verify_with(self.eve, self.eve_order, pay).status_code, 200)   # the order that WAS paid is applied

    def test_an_authorized_but_not_captured_payment_is_never_applied(self) -> None:
        pay = self.gateway.pay(self.eve_order, captured=False)
        self.assertEqual(self.verify_with(self.eve, self.eve_order, pay).status_code, 400)      # verify asks the gateway: not captured
        authorized = json.dumps({'event': 'payment.captured', 'payload': {'payment': {'entity': {
            'id': pay, 'order_id': self.eve_order, 'amount': 10000, 'currency': 'INR', 'status': 'authorized'}}}}).encode()
        self.assertEqual(self.send_webhook(authorized).status_code, 200)                        # a signed event whose payment is only authorized
        self.assertEqual(PaymentService.reconcile_pending(), 0)                                 # and the background check agrees
        self.untouched()

    def test_a_signed_webhook_for_the_wrong_amount_or_currency_is_ignored(self) -> None:
        pay = self.gateway.pay(self.eve_order)
        for amount, currency in ((100, 'INR'), (10000, 'USD'), (10001, 'INR')):
            body = json.dumps({'event': 'payment.captured', 'payload': {'payment': {'entity': {
                'id': pay, 'order_id': self.eve_order, 'amount': amount, 'currency': currency, 'status': 'captured'}}}}).encode()
            self.assertEqual(self.send_webhook(body).status_code, 200)
        self.untouched()

    def test_a_forged_webhook_cannot_activate_anyone(self) -> None:
        pay = self.gateway.pay(self.eve_order)
        good_body = json.dumps({'event': 'payment.captured', 'payload': {'payment': {'entity': {
            'id': pay, 'order_id': self.eve_order, 'amount': 10000, 'currency': 'INR', 'status': 'captured'}}}}).encode()
        forged = [
            dict(secret=''),                                                          # signed with an empty key
            dict(secret='guess'),                                                     # wrong key
            dict(signature=''),                                                       # no signature
            dict(signature='0' * 64),                                                 # right shape, wrong value
            dict(signature=hmac.new(base.WEBHOOK_SECRET.encode(), good_body + b' ', hashlib.sha256).hexdigest()),   # signature of another body
            dict(signature=base.WEBHOOK_SECRET),                                      # the secret itself
        ]
        for kwargs in forged:
            self.assertEqual(self.send_webhook(good_body, **kwargs).status_code, 400, kwargs)
        # a webhook with no payload structure at all, validly signed, is acknowledged and ignored
        self.assertEqual(self.send_webhook(b'{"event": "payment.captured", "payload": {"payment": "x"}}').status_code, 200)
        self.untouched()

    def test_eve_cannot_see_or_probe_alices_payment_through_history(self) -> None:
        mine = self.as_user(self.eve)
        theirs = mine.get(f'/payments/get/?payment_id={self.alice_payment.payment_id}')
        missing = mine.get('/payments/get/?payment_id=987654')
        self.assertEqual((theirs.status_code, missing.status_code), (404, 404))
        self.assertEqual(theirs.json(), missing.json())                               # indistinguishable
        listing = mine.get(f'/payments/get_all/?user_id={self.alice.user_id}&userId={self.alice.user_id}&limit=100').json()['data']['data']
        self.assertEqual([r['paymentId'] for r in listing], [self.eve_payment.payment_id])


# ====================================================================================================================
# 4. HOSTILE INPUT: overflow, wrong types, injection, huge bodies, wrong content types, parameter games
# ====================================================================================================================
class BreakWay4HostileInputTests(BreakBase):
    def check(self, response, label) -> None:
        self.assertLess(response.status_code, 500, (label, response.status_code, response.content[:300]))
        text = response.content.decode(errors='replace')
        for leak in ('Traceback', 'sqlite', 'OverflowError', 'django.', base.KEY_SECRET, base.WEBHOOK_SECRET, 'File "/'):
            self.assertNotIn(leak, text, (label, leak))

    def run_inputs(self) -> None:
        member = self.make_member()
        other = self.make_member()
        mine, _ = self.start(member)
        theirs = Payment.objects.create(user=other, purpose='activation', amount=100, status='failed')
        before = Payment.objects.count()
        client = self.as_user(member)
        huge = 'A' * 20000
        ids = ['99999999999999999999999', '9' * 400, '-1', '0', '1.5', 'abc', '', ' ', '1;DROP TABLE payment', "1' OR '1'='1", '1e3', '%00', '١٢٣', '+1', '0x10',
               '\x00', 'None', 'null', '[]', '1&payment_id=2']
        for value in ids:
            self.check(client.get('/payments/get/', {'payment_id': value}), f'get {value[:20]!r}')
        self.check(client.get(f'/payments/get/?payment_id={theirs.payment_id}&payment_id={mine.payment_id}'), 'duplicate param')
        values = [None, True, 12, 1.5, [], ['order_x'], {}, {'a': 1}, huge, '', ' ', 'order_x\x00', "x' OR 1=1 --", '<script>alert(1)</script>', '\U0001F600' * 50]
        for a in values:
            for field in ('razorpay_order_id', 'razorpay_payment_id', 'razorpay_signature'):
                body = {'razorpay_order_id': 'order_x', 'razorpay_payment_id': 'pay_x', 'razorpay_signature': 'sig', field: a}
                self.check(client.post('/payments/verify/', body, format='json'), f'verify {field}={str(a)[:20]!r}')
        for body in (b'', b'[]', b'null', b'"text"', b'{', b'{"razorpay_order_id": ' + b'1' * 100000 + b'}', b'\xff\xfe', b'{"a": ' * 2000):
            self.check(client.post('/payments/verify/', data=body, content_type='application/json'), f'raw body {body[:15]!r}')
        for content_type in ('text/plain', 'application/xml', 'multipart/form-data; boundary=x', 'application/x-www-form-urlencoded'):
            self.check(client.post('/payments/verify/', data='razorpay_order_id=o&razorpay_payment_id=p&razorpay_signature=s', content_type=content_type), content_type)
        for path in ('/payments/activation/initiate/', '/payments/training/initiate/'):
            for body in ({'amount': -5, 'currency': 'USD', 'user_id': other.user_id, 'purpose': 'training', 'status': 'paid', 'payment_id': theirs.payment_id}, [], 'x'):
                self.check(client.post(path, body, format='json'), f'{path} {str(body)[:20]}')
        queries = ['limit=0', 'limit=101', 'limit=99999999999999999999999', 'page_num=0', 'page_num=-3', f'page_num={10 ** 30}', 'page_num=abc', 'sort_by=gatewayOrderId',
                   "sort_by=amount'--", 'sort_order=sideways', "filter_key=status&filter_value=paid' OR '1'='1", 'filter_key=status&filter_value=' + huge,
                   'filter_key=status&filter_value=zzz', 'filter_key=user__password&filter_value=x', 'filter_key=purpose', 'filter_value=paid', 'from_date=31-02-26',
                   'from_date=garbage', 'from_date=01-01-99&to_date=01-01-20', 'values=gatewayOrderId', 'values=' + ','.join(['status'] * 500), 'values=paymentId,,status',
                   'search_key=' + huge, 'search_key=%00', f'user_id={other.user_id}', f'member={other.user_id}&filter_key=status&filter_value=failed', 'values=*', 'limit=1&limit=100']
        for query in queries:
            response = client.get(f'/payments/get_all/?{query}')
            self.check(response, query[:40])
            if response.status_code == 200:   # whatever it asked, it only ever sees its own rows
                rows = response.json()['data']['data']
                self.assertTrue(all(r.get('paymentId', mine.payment_id) == mine.payment_id for r in rows), query[:40])
        for path in ('/payments/activation/get/', '/payments/training/get/'):
            self.check(client.get(path + f'?user_id={other.user_id}&amount=1'), path)
        for method in ('put', 'patch', 'delete'):
            for path in ('/payments/verify/', '/payments/get_all/', '/payments/activation/initiate/', '/payments/webhook/razorpay/'):
                self.check(getattr(client, method)(path, {}, format='json'), f'{method} {path}')
        self.check(APIClient().get('/payments/webhook/razorpay/'), 'webhook GET')
        self.assertEqual(Payment.objects.count(), before)    # none of that created, changed or paid anything
        mine.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual((mine.status, theirs.status), ('pending', 'failed'))
        self.assertEqual(self.level(member), 'general')

    def test_no_input_produces_a_server_error_or_a_leak(self) -> None:
        self.run_inputs()

    def test_the_same_inputs_in_debug_mode_leak_nothing_either(self) -> None:
        with mock.patch.object(Configurations, 'debug', True):
            self.run_inputs()

    def test_the_webhook_survives_hostile_bodies_once_signed(self) -> None:
        bodies = [b'', b'null', b'[]', b'"x"', b'{"event": 5}', b'{"event": "payment.captured"}', b'{"event": "payment.captured", "payload": []}',
                  b'{"event": "refund.processed", "payload": {"refund": {"entity": {"id": 1, "payment_id": [], "amount": "x", "notes": "n"}}}}',
                  b'{"event": "refund.failed", "payload": {"refund": {"entity": {"id": "r", "notes": {"payment_id": "99999999999999999999999999"}}}}}',
                  b'{"event": "payment.captured", "payload": {"payment": {"entity": {"id": "p", "order_id": "' + b'o' * 5000 + b'", "status": "captured"}}}}',
                  b'\xff\xfe\x00', b'{"a": ' * 3000]
        for body in bodies:
            response = self.send_webhook(body)
            self.assertIn(response.status_code, (200, 400), (body[:40], response.status_code))
            self.assertNotIn('Traceback', response.content.decode())


# ====================================================================================================================
# 5. HAMMERING, GUESSING AND SKIPPING STEPS: floods, id enumeration, the steps in the wrong order
# ====================================================================================================================
class BreakWay5AbuseTests(BreakBase):
    def test_a_flood_of_initiates_is_throttled_and_creates_one_order(self) -> None:
        member = self.make_member()
        codes = [self.as_user(member).post('/payments/activation/initiate/', {}, format='json').status_code for _ in range(30)]
        self.assertEqual(codes[0], 201)
        self.assertEqual(set(codes[1:20]), {200})
        self.assertEqual(set(codes[20:]), {429})                                   # 20 per minute per member
        self.assertEqual((Payment.objects.count(), self.gateway.order.create.call_count), (1, 1))
        other = self.make_member()
        self.assertEqual(self.initiate(other).status_code, 201)                    # one member's flood does not lock others out

    def test_guessing_order_ids_never_reaches_the_gateway_and_is_throttled(self) -> None:
        attacker, victim = self.make_member(), self.make_member()
        _, victim_order = self.start(victim)
        before = self.gateway.order.fetch.call_count + self.gateway.payment.fetch.call_count
        statuses = [self.verify_with(attacker, f'order_L{n}', f'pay_L{n}').status_code for n in range(1, 40)]   # includes the victim's real id
        self.assertEqual(set(statuses[:20]), {404})                               # unknown AND someone else's look identical
        self.assertEqual(set(statuses[20:]), {429})
        self.assertEqual(self.gateway.order.fetch.call_count + self.gateway.payment.fetch.call_count, before)   # no gateway call was spent
        self.assertEqual(self.level(victim), 'general')

    def test_sequential_payment_id_enumeration_finds_only_ones_own_rows(self) -> None:
        mine = self.make_member()
        others = [Payment.objects.create(user=self.make_member(), purpose='activation', amount=100) for _ in range(5)]
        own = Payment.objects.create(user=mine, purpose='training', amount=5000)
        client = self.as_user(mine)
        found = [pid for pid in range(1, own.payment_id + 20) if client.get(f'/payments/get/?payment_id={pid}').status_code == 200]
        self.assertEqual(found, [own.payment_id])
        self.assertEqual(len(others), 5)

    def test_every_step_in_the_wrong_order_is_refused_and_changes_nothing(self) -> None:
        general = self.make_member(referrals=4)                                    # one referral short
        steps = {
            'verify before initiate': self.verify_with(general, 'order_L1', 'pay_L1'),
            'activate without enough referrals': self.initiate(general),
            'training as a General member': self.as_user(general).post('/payments/training/initiate/', {}, format='json'),
        }
        for name, response in steps.items():
            self.assertIn(response.status_code, (400, 404), name)
        grandfathered = self.make_member(level='active', referrals=0)               # Active but never paid the Rs 100
        self.assertEqual(self.as_user(grandfathered).post('/payments/training/initiate/', {}, format='json').status_code, 400)
        self.assertEqual(self.initiate(grandfathered).status_code, 400)              # and Active members cannot buy activation
        self.assertFalse(Payment.objects.exists())
        self.gateway.order.create.assert_not_called()
        for member in (general, grandfathered):
            self.assertEqual(self.as_user(member).get('/payments/get_all/').json()['data']['data'], [])

    def test_a_member_who_gave_up_and_returns_after_a_day_starts_clean(self) -> None:
        member = self.make_member()
        stale, order = self.start(member)
        Payment.objects.filter(pk=stale.pk).update(created_date_time=timezone.now() - timedelta(days=3))   # beyond every window
        self.assertEqual(PaymentService.reconcile_pending(), 0)                     # the gateway order was never paid: nothing to settle
        _, fresh = self.start(member)
        self.assertNotEqual(order, fresh)
        self.assertEqual(self.verify_with(member, fresh, self.gateway.pay(fresh)).status_code, 200)
        self.assertEqual(self.level(member), 'active')


# ====================================================================================================================
# FULL JOURNEY (smoke): real registration, OTP, referrals, JWT login, both payments, tutorials, history, suspension
# ====================================================================================================================
@override_settings(OTP_DELIVERY_BACKEND=LOCMEM)
class FullJourneySmokeTests(BreakBase):
    def register(self, email: str, code: str | None = None) -> None:
        body = {'full_name': 'Journey Person', 'email': email, 'password': base.PASSWORD}
        if code:
            body['referral_code'] = code
        cache.clear()
        self.assertEqual(APIClient().post('/auth/register/', body, format='json', REMOTE_ADDR=f'10.1.{abs(hash(email)) % 200}.{abs(hash(email[::-1])) % 200}').status_code, 200)
        otp = [m for m in LocMemOtpBackend.outbox if m['destination'] == email][-1]['code']
        self.assertEqual(APIClient().post('/auth/verify_otp/', {'identifier': email, 'otp': otp}, format='json').status_code, 200)

    def login(self, email: str) -> APIClient:
        cache.clear()
        response = APIClient().post('/auth/login/', {'identifier': email, 'password': base.PASSWORD}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + response.json()['data']['access'])
        return client

    def test_the_whole_member_journey_over_real_http(self) -> None:
        category = ContentCategory.objects.create(name='Skills')
        ContentItem.objects.create(title='Handbook', content_type='tutorial', category=category, body='b', summary='s', status='published', publish_at=timezone.now() - timedelta(hours=1))
        ContentItem.objects.create(title='Notice', content_type='announcement', category=category, body='b', summary='s', status='published', publish_at=timezone.now() - timedelta(hours=1))
        # 1. register the referrer and verify
        self.register('journey@example.com')
        referrer = User.objects.get(email='journey@example.com')
        me = self.login('journey@example.com')
        progress = me.get('/membership/progress/get/').json()['data']
        self.assertEqual((progress['membershipLevel'], progress['eligibleToActivate'], progress['trainingUnlocked']), ('general', False, False))
        self.assertFalse(me.get('/payments/activation/get/').json()['data']['canPay'])
        self.assertEqual(me.post('/payments/activation/initiate/', {}, format='json').status_code, 400)     # not eligible yet
        # 2. five real friends register with the code and verify: eligible, but NOT Active yet
        for number in range(5):
            self.register(f'friend{number}@example.com', referrer.referral_code)
        me = self.login('journey@example.com')
        progress = me.get('/membership/progress/get/').json()['data']
        self.assertEqual((progress['membershipLevel'], progress['verifiedReferrals'], progress['eligibleToActivate']), ('general', 5, True))
        self.assertEqual(Notification.objects.filter(user=referrer, kind='activation_eligible').count(), 1)
        card = me.get('/payments/activation/get/').json()['data']
        self.assertEqual((card['amount'], card['canPay'], card['paid']), ('100.00', True, False))
        self.assertEqual([i['title'] for i in me.get('/content/get_all/').json()['data']['data']], ['Notice'])   # no tutorial yet
        # 3. pay the Rs 100
        initiated = me.post('/payments/activation/initiate/', {}, format='json')
        self.assertEqual(initiated.status_code, 201)
        order = initiated.json()['data']
        self.assertEqual((order['amount'], order['purpose'], order['currency']), (10000, 'activation', 'INR'))
        self.assertEqual(me.post('/payments/activation/initiate/', {}, format='json').json()['data']['gatewayOrderId'], order['gatewayOrderId'])
        pay = self.gateway.pay(order['gatewayOrderId'])
        verified = me.post('/payments/verify/', {'razorpay_order_id': order['gatewayOrderId'], 'razorpay_payment_id': pay, 'razorpay_signature': 's'}, format='json')
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(me.get('/membership/progress/get/').json()['data']['membershipLevel'], 'active')
        self.assertEqual(me.get('/auth/profile/get/').json()['data']['membershipLevel'], 'active')
        self.assertTrue(me.get('/payments/activation/get/').json()['data']['paid'])
        # 4. training: the first verify hits a gateway outage, the user is told so, and the background check settles it later
        card = me.get('/payments/training/get/').json()['data']
        self.assertEqual((card['amount'], card['canPay'], card['activationPaid']), ('5000.00', True, True))
        training = me.post('/payments/training/initiate/', {}, format='json').json()['data']
        pay_t = self.gateway.pay(training['gatewayOrderId'])
        with mock.patch.object(self.gateway.payment, 'fetch', side_effect=razorpay.errors.GatewayError('outage')):
            outage = me.post('/payments/verify/', {'razorpay_order_id': training['gatewayOrderId'], 'razorpay_payment_id': pay_t, 'razorpay_signature': 's'}, format='json')
        self.assertEqual(outage.status_code, 400)
        self.assertFalse(me.get('/auth/profile/get/').json()['data']['trainingUnlocked'])
        Payment.objects.filter(gateway_order_id=training['gatewayOrderId']).update(created_date_time=timezone.now() - timedelta(minutes=30))
        self.assertEqual(PaymentService.reconcile_pending(), 1)                    # the Celery job, called directly
        self.assertTrue(me.get('/auth/profile/get/').json()['data']['trainingUnlocked'])
        self.assertEqual(sorted(i['title'] for i in me.get('/content/get_all/').json()['data']['data']), ['Handbook', 'Notice'])
        self.assertEqual(me.get('/dashboard/get/').status_code, 200)
        # 5. history is complete and clean
        history = me.get('/payments/get_all/').json()['data']['data']
        self.assertEqual(sorted((r['purpose'], r['status'], r['amount']) for r in history), [('activation', 'paid', '100.00'), ('training', 'paid', '5000.00')])
        text = json.dumps(history)
        for secret in (pay, pay_t, order['gatewayOrderId'], base.KEY_SECRET, base.WEBHOOK_SECRET):
            self.assertNotIn(secret, text)
        # 6. nothing can be paid again, and no money was returned
        self.assertEqual(me.post('/payments/activation/initiate/', {}, format='json').status_code, 400)
        self.assertEqual(me.post('/payments/training/initiate/', {}, format='json').status_code, 400)
        self.assertEqual(self.gateway.refunds, [])
        # 7. suspended: the same token stops working at once
        User.objects.filter(pk=referrer.pk).update(is_active=False)
        for path in ('/payments/get_all/', '/payments/activation/get/', '/membership/progress/get/'):
            self.assertIn(me.get(path).status_code, (401, 403), path)
        self.assertIn(me.post('/payments/activation/initiate/', {}, format='json').status_code, (401, 403))
