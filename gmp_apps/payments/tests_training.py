import json
from datetime import timedelta
from unittest import mock

from django.utils import timezone
from rest_framework.test import APIClient

from gmp.config import Configurations
from gmp_apps.authentication.models import User
from gmp_apps.notifications.models import Notification
from gmp_apps.payments import service
from gmp_apps.payments import tests as base
from gmp_apps.payments.models import Payment
from gmp_apps.payments.service import PaymentService

ORDER_ID, GATEWAY_PAYMENT_ID = base.ORDER_ID, base.GATEWAY_PAYMENT_ID
PAISE = 500000


class TrainingBase(base.PaymentBase):
    def setUp(self) -> None:
        super().setUp()
        self.client_fake.order.fetch.return_value = {'amount': PAISE, 'amount_paid': PAISE, 'status': 'paid'}
        self.client_fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'captured', 'currency': 'INR', 'amount': PAISE}
        self.client_fake.order.payments.return_value = {'items': [{'id': GATEWAY_PAYMENT_ID, 'status': 'captured', 'order_id': ORDER_ID, 'amount': PAISE}]}

    def paid_member(self, level: str = 'active') -> User:
        """An Active member whose Rs 100 activation payment has settled."""
        member = self.make_member(level=level, referrals=0)
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid', paid_date_time=timezone.now())
        return member

    def initiate_training(self, user: User):
        return self.as_user(user).post('/payments/training/initiate/', {}, format='json')

    def started_training(self, user: User) -> Payment:
        self.assertEqual(self.initiate_training(user).status_code, 201)
        return Payment.objects.get(user=user, purpose='training')

    def progress(self, user: User) -> dict:
        return self.as_user(user).get('/membership/progress/get/').json()['data']


class TrainingCardTests(TrainingBase):
    def card(self, user: User) -> dict:
        return self.as_user(user).get('/payments/training/get/').json()['data']

    def test_each_state_of_the_card(self) -> None:
        general = self.card(self.make_member())
        self.assertEqual((general['amount'], general['canPay'], general['trainingUnlocked']), ('5000.00', False, False))
        self.assertIn('Active membership first', general['message'])
        grandfathered = self.card(self.make_member(level='active', referrals=0))
        self.assertEqual((grandfathered['activationPaid'], grandfathered['canPay']), (False, False))
        self.assertIn('Rs 100', grandfathered['message'])
        ready = self.card(self.paid_member())
        self.assertEqual((ready['activationPaid'], ready['canPay'], ready['trainingUnlocked']), (True, True, False))
        member = self.paid_member()
        Payment.objects.create(user=member, purpose='training', amount=5000, status='paid')
        unlocked = self.card(member)
        self.assertEqual((unlocked['trainingUnlocked'], unlocked['canPay']), (True, False))

    def test_login_and_member_role_required(self) -> None:
        self.assertEqual(APIClient().get('/payments/training/get/').status_code, 401)
        admin = User.objects.create_user(full_name='Ad Min', password=base.PASSWORD, email='ad@example.com', role='admin', email_verified=True)
        self.assertEqual(self.as_user(admin).get('/payments/training/get/').status_code, 403)


