import hashlib
import hmac
import json
from datetime import timedelta
from unittest import mock

import razorpay
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from gmp.config import Configurations
from gmp_apps.authentication.models import User
from gmp_apps.membership.models import Referral
from gmp_apps.membership.models.referral import ReferralStatus
from gmp_apps.notifications.models import Notification
from gmp_apps.payments import service
from gmp_apps.payments.gateway import RazorpayGateway
from gmp_apps.payments.models import Payment, PaymentPurpose, PaymentStatus
from gmp_apps.payments.service import PaymentService

PASSWORD = 'Sunrise#Valley42'
KEY_ID, KEY_SECRET, WEBHOOK_SECRET = 'rzp_test_placeholder', 'placeholder_secret', 'placeholder_webhook_secret'
FAST_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
ORDER_ID, GATEWAY_PAYMENT_ID, SIGNATURE = 'order_TEST1', 'pay_TEST1', 'sig_TEST1_unique_marker'


class FakeClient:
    """Stands in for razorpay.Client. No test ever reaches the network."""

    def __init__(self) -> None:
        self.order = mock.Mock()
        self.payment = mock.Mock()
        self.utility = mock.Mock()
        self.order.create.return_value = {'id': ORDER_ID}
        self.order.fetch.return_value = {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}
        self.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'captured', 'currency': 'INR', 'amount': 10000}
        self.payment.refund.return_value = {'id': 'rfnd_TEST1'}


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class PaymentBase(APITestCase):
    def setUp(self) -> None:
        cache.clear()
        self.client_fake = FakeClient()
        for target, value in (
            (Configurations, ('razorpay_key_id', KEY_ID)), (Configurations, ('razorpay_key_secret', KEY_SECRET)),
            (Configurations, ('razorpay_webhook_secret', WEBHOOK_SECRET)), (Configurations, ('referral_flag_same_ip', False)),
        ):
            patcher = mock.patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)
        wait = mock.patch.object(Configurations, 'payment_verify_capture_wait_seconds', 0)   # tests never really wait; the wait has its own tests
        wait.start()
        self.addCleanup(wait.stop)
        gateway = mock.patch.object(RazorpayGateway, 'get_client', return_value=self.client_fake)
        gateway.start()
        self.addCleanup(gateway.stop)
        self.counter = 0

    def make_member(self, level: str = 'general', referrals: int = 5, **extra) -> User:
        self.counter += 1
        user = User.objects.create_user(
            full_name=f'Member Number{self.counter}', password=PASSWORD, email=f'm{self.counter}@example.com',
            membership_level=level, email_verified=True, **extra,
        )
        for _ in range(referrals):
            self.counter += 1
            referred = User.objects.create_user(
                full_name='Friend', password=PASSWORD, email=f'f{self.counter}@example.com', email_verified=True,
            )
            Referral.objects.create(referrer=user, referred=referred, status=ReferralStatus.VERIFIED, verified_date_time=timezone.now())
        return user

    def as_user(self, user: User) -> APIClient:
        client = APIClient()
        client.force_authenticate(user)
        return client

    def level(self, user: User) -> str:
        user.refresh_from_db()
        return user.membership_level

    def initiate(self, user: User):
        return self.as_user(user).post('/payments/activation/initiate/', {}, format='json')

    def verify(self, user: User, order_id: str = ORDER_ID, payment_id: str = GATEWAY_PAYMENT_ID):
        return self.as_user(user).post('/payments/verify/', {
            'razorpay_order_id': order_id, 'razorpay_payment_id': payment_id, 'razorpay_signature': SIGNATURE,
        }, format='json')

    def started(self, user: User) -> Payment:
        self.assertEqual(self.initiate(user).status_code, 201)
        return Payment.objects.get(user=user)

    def webhook_body(self, order_id: str = ORDER_ID, amount: int = 10000, status: str = 'captured') -> bytes:
        return json.dumps({'event': 'payment.captured', 'payload': {'payment': {'entity': {
            'id': GATEWAY_PAYMENT_ID, 'order_id': order_id, 'amount': amount, 'currency': 'INR', 'status': status,
        }}}}).encode()

    def send_webhook(self, body: bytes, secret: str = WEBHOOK_SECRET, signature: str | None = None, **extra):
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest() if signature is None else signature
        headers = {'HTTP_X_RAZORPAY_SIGNATURE': signature} if signature != '' else {}
        return APIClient().post('/payments/webhook/razorpay/', data=body, content_type='application/json', **headers, **extra)


