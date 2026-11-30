import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from gmp.config import Configurations
from gmp_apps.authentication.models import User
from gmp_apps.membership.models.referral import Referral, ReferralStatus
from gmp_apps.notifications.models import Notification
from gmp_apps.payments import service
from gmp_apps.payments import tasks
from gmp_apps.payments import tests as base
from gmp_apps.payments.models import Payment
from gmp_apps.payments.service import PaymentService

ORDER_ID, GATEWAY_PAYMENT_ID = base.ORDER_ID, base.GATEWAY_PAYMENT_ID


class SafetyBase(base.PaymentBase):
    def setUp(self) -> None:
        super().setUp()
        self.client_fake.order.payments.return_value = {'items': [
            {'id': GATEWAY_PAYMENT_ID, 'status': 'captured', 'order_id': ORDER_ID, 'amount': 10000},
        ]}

    def owed(self, member: User | None = None, attempts: int = 1, last_ago: timedelta | None = timedelta(hours=10), **extra) -> Payment:
        member = member or self.make_member()
        payment = Payment.objects.create(
            user=member, purpose='activation', amount=100, status='refund_owed', gateway_order_id=f'order_o{Payment.objects.count()}',
            gateway_payment_id=GATEWAY_PAYMENT_ID, refund_requested_date_time=timezone.now(), refund_attempts=attempts,
            refund_last_attempt_date_time=timezone.now() - last_ago if last_ago else None, **extra,
        )
        return payment

    def pending(self, member: User | None = None, age: timedelta = timedelta(minutes=30), status: str = 'pending', order_id: str = ORDER_ID) -> Payment:
        member = member or self.make_member()
        payment = Payment.objects.create(user=member, purpose='activation', amount=100, status=status, gateway_order_id=order_id)
        Payment.objects.filter(pk=payment.pk).update(created_date_time=timezone.now() - age)
        return payment

    def admin_with_payment_access(self, email: str = 'pa@example.com') -> User:
        call_command('setup_admin_groups', stdout=StringIO())
        admin = User.objects.create_user(full_name='Pay Admin', password=base.PASSWORD, email=email, role='admin', email_verified=True, is_staff=True)
        admin.groups.add(Group.objects.get(name='Payment Viewers'))
        return admin