class TrainingInitiateTests(TrainingBase):
    def test_an_active_member_with_a_settled_activation_gets_an_order_for_the_server_amount(self) -> None:
        member = self.paid_member()
        response = self.as_user(member).post('/payments/training/initiate/', {'amount': 1}, format='json')
        self.assertEqual(response.status_code, 201, response.json())
        data = response.json()['data']
        self.assertEqual((data['amount'], data['purpose'], data['currency']), (PAISE, 'training', 'INR'))
        call = self.client_fake.order.create.call_args.kwargs['data']
        self.assertEqual(call['amount'], PAISE)
        self.assertTrue(call['receipt'].startswith('training_'))
        self.assertLessEqual(len(call['receipt']), 40)
        self.assertEqual(call['notes']['purpose'], 'training')
        payment = Payment.objects.get(purpose='training')
        self.assertEqual((payment.user_id, str(payment.amount), payment.status), (member.user_id, '5000.00', 'pending'))

    def test_the_amount_follows_the_server_configuration(self) -> None:
        member = self.paid_member()
        with mock.patch.object(Configurations, 'training_amount_rupees', 7500):
            self.initiate_training(member)
        self.assertEqual(self.client_fake.order.create.call_args.kwargs['data']['amount'], 750000)

    def test_a_repeat_returns_the_same_open_order(self) -> None:
        member = self.paid_member()
        self.initiate_training(member)
        again = self.initiate_training(member)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Payment.objects.filter(purpose='training').count(), 1)
        self.assertEqual(self.client_fake.order.create.call_count, 1)

    def test_an_abandoned_attempt_is_closed_and_a_new_one_starts(self) -> None:
        member = self.paid_member()
        old = self.started_training(member)
        Payment.objects.filter(pk=old.pk).update(created_date_time=timezone.now() - timedelta(minutes=45))
        self.client_fake.order.create.return_value = {'id': 'order_TEST2'}
        self.assertEqual(self.initiate_training(member).status_code, 201)
        old.refresh_from_db()
        self.assertEqual(old.status, 'failed')

    def test_who_may_not_pay(self) -> None:
        general = self.make_member()
        grandfathered = self.make_member(level='active', referrals=0)       # Active, never paid the Rs 100
        permanent_unpaid = self.make_member(level='permanent', referrals=0)
        trained = self.paid_member()
        Payment.objects.create(user=trained, purpose='training', amount=5000, status='paid')
        for member in (general, grandfathered, permanent_unpaid, trained):
            response = self.initiate_training(member)
            self.assertEqual(response.status_code, 400, member.membership_level)
        self.assertFalse(Payment.objects.filter(purpose='training', status='pending').exists())
        self.client_fake.order.create.assert_not_called()

    def test_a_permanent_member_who_paid_the_activation_may_pay(self) -> None:
        self.assertEqual(self.initiate_training(self.paid_member(level='permanent')).status_code, 201)

    def test_an_activation_attempt_that_never_settled_does_not_count(self) -> None:
        member = self.make_member(level='active', referrals=0)
        Payment.objects.create(user=member, purpose='activation', amount=100, status='failed')
        Payment.objects.create(user=member, purpose='activation', amount=100, status='refunded')
        self.assertEqual(self.initiate_training(member).status_code, 400)

    def test_someone_elses_activation_payment_does_not_help(self) -> None:
        self.paid_member()
        stranger = self.make_member(level='active', referrals=0)
        self.assertEqual(self.initiate_training(stranger).status_code, 400)

    def test_login_role_suspension_and_switch_off(self) -> None:
        self.assertEqual(APIClient().post('/payments/training/initiate/', {}, format='json').status_code, 401)
        admin = User.objects.create_user(full_name='Ad Min', password=base.PASSWORD, email='ad@example.com', role='admin', email_verified=True)
        self.assertEqual(self.initiate_training(admin).status_code, 403)
        suspended = self.paid_member()
        User.objects.filter(pk=suspended.pk).update(is_active=False)
        suspended.refresh_from_db()
        self.assertIn(self.initiate_training(suspended).status_code, (401, 403))
        with mock.patch.object(Configurations, 'razorpay_key_id', ''):
            self.assertEqual(self.initiate_training(self.paid_member()).status_code, 503)

    def test_the_two_purposes_do_not_share_open_orders(self) -> None:
        member = self.paid_member()
        Payment.objects.create(user=member, purpose='activation', amount=100, status='pending', gateway_order_id='order_ACT')
        response = self.initiate_training(member)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['data']['gatewayOrderId'], ORDER_ID)
        self.assertEqual(Payment.objects.get(gateway_order_id='order_ACT').status, 'pending')   # the other purpose is left alone