class InitiateTests(PaymentBase):
    def test_eligible_general_member_gets_an_order_for_the_server_amount(self) -> None:
        member = self.make_member()
        response = self.as_user(member).post('/payments/activation/initiate/', {'amount': 1, 'user_id': 999}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        data = response.json()['data']
        self.assertEqual((data['amount'], data['currency'], data['gatewayOrderId'], data['razorpayKeyId']), (10000, 'INR', ORDER_ID, KEY_ID))
        call = self.client_fake.order.create.call_args.kwargs['data']
        self.assertEqual(call['amount'], 10000)   # the client's amount of 1 was ignored
        self.assertLessEqual(len(call['receipt']), 40)
        self.assertNotIn('@', json.dumps(call))   # no personal data goes to the gateway
        payment = Payment.objects.get()
        self.assertEqual((payment.user_id, payment.status, str(payment.amount)), (member.user_id, 'pending', '100.00'))

    def test_amount_follows_the_server_configuration(self) -> None:
        member = self.make_member()
        with mock.patch.object(Configurations, 'activation_amount_rupees', 250):
            self.initiate(member)
        self.assertEqual(self.client_fake.order.create.call_args.kwargs['data']['amount'], 25000)

    def test_repeat_initiate_returns_the_same_open_order(self) -> None:
        member = self.make_member()
        self.initiate(member)
        again = self.initiate(member)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()['data']['gatewayOrderId'], ORDER_ID)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.client_fake.order.create.call_count, 1)

    def test_an_abandoned_attempt_is_closed_and_a_new_one_starts(self) -> None:
        member = self.make_member()
        old = self.started(member)
        Payment.objects.filter(pk=old.pk).update(created_date_time=timezone.now() - timedelta(minutes=45))
        self.client_fake.order.create.return_value = {'id': 'order_TEST2'}
        self.assertEqual(self.initiate(member).status_code, 201)
        old.refresh_from_db()
        self.assertEqual(old.status, 'failed')
        self.assertEqual(Payment.objects.count(), 2)

    def test_not_enough_referrals_is_refused(self) -> None:
        member = self.make_member(referrals=4)
        response = self.initiate(member)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.exists())
        self.client_fake.order.create.assert_not_called()

    def test_unverified_or_flagged_referrals_do_not_count(self) -> None:
        member = self.make_member(referrals=4)
        extra = User.objects.create_user(full_name='X Y', password=PASSWORD, email='x@example.com', email_verified=True)
        Referral.objects.create(referrer=member, referred=extra, status=ReferralStatus.FLAGGED)
        self.assertEqual(self.initiate(member).status_code, 400)

    def test_already_active_and_permanent_members_do_not_pay(self) -> None:
        for level in ('active', 'permanent'):
            member = self.make_member(level=level)
            self.assertEqual(self.initiate(member).status_code, 400)
        self.assertFalse(Payment.objects.exists())

    def test_a_member_who_already_paid_cannot_pay_again(self) -> None:
        member = self.make_member()
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid', paid_date_time=timezone.now())
        self.assertEqual(self.initiate(member).status_code, 400)

    def test_login_and_role_are_required(self) -> None:
        self.assertEqual(APIClient().post('/payments/activation/initiate/', {}, format='json').status_code, 401)
        admin = User.objects.create_user(full_name='Ad Min', password=PASSWORD, email='ad@example.com', role='admin', email_verified=True)
        self.assertEqual(self.initiate(admin).status_code, 403)

    def test_a_suspended_member_cannot_start_a_payment(self) -> None:
        member = self.make_member(is_active=False)
        self.assertIn(self.initiate(member).status_code, (401, 403))
        self.assertFalse(Payment.objects.exists())

    def test_payments_switched_off_without_keys(self) -> None:
        member = self.make_member()
        with mock.patch.object(Configurations, 'razorpay_key_id', ''):
            self.assertEqual(self.initiate(member).status_code, 503)
        self.assertFalse(Payment.objects.exists())

    def test_gateway_failure_marks_the_attempt_failed_and_answers_503(self) -> None:
        member = self.make_member()
        self.client_fake.order.create.side_effect = razorpay.errors.ServerError('boom secret detail')
        response = self.initiate(member)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('boom', json.dumps(response.json()))
        self.assertEqual(Payment.objects.get().status, 'failed')
        self.client_fake.order.create.side_effect = None
        self.assertEqual(self.initiate(member).status_code, 201)   # the member can simply try again

    def test_the_order_is_created_after_the_database_commit(self) -> None:
        member = self.make_member()
        baseline = len(transaction.get_connection().savepoint_ids)   # the test's own wrapper, not the service's
        depth = []

        def create(**kwargs):
            depth.append(len(transaction.get_connection().savepoint_ids))
            return {'id': ORDER_ID}
        self.client_fake.order.create.side_effect = create
        self.initiate(member)
        self.assertEqual(depth, [baseline])   # no transaction of the service is open while Razorpay is called