class RefundRetryTests(SafetyBase):
    def test_an_owed_refund_is_retried_once_its_wait_is_over(self) -> None:
        payment = self.owed(attempts=1, last_ago=timedelta(hours=1))
        outcome = PaymentService.retry_owed_refunds()
        self.assertEqual(outcome['refunded'], 1)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id), ('refunded', 'rfnd_TEST1'))
        self.assertTrue(Notification.objects.filter(user=payment.user, title='Refund initiated').exists())

    def test_the_wait_doubles_with_every_attempt(self) -> None:
        # base 60 s: after 3 attempts the wait is 480 s
        early = self.owed(attempts=3, last_ago=timedelta(seconds=300))
        late = self.owed(attempts=3, last_ago=timedelta(seconds=600))
        outcome = PaymentService.retry_owed_refunds()
        self.assertEqual((outcome['waiting'], outcome['refunded']), (1, 1))
        early.refresh_from_db()
        late.refresh_from_db()
        self.assertEqual((early.status, late.status), ('refund_owed', 'refunded'))

    def test_the_wait_is_capped(self) -> None:
        # with a high attempt limit, 60 s * 2**10 would be 17 hours; the cap is 6 hours
        with mock.patch.object(Configurations, 'payment_refund_max_attempts', 50):
            payment = self.owed(attempts=10, last_ago=timedelta(hours=7))
            self.assertEqual(PaymentService.retry_owed_refunds()['refunded'], 1)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refunded')

    def test_a_refund_that_keeps_failing_stays_owed_and_never_looks_refunded(self) -> None:
        payment = self.owed(attempts=1, last_ago=timedelta(hours=10))
        self.client_fake.payment.refund.side_effect = Exception('gateway down')
        outcome = PaymentService.retry_owed_refunds()
        self.assertEqual(outcome['pending'], 1)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id, payment.refund_attempts), ('refund_owed', None, 2))

    def test_after_the_cap_it_stops_and_alerts_each_payment_admin_once(self) -> None:
        payment = self.owed(attempts=Configurations.payment_refund_max_attempts)
        admin = self.admin_with_payment_access()
        outsider = User.objects.create_user(full_name='No Access', password=base.PASSWORD, email='na@example.com', role='admin', email_verified=True, is_staff=True)
        for _ in range(3):
            outcome = PaymentService.retry_owed_refunds()
        self.assertEqual(outcome['escalated'], 1)
        self.client_fake.payment.refund.assert_not_called()
        alerts = Notification.objects.filter(title='Payment refund needs manual attention')
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual((alert.user_id, alert.reference_id), (admin.user_id, payment.payment_id))
        self.assertFalse(Notification.objects.filter(user=outsider).exists())
        self.assertFalse(Notification.objects.filter(user=payment.user, title='Payment refund needs manual attention').exists())
        for private in (payment.user.full_name, payment.user.email):
            self.assertNotIn(private, alert.message)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refund_owed')

    def test_force_ignores_the_cap_and_the_wait_and_the_command_reports(self) -> None:
        self.owed(attempts=Configurations.payment_refund_max_attempts, last_ago=timedelta(seconds=1))
        out = StringIO()
        call_command('retry_payment_refunds', '--force', stdout=out)
        self.assertIn('Refunded: 1', out.getvalue())
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_two_workers_cannot_refund_the_same_payment(self) -> None:
        payment = self.owed(attempts=1, last_ago=timedelta(hours=1))
        stale = Payment.objects.get(pk=payment.pk)
        Payment.objects.filter(pk=payment.pk).update(refund_attempts=2)   # the other worker claimed it first
        with mock.patch.object(Payment.objects, 'get', return_value=stale):
            self.assertFalse(PaymentService.refund(payment.payment_id))
        self.client_fake.payment.refund.assert_not_called()

    def test_only_owed_payments_can_be_refunded(self) -> None:
        member = self.make_member()
        paid = Payment.objects.create(user=member, purpose='activation', amount=100, status='paid', gateway_payment_id=GATEWAY_PAYMENT_ID)
        self.assertFalse(PaymentService.refund(paid.payment_id))
        self.client_fake.payment.refund.assert_not_called()
        paid.refresh_from_db()
        self.assertEqual(paid.status, 'paid')

    def test_the_webhook_and_our_own_call_cannot_both_close_a_refund(self) -> None:
        payment = self.owed()
        self.assertTrue(PaymentService._close_refund(payment, 'rfnd_A'))
        self.assertFalse(PaymentService._close_refund(payment, 'rfnd_B'))
        payment.refresh_from_db()
        self.assertEqual(payment.gateway_refund_id, 'rfnd_A')
        self.assertEqual(Notification.objects.filter(title='Refund initiated').count(), 1)

    def test_a_closed_refund_is_not_closed_twice(self) -> None:
        payment = self.owed()
        self.assertTrue(PaymentService.refund(payment.payment_id))
        self.assertTrue(PaymentService.refund(payment.payment_id))
        self.assertEqual(self.client_fake.payment.refund.call_count, 1)
        self.assertEqual(Notification.objects.filter(title='Refund initiated').count(), 1)