class TrainingVerifyTests(TrainingBase):
    def test_a_good_payment_unlocks_training_and_changes_no_level(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        self.assertFalse(self.progress(member)['trainingUnlocked'])
        response = self.verify(member)
        self.assertEqual(response.status_code, 200, response.json())
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_payment_id), ('paid', GATEWAY_PAYMENT_ID))
        self.assertEqual(self.level(member), 'active')   # never Permanent
        self.assertTrue(self.progress(member)['trainingUnlocked'])
        self.assertEqual(Notification.objects.filter(user=member, title='Training unlocked').count(), 1)
        self.assertFalse(Notification.objects.filter(user=member, kind='level_changed').exists())
        self.client_fake.payment.refund.assert_not_called()

    def test_the_flag_is_in_progress_profile_and_dashboard_and_is_per_member(self) -> None:
        member, other = self.paid_member(), self.paid_member()
        self.started_training(member)
        self.verify(member)
        self.assertTrue(self.as_user(member).get('/auth/profile/get/').json()['data']['trainingUnlocked'])
        self.assertFalse(self.as_user(other).get('/auth/profile/get/').json()['data']['trainingUnlocked'])
        self.assertFalse(self.progress(other)['trainingUnlocked'])
        sections = {row['key']: row['data'] for row in self.as_user(member).get('/dashboard/get/').json()['data']['sections']}
        self.assertTrue(sections['membership']['trainingUnlocked'])

    def test_verify_repeats_are_harmless(self) -> None:
        member = self.paid_member()
        self.started_training(member)
        self.verify(member)
        self.assertEqual(self.verify(member).status_code, 200)
        self.assertEqual(Payment.objects.filter(purpose='training', status='paid').count(), 1)
        self.assertEqual(Notification.objects.filter(title='Training unlocked').count(), 1)

    def test_amount_and_ownership_are_checked(self) -> None:
        owner, thief = self.paid_member(), self.paid_member()
        self.started_training(owner)
        self.assertEqual(self.verify(thief).status_code, 404)
        self.client_fake.order.fetch.return_value = {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}   # the activation price
        self.assertEqual(self.verify(owner).status_code, 400)
        self.assertFalse(self.progress(owner)['trainingUnlocked'])

    def test_a_bad_signature_changes_nothing(self) -> None:
        import razorpay
        member = self.paid_member()
        self.started_training(member)
        self.client_fake.utility.verify_payment_signature.side_effect = razorpay.errors.SignatureVerificationError('bad')
        self.assertEqual(self.verify(member).status_code, 400)
        self.assertFalse(self.progress(member)['trainingUnlocked'])