class ActivationCardTests(PaymentBase):
    def test_card_for_each_state(self) -> None:
        near = self.make_member(referrals=3)
        data = self.as_user(near).get('/payments/activation/get/').json()['data']
        self.assertEqual((data['amount'], data['eligibleToActivate'], data['canPay'], data['paid']), ('100.00', False, False, False))
        self.assertIn('2 more', data['message'])
        ready = self.make_member()
        data = self.as_user(ready).get('/payments/activation/get/').json()['data']
        self.assertEqual((data['eligibleToActivate'], data['canPay']), (True, True))
        active = self.make_member(level='active')
        data = self.as_user(active).get('/payments/activation/get/').json()['data']
        self.assertEqual((data['alreadyActive'], data['canPay']), (True, False))

    def test_login_required(self) -> None:
        self.assertEqual(APIClient().get('/payments/activation/get/').status_code, 401)

    def test_progress_response_shows_eligibility_and_price(self) -> None:
        member = self.make_member()
        data = self.as_user(member).get('/membership/progress/get/').json()['data']
        self.assertEqual((data['eligibleToActivate'], data['activationAmount'], data['membershipLevel']), (True, '100.00', 'general'))


class VerifyTests(PaymentBase):
    def test_a_good_payment_makes_the_member_active_and_notifies_once(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        response = self.verify(member)
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(self.level(member), 'active')
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_payment_id), ('paid', GATEWAY_PAYMENT_ID))
        self.assertIsNotNone(payment.paid_date_time)
        self.assertEqual(Notification.objects.filter(user=member, kind='level_changed').count(), 1)
        self.client_fake.utility.verify_payment_signature.assert_called_once()
        self.client_fake.payment.refund.assert_not_called()

    def test_verifying_again_changes_nothing(self) -> None:
        member = self.make_member()
        self.started(member)
        self.verify(member)
        again = self.verify(member)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Notification.objects.filter(kind='level_changed').count(), 1)
        self.assertEqual(Payment.objects.filter(status='paid').count(), 1)

    def test_a_bad_signature_changes_nothing(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.utility.verify_payment_signature.side_effect = razorpay.errors.SignatureVerificationError('bad')
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(Payment.objects.get().status, 'pending')
        self.client_fake.payment.fetch.assert_not_called()

    def test_the_signature_is_checked_against_our_own_order_id(self) -> None:
        member = self.make_member()
        self.started(member)
        self.verify(member)
        sent = self.client_fake.utility.verify_payment_signature.call_args.args[0]
        self.assertEqual(sent['razorpay_order_id'], ORDER_ID)

    def test_amount_mismatch_is_refused(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.order.fetch.return_value = {'amount': 100, 'amount_paid': 100, 'status': 'paid'}
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_a_payment_that_was_not_captured_is_refused(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'authorized', 'currency': 'INR', 'amount': 10000}
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_the_order_amount_alone_must_match_what_we_asked_for(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.order.fetch.return_value = {'amount': 20000, 'amount_paid': 10000, 'status': 'paid'}
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_a_payment_for_another_order_or_currency_is_refused(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.payment.fetch.return_value = {'order_id': 'order_OTHER', 'status': 'captured', 'currency': 'INR', 'amount': 10000}
        self.assertEqual(self.verify(member).status_code, 400)
        self.client_fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'captured', 'currency': 'USD', 'amount': 10000}
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_gateway_lookup_failure_is_a_refusal_not_a_crash(self) -> None:
        member = self.make_member()
        self.started(member)
        self.client_fake.payment.fetch.side_effect = razorpay.errors.GatewayError('down')
        self.assertEqual(self.verify(member).status_code, 400)

    def test_another_members_order_is_not_found(self) -> None:
        owner, thief = self.make_member(), self.make_member()
        self.started(owner)
        self.assertEqual(self.verify(thief).status_code, 404)
        self.assertEqual(self.level(thief), 'general')
        self.assertEqual(self.level(owner), 'general')
        self.assertEqual(self.verify(thief, order_id='order_NOPE').status_code, 404)

    def test_login_required_and_fields_required(self) -> None:
        self.assertEqual(APIClient().post('/payments/verify/', {}, format='json').status_code, 401)
        self.assertEqual(self.as_user(self.make_member()).post('/payments/verify/', {}, format='json').status_code, 400)

    def test_a_refunded_payment_cannot_be_verified_back_to_life(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        Payment.objects.filter(pk=payment.pk).update(status='refunded')
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_no_secret_or_gateway_internals_in_any_response(self) -> None:
        member = self.make_member()
        bodies = [self.initiate(member).content.decode()]
        bodies.append(self.verify(member).content.decode())
        bodies.append(self.as_user(member).get('/payments/get_all/').content.decode())
        payment_id = Payment.objects.get().payment_id
        bodies.append(self.as_user(member).get(f'/payments/get/?payment_id={payment_id}').content.decode())
        for text in bodies:
            for forbidden in (KEY_SECRET, WEBHOOK_SECRET, SIGNATURE, GATEWAY_PAYMENT_ID, 'rfnd_', 'failure', 'gatewayPaymentId'):
                self.assertNotIn(forbidden, text)


class SettleTests(PaymentBase):
    def test_settle_is_idempotent_and_applies_once(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.APPLIED)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.ALREADY_APPLIED)
        self.assertEqual(Notification.objects.filter(kind='level_changed').count(), 1)
        self.assertEqual(self.level(member), 'active')

    def test_eligibility_lost_between_initiate_and_settle_refunds_and_changes_nothing(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        Referral.objects.filter(referrer=member).first().delete()   # eligibility is gone before the money arrives
        Referral.objects.filter(referrer=member).first().delete()
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.assertEqual(self.level(member), 'general')
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id), ('refunded', 'rfnd_TEST1'))
        self.assertIsNotNone(payment.refund_requested_date_time)
        self.client_fake.payment.refund.assert_called_once_with(GATEWAY_PAYMENT_ID, {'amount': 10000, 'notes': {'payment_id': str(payment.payment_id)}})
        self.assertFalse(Notification.objects.filter(kind='level_changed').exists())

    def test_verify_route_reports_a_refund_when_not_eligible_any_more(self) -> None:
        member = self.make_member()
        self.started(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        response = self.verify(member)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_a_refund_the_gateway_refuses_stays_owed_and_is_never_called_refunded(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        self.client_fake.payment.refund.side_effect = razorpay.errors.ServerError('gateway down')
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refund_owed')
        self.assertEqual((payment.refund_attempts, payment.gateway_refund_id), (1, None))
        self.assertTrue(Notification.objects.filter(user=member, kind='payment_update').exists())
        # a later attempt that the gateway accepts closes the obligation
        self.client_fake.payment.refund.side_effect = None
        self.assertTrue(PaymentService.refund(payment.payment_id))
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refunded')
        self.assertTrue(PaymentService.refund(payment.payment_id))   # nothing is refunded twice
        self.assertEqual(self.client_fake.payment.refund.call_count, 2)

    def test_a_refunded_payment_is_never_settled_again(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.VERIFIED)   # eligible again, too late for this payment
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.UNAPPLIED)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(self.client_fake.payment.refund.call_count, 1)
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_a_refund_reply_without_an_id_is_not_treated_as_success(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        self.client_fake.payment.refund.return_value = {}
        PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID)
        self.assertEqual(Payment.objects.get().status, 'refund_owed')

    def test_a_member_who_became_active_another_way_is_refunded(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        User.objects.filter(pk=member.pk).update(membership_level='active')
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_a_suspended_member_is_refunded_not_activated(self) -> None:
        member = self.make_member()
        payment = self.started(member)
        User.objects.filter(pk=member.pk).update(is_active=False)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.assertEqual(self.level(member), 'general')

    def test_a_payment_can_never_grant_permanent(self) -> None:
        member = self.make_member(level='permanent')
        payment = Payment.objects.create(user=member, purpose='activation', amount=100)
        PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID)
        self.assertEqual(self.level(member), 'permanent')
        general = self.make_member()
        self.started(general)
        self.verify(general)
        self.assertEqual(self.level(general), 'active')   # and never above Active

    def test_a_training_payment_without_a_settled_activation_payment_is_returned(self) -> None:
        member = self.make_member(level='active')
        payment = Payment.objects.create(user=member, purpose=PaymentPurpose.TRAINING, amount=5000)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.assertEqual(self.level(member), 'active')

    def test_the_database_allows_one_paid_payment_per_member_and_purpose(self) -> None:
        member = self.make_member()
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid')
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.create(user=member, purpose='activation', amount=100, status='paid')
        Payment.objects.create(user=member, purpose='activation', amount=100, status='failed')   # other states may repeat
        Payment.objects.create(user=member, purpose='training', amount=5000, status='paid')     # another purpose is separate

    def test_the_one_paid_per_member_rule_is_declared_on_the_model(self) -> None:
        # Tests build the schema from migrations, so also pin the declaration itself.
        constraint = Payment._meta.constraints[0]
        self.assertEqual((constraint.name, tuple(constraint.fields), str(constraint.condition)),
                         ('one_paid_payment_per_user_and_purpose', ('user', 'purpose'), "(AND: ('status', 'paid'))"))

    def test_grandfathered_active_members_stay_active_with_no_payment(self) -> None:
        member = self.make_member(level='active', referrals=0)
        self.assertEqual(self.as_user(member).get('/membership/progress/get/').json()['data']['membershipLevel'], 'active')
        self.assertEqual(self.level(member), 'active')
        self.assertFalse(Payment.objects.exists())


class WebhookTests(PaymentBase):
    def test_a_signed_capture_activates_the_member(self) -> None:
        member = self.make_member()
        self.started(member)
        response = self.send_webhook(self.webhook_body())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.level(member), 'active')
        self.assertEqual(Payment.objects.get().status, 'paid')

    def test_repeated_and_reordered_events_are_harmless(self) -> None:
        member = self.make_member()
        self.started(member)
        for _ in range(3):
            self.assertEqual(self.send_webhook(self.webhook_body()).status_code, 200)
        self.verify(member)   # the app's verify arriving after the webhook
        self.assertEqual(Notification.objects.filter(kind='level_changed').count(), 1)
        self.assertEqual(Payment.objects.filter(status='paid').count(), 1)

    def test_no_secret_configured_refuses_everything(self) -> None:
        member = self.make_member()
        self.started(member)
        with mock.patch.object(Configurations, 'razorpay_webhook_secret', ''):
            response = self.send_webhook(self.webhook_body(), secret='')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.level(member), 'general')

    def test_bad_or_missing_signature_is_refused(self) -> None:
        member = self.make_member()
        self.started(member)
        body = self.webhook_body()
        self.assertEqual(self.send_webhook(body, secret='wrong').status_code, 400)
        self.assertEqual(self.send_webhook(body, signature='').status_code, 400)
        self.assertEqual(self.send_webhook(body, signature='not-hex').status_code, 400)
        tampered = self.send_webhook(body.replace(b'10000', b'1'), signature=hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest())
        self.assertEqual(tampered.status_code, 400)
        self.assertEqual(self.level(member), 'general')

    def test_the_webhook_needs_no_login_and_ignores_a_garbage_token(self) -> None:
        member = self.make_member()
        self.started(member)
        body = self.webhook_body()
        signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
        response = APIClient().post(
            '/payments/webhook/razorpay/', data=body, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=signature, HTTP_AUTHORIZATION='Bearer garbage.token.value',
        )
        self.assertEqual(response.status_code, 200)

    def test_unknown_order_and_odd_bodies_are_acknowledged_without_effect(self) -> None:
        member = self.make_member()
        self.started(member)
        self.assertEqual(self.send_webhook(self.webhook_body(order_id='order_UNKNOWN')).status_code, 200)
        self.assertEqual(self.send_webhook(b'[1, 2]').status_code, 200)
        self.assertEqual(self.send_webhook(b'not json').status_code, 200)
        self.assertEqual(self.send_webhook(json.dumps({'event': 'order.paid'}).encode()).status_code, 200)
        self.assertEqual(self.send_webhook(self.webhook_body(status='failed')).status_code, 200)
        self.assertEqual(self.level(member), 'general')

    def test_a_wrong_amount_is_ignored(self) -> None:
        member = self.make_member()
        self.started(member)
        self.assertEqual(self.send_webhook(self.webhook_body(amount=100)).status_code, 200)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(Payment.objects.get().status, 'pending')

    def test_an_ineligible_member_is_refunded_by_the_webhook_too(self) -> None:
        member = self.make_member()
        self.started(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        self.assertEqual(self.send_webhook(self.webhook_body()).status_code, 200)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_our_own_failure_answers_500_so_the_gateway_retries(self) -> None:
        member = self.make_member()
        self.started(member)
        with mock.patch.object(PaymentService, 'settle', side_effect=RuntimeError('db down')):
            response = self.send_webhook(self.webhook_body())
        self.assertEqual(response.status_code, 500)
        self.assertNotIn('db down', response.content.decode())


class HistoryTests(PaymentBase):
    def seed(self, member: User) -> None:
        for status, purpose, amount in (('paid', 'activation', 100), ('failed', 'activation', 100), ('refunded', 'activation', 100), ('refund_owed', 'training', 5000)):
            Payment.objects.create(
                user=member, purpose=purpose, amount=amount, status=status, failure_reason='RAW gateway text',
                gateway_order_id=f'order_{status}', gateway_payment_id=f'pay_{status}', gateway_refund_id='rfnd_secret' if status == 'refunded' else None,
                paid_date_time=timezone.now() if status == 'paid' else None,
            )

    def test_a_member_sees_only_their_own_payments_in_every_state(self) -> None:
        mine, other = self.make_member(), self.make_member()
        self.seed(mine)
        Payment.objects.create(user=other, purpose='activation', amount=100)
        response = self.as_user(mine).get('/payments/get_all/')
        rows = response.json()['data']['data']
        self.assertEqual(sorted(r['status'] for r in rows), ['failed', 'paid', 'refund_owed', 'refunded'])
        by_status = {r['status']: r for r in rows}
        self.assertEqual((by_status['refunded']['refundStatus'], by_status['refund_owed']['refundStatus'], by_status['paid']['refundStatus']), ('refunded', 'owed', 'none'))
        self.assertEqual(by_status['paid']['amount'], '100.00')
        self.assertIsNotNone(by_status['paid']['paidDateTime'])
        self.assertTrue(all(r['statusMessage'] for r in rows))
        text = response.content.decode()
        for forbidden in ('RAW gateway text', 'order_', 'pay_', 'rfnd_secret', 'failure'):
            self.assertNotIn(forbidden, text)

    def test_filters_sort_dates_and_paging(self) -> None:
        member = self.make_member()
        self.seed(member)
        client = self.as_user(member)
        rows = client.get('/payments/get_all/?filter_key=purpose&filter_value=training').json()['data']['data']
        self.assertEqual([r['status'] for r in rows], ['refund_owed'])
        rows = client.get('/payments/get_all/?filter_key=status&filter_value=failed').json()['data']['data']
        self.assertEqual(len(rows), 1)
        rows = client.get('/payments/get_all/?sort_by=amount&sort_order=desc').json()['data']['data']
        self.assertEqual(rows[0]['amount'], '5000.00')
        page = client.get('/payments/get_all/?limit=2&page_num=2').json()['data']
        self.assertEqual((len(page['data']), page['presentPage'], page['totalPage']), (2, 2, 2))
        today = timezone.localdate().strftime('%d-%m-%y')
        self.assertEqual(len(client.get(f'/payments/get_all/?from_date={today}&to_date={today}').json()['data']['data']), 4)
        tomorrow = (timezone.localdate() + timedelta(days=1)).strftime('%d-%m-%y')
        self.assertEqual(len(client.get(f'/payments/get_all/?from_date={tomorrow}').json()['data']['data']), 0)

    def test_internal_columns_cannot_be_filtered_or_sorted(self) -> None:
        member = self.make_member()
        self.seed(member)
        client = self.as_user(member)
        for query in ('filter_key=failureReason&filter_value=x', 'filter_key=gatewayOrderId&filter_value=order_paid',
                      'filter_key=user&filter_value=1', 'sort_by=gatewayPaymentId', 'sort_by=failureReason', 'filter_key=status'):
            self.assertEqual(client.get(f'/payments/get_all/?{query}').status_code, 400, query)

    def test_get_one_is_own_only_and_404_for_others_or_missing(self) -> None:
        mine, other = self.make_member(), self.make_member()
        theirs = Payment.objects.create(user=other, purpose='activation', amount=100)
        own = Payment.objects.create(user=mine, purpose='activation', amount=100)
        client = self.as_user(mine)
        self.assertEqual(client.get(f'/payments/get/?payment_id={own.payment_id}').status_code, 200)
        self.assertEqual(client.get(f'/payments/get/?payment_id={theirs.payment_id}').status_code, 404)
        self.assertEqual(client.get('/payments/get/?payment_id=999999').status_code, 404)
        self.assertEqual(client.get('/payments/get/').status_code, 400)

    def test_login_and_member_role_required(self) -> None:
        for url in ('/payments/get_all/', '/payments/get/?payment_id=1'):
            self.assertEqual(APIClient().get(url).status_code, 401)
        admin = User.objects.create_user(full_name='Ad Min', password=PASSWORD, email='ad@example.com', role='admin', email_verified=True)
        self.assertEqual(self.as_user(admin).get('/payments/get_all/').status_code, 403)

    def test_a_pending_and_a_paid_activation_have_plain_wording(self) -> None:
        member = self.make_member()
        self.started(member)
        self.verify(member)
        row = self.as_user(member).get('/payments/get_all/').json()['data']['data'][0]
        self.assertIn('Active', row['statusMessage'])


class PaymentAdminTests(PaymentBase):
    def setUp(self) -> None:
        super().setUp()
        self.superuser = User.objects.create_superuser(full_name='Super User', password=PASSWORD, email='su@example.com')
        self.client.force_login(self.superuser)
        member = self.make_member()
        self.payment = Payment.objects.create(user=member, purpose='activation', amount=100, status='refund_owed')

    def test_the_list_and_detail_can_be_viewed(self) -> None:
        self.assertEqual(self.client.get(reverse('admin:payments_payment_changelist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin:payments_payment_change', args=[self.payment.pk])).status_code, 200)

    def test_nothing_can_be_added_edited_or_deleted_and_there_is_no_mark_paid_action(self) -> None:
        self.assertEqual(self.client.get(reverse('admin:payments_payment_add')).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin:payments_payment_change', args=[self.payment.pk]), {'status': 'paid', 'amount': '1'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin:payments_payment_delete', args=[self.payment.pk]), {'post': 'yes'}).status_code, 403)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, str(self.payment.amount)), ('refund_owed', '100.00'))
        response = self.client.post(reverse('admin:payments_payment_changelist'), {'action': 'delete_selected', '_selected_action': [self.payment.pk]})
        self.assertTrue(Payment.objects.filter(pk=self.payment.pk).exists(), response.status_code)

    def test_plain_staff_without_the_permission_cannot_see_payments(self) -> None:
        staff = User.objects.create_user(full_name='Sta Ff', password=PASSWORD, email='st@example.com', role='admin', email_verified=True, is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse('admin:payments_payment_changelist')).status_code, 403)

    def test_only_the_payment_viewers_group_gets_in_and_sees_the_refund_card(self) -> None:
        from django.contrib.auth.models import Group
        from django.core.management import call_command
        from io import StringIO
        call_command('setup_admin_groups', stdout=StringIO())
        viewer = User.objects.create_user(full_name='Pay Viewer', password=PASSWORD, email='pv@example.com', role='admin', email_verified=True, is_staff=True)
        viewer.groups.add(Group.objects.get(name='Payment Viewers'))
        support = User.objects.create_user(full_name='Sup Port', password=PASSWORD, email='sp@example.com', role='admin', email_verified=True, is_staff=True)
        support.groups.add(Group.objects.get(name='Support Handlers'))
        self.client.force_login(support)
        self.assertEqual(self.client.get(reverse('admin:payments_payment_changelist')).status_code, 403)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('admin:payments_payment_changelist')).status_code, 200)
        self.assertEqual(self.client.post(reverse('admin:payments_payment_change', args=[self.payment.pk]), {'status': 'paid'}).status_code, 403)