class RefundWebhookTests(SafetyBase):
    def event(self, name: str, payment: Payment, refund_id: str = 'rfnd_W1', amount: int = 10000, gateway_payment_id: str = GATEWAY_PAYMENT_ID,
              notes: dict | None = None) -> bytes:
        notes = {'payment_id': str(payment.payment_id)} if notes is None else notes
        return json.dumps({'event': name, 'payload': {'refund': {'entity': {
            'id': refund_id, 'payment_id': gateway_payment_id, 'amount': amount, 'notes': notes,
        }}}}).encode()

    def test_refund_processed_closes_a_refund_whose_reply_was_lost(self) -> None:
        payment = self.owed()
        for _ in range(2):
            self.assertEqual(self.send_webhook(self.event('refund.processed', payment)).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id), ('refunded', 'rfnd_W1'))
        self.assertEqual(Notification.objects.filter(user=payment.user, title='Refund initiated').count(), 1)

    def test_refunds_that_are_not_ours_or_do_not_match_change_nothing(self) -> None:
        payment = self.owed()
        for body in (
            self.event('refund.processed', payment, notes={}),                       # a refund made by hand on the dashboard
            self.event('refund.processed', payment, gateway_payment_id='pay_OTHER'),  # another gateway payment
            self.event('refund.processed', payment, amount=500),                       # another amount
            self.event('refund.processed', payment, notes={'payment_id': '999999'}),   # unknown payment
            self.event('refund.processed', payment, notes={'payment_id': 'abc'}),
            self.event('refund.processed', payment, refund_id=''),
        ):
            self.assertEqual(self.send_webhook(body).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id), ('refund_owed', None))

    def test_a_paid_payment_is_never_touched_by_a_refund_event(self) -> None:
        paid = Payment.objects.create(user=self.make_member(), purpose='activation', amount=100, status='paid', gateway_payment_id=GATEWAY_PAYMENT_ID)
        self.send_webhook(self.event('refund.processed', paid))
        paid.refresh_from_db()
        self.assertEqual(paid.status, 'paid')

    def test_refund_events_need_a_valid_signature(self) -> None:
        payment = self.owed()
        self.assertEqual(self.send_webhook(self.event('refund.processed', payment), secret='wrong').status_code, 400)
        self.assertEqual(Payment.objects.get().status, 'refund_owed')

    def test_a_refund_the_gateway_later_rejects_goes_back_to_the_queue(self) -> None:
        payment = self.owed(attempts=1)
        PaymentService.refund(payment.payment_id)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refunded')
        self.send_webhook(self.event('refund.failed', payment, refund_id='rfnd_other'))   # a different refund: ignored
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'refunded')
        self.send_webhook(self.event('refund.failed', payment, refund_id='rfnd_TEST1'))
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_refund_id, payment.refund_attempts), ('refund_owed', None, 2))
        self.assertEqual(PaymentService.retry_owed_refunds(force=True)['refunded'], 1)

    def test_refund_failed_never_touches_a_payment_that_is_still_owed(self) -> None:
        payment = self.owed()
        self.send_webhook(self.event('refund.failed', payment, refund_id='rfnd_W1'))
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.refund_attempts), ('refund_owed', 1))