class TrainingSettleTests(TrainingBase):
    def refunded_untouched(self, member: User, payment: Payment) -> None:
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refunded')
        self.client_fake.payment.refund.assert_called_once_with(GATEWAY_PAYMENT_ID, {'amount': PAISE, 'notes': {'payment_id': str(payment.payment_id)}})
        self.assertFalse(Payment.is_paid(member.user_id, 'training'))

    def test_a_member_who_is_no_longer_active_is_refunded(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        User.objects.filter(pk=member.pk).update(membership_level='general')
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.refunded_untouched(member, payment)
        self.assertEqual(self.level(member), 'general')

    def test_a_suspended_member_is_refunded(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        User.objects.filter(pk=member.pk).update(is_active=False)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.refunded_untouched(member, payment)

    def test_the_activation_payment_being_undone_before_settle_means_a_refund(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        Payment.objects.filter(user=member, purpose='activation').update(status='refunded')
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.REFUND_OWED)
        self.refunded_untouched(member, payment)

    def test_a_second_capture_for_training_already_paid_is_a_duplicate_and_is_refunded(self) -> None:
        member = self.paid_member()
        first = self.started_training(member)
        PaymentService.settle(first.payment_id, GATEWAY_PAYMENT_ID)
        second = Payment.objects.create(user=member, purpose='training', amount=5000, status='pending', gateway_order_id='order_DUP')
        self.assertEqual(PaymentService.settle(second.payment_id, 'pay_DUP'), service.REFUND_OWED)
        second.refresh_from_db()
        self.assertEqual(second.status, 'refunded')
        self.assertEqual(Payment.objects.filter(user=member, purpose='training', status='paid').count(), 1)
        self.client_fake.payment.refund.assert_called_once_with('pay_DUP', {'amount': PAISE, 'notes': {'payment_id': str(second.payment_id)}})

    def test_settle_is_idempotent(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.APPLIED)
        self.assertEqual(PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID), service.ALREADY_APPLIED)
        self.assertEqual(Notification.objects.filter(title='Training unlocked').count(), 1)

    def test_training_money_is_returned_automatically_only_and_cannot_be_asked_for(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID)
        self.assertFalse(PaymentService.refund(payment.payment_id))   # a paid payment is never refunded by the service
        self.client_fake.payment.refund.assert_not_called()
        for path in ('/payments/refund/', '/payments/training/refund/', '/payments/refund/create/'):
            self.assertEqual(self.as_user(member).post(path, {'payment_id': payment.payment_id}, format='json').status_code, 404)
        self.assertTrue(Payment.is_paid(member.user_id, 'training'))

    def test_training_never_grants_permanent_or_changes_the_level(self) -> None:
        for level in ('active', 'permanent'):
            member = self.paid_member(level=level)
            payment = Payment.objects.create(user=member, purpose='training', amount=5000)
            PaymentService.settle(payment.payment_id, GATEWAY_PAYMENT_ID)
            self.assertEqual(self.level(member), level)


class TrainingRoutesTests(TrainingBase):
    def test_the_webhook_unlocks_training(self) -> None:
        member = self.paid_member()
        self.started_training(member)
        response = self.send_webhook(self.webhook_body(amount=PAISE))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.progress(member)['trainingUnlocked'])

    def test_the_webhook_refunds_when_not_eligible_any_more(self) -> None:
        member = self.paid_member()
        self.started_training(member)
        User.objects.filter(pk=member.pk).update(membership_level='general')
        self.send_webhook(self.webhook_body(amount=PAISE))
        self.assertEqual(Payment.objects.get(purpose='training').status, 'refunded')
        self.assertFalse(self.progress(member)['trainingUnlocked'])

    def test_a_wrong_amount_in_the_webhook_is_ignored(self) -> None:
        member = self.paid_member()
        self.started_training(member)
        self.send_webhook(self.webhook_body(amount=10000))
        self.assertEqual(Payment.objects.get(purpose='training').status, 'pending')

    def test_reconcile_settles_a_paid_training_order(self) -> None:
        member = self.paid_member()
        payment = self.started_training(member)
        Payment.objects.filter(pk=payment.pk).update(created_date_time=timezone.now() - timedelta(minutes=30))
        self.assertEqual(PaymentService.reconcile_pending(), 1)
        self.assertTrue(self.progress(member)['trainingUnlocked'])

    def test_history_lists_both_purposes_and_filters_by_purpose(self) -> None:
        member = self.paid_member()
        self.started_training(member)
        self.verify(member)
        client = self.as_user(member)
        rows = client.get('/payments/get_all/').json()['data']['data']
        self.assertEqual(sorted(r['purpose'] for r in rows), ['activation', 'training'])
        training = client.get('/payments/get_all/?filter_key=purpose&filter_value=training').json()['data']['data']
        self.assertEqual(len(training), 1)
        self.assertEqual((training[0]['amount'], training[0]['status']), ('5000.00', 'paid'))
        self.assertIn('Training', training[0]['statusMessage'])
        text = json.dumps(training)
        for forbidden in (GATEWAY_PAYMENT_ID, ORDER_ID, 'rfnd_', base.KEY_SECRET):
            self.assertNotIn(forbidden, text)