class ReconcileTests(SafetyBase):
    def test_a_paid_but_unverified_order_is_settled(self) -> None:
        member = self.make_member()
        payment = self.pending(member)
        self.assertEqual(PaymentService.reconcile_pending(), 1)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.gateway_payment_id), ('paid', GATEWAY_PAYMENT_ID))
        self.assertEqual(self.level(member), 'active')
        self.assertEqual(PaymentService.reconcile_pending(), 0)   # a second run finds nothing to do
        self.assertEqual(Notification.objects.filter(kind='level_changed').count(), 1)

    def test_an_abandoned_attempt_that_was_paid_late_is_settled_too(self) -> None:
        member = self.make_member()
        self.pending(member, status='failed')
        self.assertEqual(PaymentService.reconcile_pending(), 1)
        self.assertEqual(self.level(member), 'active')

    def test_orders_outside_the_age_window_are_left_alone(self) -> None:
        self.pending(age=timedelta(minutes=1))
        self.pending(age=timedelta(hours=60), order_id='order_OLD')
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.client_fake.order.fetch.assert_not_called()

    def test_an_order_nobody_paid_stays_pending(self) -> None:
        payment = self.pending()
        self.client_fake.order.fetch.return_value = {'amount': 10000, 'amount_paid': 0, 'status': 'created'}
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'pending')

    def test_the_gateway_must_agree_on_amount_and_order(self) -> None:
        member = self.make_member()
        self.pending(member)
        self.client_fake.order.fetch.return_value = {'amount': 100, 'amount_paid': 100, 'status': 'paid'}
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.client_fake.order.fetch.return_value = {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}
        self.client_fake.order.payments.return_value = {'items': [
            {'id': 'pay_X', 'status': 'captured', 'order_id': 'order_OTHER', 'amount': 10000},
            {'id': 'pay_Y', 'status': 'authorized', 'order_id': ORDER_ID, 'amount': 10000},
            {'id': 'pay_Z', 'status': 'captured', 'order_id': ORDER_ID, 'amount': 5},
        ]}
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.assertEqual(self.level(member), 'general')

    def test_a_gateway_error_on_one_order_does_not_stop_the_others(self) -> None:
        first, second = self.make_member(), self.make_member()
        self.pending(first)
        other = Payment.objects.create(user=second, purpose='activation', amount=100, status='pending', gateway_order_id='order_TWO')
        Payment.objects.filter(pk=other.pk).update(created_date_time=timezone.now() - timedelta(minutes=30))
        calls = []

        def fetch(order_id):
            calls.append(order_id)
            if order_id == ORDER_ID:
                raise Exception('gateway down')
            return {'amount': 10000, 'amount_paid': 10000, 'status': 'paid'}
        self.client_fake.order.fetch.side_effect = fetch
        self.client_fake.order.payments.side_effect = lambda order_id: {'items': [{'id': 'pay_TWO', 'status': 'captured', 'order_id': order_id, 'amount': 10000}]}
        self.assertEqual(PaymentService.reconcile_pending(), 1)
        self.assertEqual(sorted(calls), sorted(['order_TWO', ORDER_ID]))
        self.assertEqual((self.level(first), self.level(second)), ('general', 'active'))

    def test_a_capture_for_a_member_no_longer_eligible_is_refunded_not_applied(self) -> None:
        member = self.make_member()
        self.pending(member)
        Referral.objects.filter(referrer=member).update(status=ReferralStatus.REJECTED)
        self.assertEqual(PaymentService.reconcile_pending(), 1)
        self.assertEqual(self.level(member), 'general')
        self.assertEqual(Payment.objects.get().status, 'refunded')

    def test_payments_already_owed_or_refunded_are_not_reconciled(self) -> None:
        self.owed()
        self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.client_fake.order.fetch.assert_not_called()

    def test_nothing_runs_without_keys(self) -> None:
        self.pending()
        with mock.patch.object(Configurations, 'razorpay_key_id', ''):
            self.assertEqual(PaymentService.reconcile_pending(), 0)
        self.client_fake.order.fetch.assert_not_called()


class TaskAndAdminTests(SafetyBase):
    def test_tasks_are_registered_and_scheduled(self) -> None:
        from django.conf import settings
        from gmp.celery import app
        app.loader.import_default_modules()
        for name in ('gmp_apps.payments.tasks.retry_owed_refunds', 'gmp_apps.payments.tasks.reconcile_pending_payments'):
            self.assertIn(name, app.tasks)
            self.assertIn(name, {entry['task'] for entry in settings.CELERY_BEAT_SCHEDULE.values()})

    def test_the_tasks_run_the_service(self) -> None:
        self.owed(last_ago=timedelta(hours=2))
        self.pending()
        self.assertEqual(tasks.retry_owed_refunds()['refunded'], 1)
        self.assertEqual(tasks.reconcile_pending_payments(), 1)

    def test_the_admin_list_shows_owed_refunds_and_those_given_up_on(self) -> None:
        owed = self.owed(attempts=2)
        stuck = self.owed(attempts=Configurations.payment_refund_max_attempts)
        done = Payment.objects.create(user=self.make_member(), purpose='activation', amount=100, status='paid')
        admin = self.admin_with_payment_access()
        self.client.force_login(admin)
        url = reverse('admin:payments_payment_changelist')

        def ids(query: str) -> set[int]:
            response = self.client.get(url + query)
            self.assertEqual(response.status_code, 200)
            return {obj.pk for obj in response.context['cl'].result_list}
        self.assertEqual(ids('?refund=owed'), {owed.pk, stuck.pk})
        self.assertEqual(ids('?refund=stuck'), {stuck.pk})
        self.assertIn(done.pk, ids(''))
        self.assertIn('refund_attempts', self.client.get(url).context['cl'].list_display)
