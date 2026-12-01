import logging
from datetime import timedelta
from typing import Any

import razorpay
from django.db import transaction
from django.utils import timezone

from gmp.config import Configurations
from gmp.constants import Constants
from gmp_apps.authentication.models import User
from gmp_apps.authentication.models.user import MembershipLevel
from gmp_apps.common.exceptions.errors import ServiceUnavailableError
from gmp_apps.membership.models import Referral
from gmp_apps.notifications.models import Notification, NotificationKind
from gmp_apps.payments.gateway import RazorpayGateway
from gmp_apps.payments.models import Payment, PaymentPurpose, PaymentStatus

logger = logging.getLogger(__name__)

APPLIED = 'applied'
ALREADY_APPLIED = 'already_applied'   # a repeat: it was applied earlier, nothing new happened
REFUND_OWED = 'refund_owed'           # captured but not usable: refunded, never kept
UNAPPLIED = 'unapplied'               # already refunded or being refunded: nothing more to do


class PaymentService:
    """Starts and settles payments. `settle` is the single place that applies a capture; the verify endpoint and the
    webhook both end in it, so they are safe in any order and any number of times."""

    # ---------- what a member may pay for ----------

    @staticmethod
    def amount_for(purpose: str) -> int:
        return Configurations.training_amount_rupees if purpose == PaymentPurpose.TRAINING else Configurations.activation_amount_rupees

    @staticmethod
    def activation_amount() -> int:
        return PaymentService.amount_for(PaymentPurpose.ACTIVATION)

    @staticmethod
    def activation_blocker(user: User) -> str | None:
        """Why this member cannot pay the activation fee right now, or None when they can. Used at initiate AND at settle."""
        if not user.is_active:
            return 'account is not active'
        if user.membership_level != MembershipLevel.GENERAL:
            return 'member is already Active or Permanent'
        if not Referral.eligible_to_activate(user):
            return 'the required number of verified referrals is not met'
        return None

    @staticmethod
    def training_blocker(user: User) -> str | None:
        """Why this member cannot pay for training, or None when they can. Used at initiate AND at settle. Strict: the Rs 100
        activation payment must have settled (an Active member who was grandfathered without paying must pay it first).
        Permanent members are Active members of a higher tier, so they may pay once their activation payment settled."""
        if not user.is_active:
            return 'account is not active'
        if user.membership_level not in (MembershipLevel.ACTIVE, MembershipLevel.PERMANENT):
            return 'member is not Active'
        if not Payment.is_paid(user.user_id, PaymentPurpose.ACTIVATION):
            return 'the activation payment has not been made'
        if Payment.is_paid(user.user_id, PaymentPurpose.TRAINING):
            return 'training is already paid'   # a duplicate capture: refunded
        return None

    @staticmethod
    def blocker(user: User, purpose: str) -> str | None:
        if purpose == PaymentPurpose.ACTIVATION:
            return PaymentService.activation_blocker(user)
        if purpose == PaymentPurpose.TRAINING:
            return PaymentService.training_blocker(user)
        return 'this kind of payment is not open'

    @staticmethod
    def activation_status(user: User) -> dict[str, Any]:
        """The activation card: price, eligibility and whether it is paid."""
        paid = Payment.is_paid(user.user_id, PaymentPurpose.ACTIVATION)
        verified = Referral.verified_count(user.user_id)
        required = Configurations.active_referrals_required
        already_active = user.membership_level != MembershipLevel.GENERAL
        eligible = PaymentService.activation_blocker(user) is None
        if paid and not already_active:
            message = 'Your activation payment was received, but your membership is not Active. Please contact support.'
        elif eligible:
            message = 'You are eligible. Pay the one-time activation fee to become an Active member.'
        elif already_active:
            message = 'You are already an Active member.' if paid or user.membership_level == MembershipLevel.ACTIVE else 'You already hold a higher membership level.'
        else:
            message = f'You need {max(required - verified, 0)} more verified referral(s) to be eligible.'
        return {
            'amount': f'{PaymentService.activation_amount():.2f}',
            'currency': Configurations.razorpay_currency,
            'verifiedReferrals': verified,
            'requiredReferrals': required,
            'eligibleToActivate': eligible,
            'paid': paid,
            'alreadyActive': already_active,
            'canPay': eligible and not paid,
            'message': message,
        }

    @staticmethod
    def training_status(user: User) -> dict[str, Any]:
        """The training card: price, whether the member may pay, and whether training is unlocked."""
        unlocked = Payment.is_paid(user.user_id, PaymentPurpose.TRAINING)
        activation_paid = Payment.is_paid(user.user_id, PaymentPurpose.ACTIVATION)
        can_pay = PaymentService.training_blocker(user) is None
        if unlocked:
            message = 'Training is unlocked.'
        elif can_pay:
            message = 'Pay the one-time training fee to unlock training.'
        elif user.membership_level == MembershipLevel.GENERAL:
            message = 'Training needs an Active membership first.'
        elif not activation_paid:
            message = 'Pay the Rs 100 activation fee first, then you can pay for training.'
        else:
            message = 'Training payment is not available for this account.'
        return {
            'amount': f'{PaymentService.amount_for(PaymentPurpose.TRAINING):.2f}',
            'currency': Configurations.razorpay_currency,
            'activationPaid': activation_paid,
            'trainingUnlocked': unlocked,
            'canPay': can_pay,
            'message': message,
        }

    # ---------- initiate ----------

    @staticmethod
    def _order_response(payment: Payment) -> dict[str, Any]:
        return {
            'paymentId': payment.payment_id,
            'gatewayOrderId': payment.gateway_order_id,
            'razorpayKeyId': Configurations.razorpay_key_id,   # the public key id Checkout needs, never the secret
            'amount': payment.amount_paise,                     # paise, as Razorpay Checkout expects
            'currency': payment.currency,
            'purpose': payment.purpose,
        }

    @staticmethod
    def initiate_activation(user_id: int) -> tuple[dict[str, Any], bool]:
        return PaymentService.initiate(user_id, PaymentPurpose.ACTIVATION)

    @staticmethod
    def initiate_training(user_id: int) -> tuple[dict[str, Any], bool]:
        return PaymentService.initiate(user_id, PaymentPurpose.TRAINING)

    @staticmethod
    def _refuse_if_blocked(user: User, purpose: str) -> None:
        """The specific refusal for the member, in plain words (the internal reason stays internal)."""
        if Payment.is_paid(user.user_id, purpose):
            raise ValueError(Constants.training_already_paid if purpose == PaymentPurpose.TRAINING else Constants.activation_already_paid)
        if purpose == PaymentPurpose.ACTIVATION and user.membership_level != MembershipLevel.GENERAL and user.is_active:
            raise ValueError(Constants.activation_already_active)
        if PaymentService.blocker(user, purpose) is not None:
            raise ValueError(Constants.training_not_allowed if purpose == PaymentPurpose.TRAINING else Constants.activation_not_eligible)

    @staticmethod
    def initiate(user_id: int, purpose: str) -> tuple[dict[str, Any], bool]:
        """Returns (order data, created). A repeat call returns the open order instead of making another."""
        if not RazorpayGateway.is_configured():
            raise ServiceUnavailableError(Constants.payment_not_configured)
        with transaction.atomic():
            user = User.objects.select_for_update().get(user_id=user_id)   # one attempt at a time per member
            PaymentService._refuse_if_blocked(user, purpose)
            window = timezone.now() - timedelta(minutes=Configurations.payment_pending_window_minutes)
            open_payment = Payment.objects.select_for_update().filter(
                user=user, purpose=purpose, status=PaymentStatus.PENDING,
                gateway_order_id__isnull=False, created_date_time__gte=window,
            ).order_by('-payment_id').first()
            if open_payment is not None:
                return PaymentService._order_response(open_payment), False
            # Anything else still pending is abandoned. A late capture for it can still be settled.
            Payment.objects.filter(user=user, purpose=purpose, status=PaymentStatus.PENDING).update(
                status=PaymentStatus.FAILED, failure_reason='Abandoned: a new payment was started',
            )
            payment = Payment.objects.create(
                user=user, purpose=purpose, amount=PaymentService.amount_for(purpose), currency=Configurations.razorpay_currency,
            )
        # The gateway is called after the rows are committed, never inside the transaction.
        try:
            order = RazorpayGateway.get_client().order.create(data={
                'amount': payment.amount_paise,
                'currency': payment.currency,
                'receipt': f'{purpose}_{payment.payment_id}',   # Razorpay allows 40 characters
                'notes': {'payment_id': str(payment.payment_id), 'purpose': payment.purpose},   # no personal data
            })
        except (razorpay.errors.BadRequestError, razorpay.errors.ServerError, razorpay.errors.GatewayError) as error:
            logger.exception('Razorpay order creation failed for payment %s', payment.payment_id)
            Payment.objects.filter(pk=payment.pk, status=PaymentStatus.PENDING).update(
                status=PaymentStatus.FAILED, failure_reason=f'Order not created: {str(error)[:200]}',
            )
            raise ServiceUnavailableError(Constants.payment_gateway_unavailable)
        Payment.objects.filter(pk=payment.pk).update(gateway_order_id=order['id'])
        payment.gateway_order_id = order['id']
        return PaymentService._order_response(payment), True

    # ---------- settle ----------

    @staticmethod
    def settle(payment_id: int, gateway_payment_id: str) -> str:
        """What a payment the gateway has captured means for the member. Applied only if the member is still eligible;
        otherwise the money is recorded as owed back and refunded straight away, and the level never changes."""
        with transaction.atomic():
            payment = Payment.objects.get(pk=payment_id)
            user = User.objects.select_for_update().get(user_id=payment.user_id)   # same lock order as initiate
            payment = Payment.objects.select_for_update().get(pk=payment_id)
            if payment.status in (PaymentStatus.REFUND_OWED, PaymentStatus.REFUNDED) or payment.refund_requested_date_time:
                return UNAPPLIED
            if payment.status == PaymentStatus.PAID:
                return ALREADY_APPLIED
            reason = PaymentService._blocker(user, payment)
            if reason is None:
                payment.status = PaymentStatus.PAID
                payment.gateway_payment_id = gateway_payment_id
                payment.paid_date_time = timezone.now()
                payment.failure_reason = ''
                payment.save()
                PaymentService._apply(user, payment)
                outcome = APPLIED
            else:
                payment.status = PaymentStatus.REFUND_OWED
                payment.gateway_payment_id = gateway_payment_id
                payment.refund_requested_date_time = timezone.now()
                payment.failure_reason = f'Could not be applied: {reason}'
                payment.save()
                outcome = REFUND_OWED
        if outcome == REFUND_OWED:
            PaymentService.refund(payment_id)
        return outcome

    @staticmethod
    def _blocker(user: User, payment: Payment) -> str | None:
        return PaymentService.blocker(user, payment.purpose)

    @staticmethod
    def _apply(user: User, payment: Payment) -> None:
        """The one place a payment changes anything. Activation makes a General member Active; training changes no level (it
        only makes `trainingUnlocked` true). Permanent can never come from here."""
        if payment.purpose == PaymentPurpose.TRAINING:
            Notification.send(
                user.user_id, NotificationKind.PAYMENT_UPDATE, 'Training unlocked',
                'Your training payment was received. Training is now unlocked.', 'payment', payment.payment_id,
            )
            return
        User.objects.filter(user_id=user.user_id, membership_level=MembershipLevel.GENERAL).update(
            membership_level=MembershipLevel.ACTIVE,
        )
        Notification.send(
            user.user_id, NotificationKind.LEVEL_CHANGED, 'You are now an Active member',
            'Your activation payment was received. You can now apply for Permanent membership.', 'payment', payment.payment_id,
        )

    # ---------- refund ----------

    @staticmethod
    def refund(payment_id: int) -> bool:
        """One refund attempt. The payment becomes `refunded` only once the gateway accepted the refund; on a failure it
        stays `refund_owed` with the attempt recorded, so we never claim money was returned when it was not.

        The attempt is claimed first (a compare-and-set on `refund_attempts`), so two workers that read the same row
        cannot both call the gateway. If we crash after the gateway accepted but before saving, the retry is refused by
        the gateway (already refunded) and the `refund.processed` webhook closes the obligation."""
        payment = Payment.objects.get(pk=payment_id)
        if payment.status == PaymentStatus.REFUNDED or payment.gateway_refund_id:
            return True
        now = timezone.now()
        claimed = Payment.objects.filter(
            pk=payment.pk, status=PaymentStatus.REFUND_OWED, gateway_refund_id__isnull=True, refund_attempts=payment.refund_attempts,
        ).update(refund_attempts=payment.refund_attempts + 1, refund_last_attempt_date_time=now, updated_date_time=now)
        if not claimed:
            return False   # someone else is on it, or its state changed: nothing to do here
        problem, refund_id = '', ''
        if not payment.gateway_payment_id:
            problem = 'No gateway payment to refund'
        else:
            try:
                refund = RazorpayGateway.get_client().payment.refund(payment.gateway_payment_id, {
                    'amount': payment.amount_paise, 'notes': {'payment_id': str(payment.payment_id)},
                })
                refund_id = refund.get('id') if isinstance(refund, dict) and isinstance(refund.get('id'), str) else ''
                if not refund_id:
                    problem = 'Refund not confirmed by the gateway'
            except Exception as error:   # any gateway failure leaves the money owed, never "refunded"
                logger.exception('Refund failed for payment %s', payment_id)
                problem = f'Refund failed: {str(error)[:200]}'
        if problem:
            Payment.objects.filter(pk=payment.pk).update(failure_reason=problem, updated_date_time=timezone.now())
            if payment.refund_attempts == 0:
                Notification.send(
                    payment.user_id, NotificationKind.PAYMENT_UPDATE, 'Refund being processed',
                    'We could not return your payment automatically yet. Our team will complete the refund.', 'payment', payment.payment_id,
                )
            return False
        PaymentService._close_refund(payment, refund_id)
        return True

    @staticmethod
    def _close_refund(payment: Payment, gateway_refund_id: str) -> bool:
        """Mark a refund done, once. Returns True when this call closed it (and told the member)."""
        closed = Payment.objects.filter(pk=payment.pk).exclude(status=PaymentStatus.REFUNDED).update(
            status=PaymentStatus.REFUNDED, gateway_refund_id=gateway_refund_id, updated_date_time=timezone.now(),
        )
        if closed:
            Notification.send(
                payment.user_id, NotificationKind.PAYMENT_UPDATE, 'Refund initiated',
                f'A refund of Rs {payment.amount} has been initiated to your original payment method.', 'payment', payment.payment_id,
            )
        return bool(closed)

    @staticmethod
    def retry_owed_refunds(force: bool = False) -> dict[str, int]:
        """Finish every refund still owed, with exponential backoff per payment, and alert the admins once when the attempts
        run out. `force` ignores the backoff and the cap (used by the management command). Safe to overlap or re-run: a
        payment leaves the queue only once the gateway accepted its refund."""
        now = timezone.now()
        outcome = {'refunded': 0, 'pending': 0, 'waiting': 0, 'escalated': 0}
        owed = Payment.objects.filter(status=PaymentStatus.REFUND_OWED, gateway_refund_id__isnull=True).order_by('payment_id')
        for payment in owed:
            if not force and payment.refund_attempts >= Configurations.payment_refund_max_attempts:
                outcome['escalated'] += 1
                PaymentService._alert_admins(payment)
                continue
            if not force and payment.refund_last_attempt_date_time:
                wait = min(
                    Configurations.payment_refund_backoff_base_seconds * 2 ** payment.refund_attempts,
                    Configurations.payment_refund_backoff_max_seconds,
                )
                if now < payment.refund_last_attempt_date_time + timedelta(seconds=wait):
                    outcome['waiting'] += 1
                    continue
            outcome['refunded' if PaymentService.refund(payment.payment_id) else 'pending'] += 1
        return outcome

    @staticmethod
    def _alert_admins(payment: Payment) -> None:
        """Tell each admin who can see payments, once per payment. No member name or contact in the text."""
        title = 'Payment refund needs manual attention'
        for admin in User.objects.filter(role='admin', is_active=True):
            if not admin.has_perm('payments.view_payment'):
                continue
            if Notification.objects.filter(user=admin, kind=NotificationKind.PAYMENT_UPDATE, title=title, reference_id=payment.payment_id).exists():
                continue
            Notification.send(
                admin.user_id, NotificationKind.PAYMENT_UPDATE, title,
                f'Payment #{payment.payment_id} (Rs {payment.amount}) could not be refunded after {payment.refund_attempts} attempts. '
                'Open it in Payments and refund it on the Razorpay dashboard, or run retry_payment_refunds --force.',
                'payment', payment.payment_id,
            )

    # ---------- webhook refund events ----------

    @staticmethod
    def record_refund_processed(payment_id: int, gateway_refund_id: str, gateway_payment_id: str, amount_paise: int | None) -> None:
        """The gateway finished a refund we asked for: close the obligation even if the reply to our call was lost. Only a refund
        of OUR payment, for the right gateway payment and amount, on a payment that is owed back."""
        payment = Payment.objects.filter(pk=payment_id, status=PaymentStatus.REFUND_OWED).first()
        if payment is None or payment.gateway_payment_id != gateway_payment_id or amount_paise != payment.amount_paise:
            return
        PaymentService._close_refund(payment, gateway_refund_id)

    @staticmethod
    def record_refund_failed(payment_id: int, gateway_refund_id: str) -> None:
        """The gateway rejected a refund it had accepted: the money is owed again, so put it back in the retry queue."""
        Payment.objects.filter(pk=payment_id, status=PaymentStatus.REFUNDED, gateway_refund_id=gateway_refund_id).update(
            status=PaymentStatus.REFUND_OWED, gateway_refund_id=None, failure_reason='The gateway reported the refund failed',
            updated_date_time=timezone.now(),   # attempts are kept, so the cap still applies
        )

    # ---------- reconcile ----------

    @staticmethod
    def _captured_payment_id(client: Any, payment: Payment) -> str:
        """The captured gateway payment that fully paid this order, or '' (not paid, or the gateway cannot be asked now)."""
        try:
            order = client.order.fetch(payment.gateway_order_id)
            if not (order.get('status') == 'paid' and order.get('amount') == payment.amount_paise and order.get('amount_paid') == payment.amount_paise):
                return ''
            for item in client.order.payments(payment.gateway_order_id).get('items', []):
                if item.get('status') == 'captured' and item.get('order_id') == payment.gateway_order_id and item.get('amount') == payment.amount_paise:
                    return item['id'] if isinstance(item.get('id'), str) else ''
        except Exception:
            logger.exception('Could not reconcile gateway order %s', payment.gateway_order_id)
        return ''

    @staticmethod
    def reconcile_pending() -> int:
        """A member can pay and then lose connection before verify, and a webhook can be missed: the gateway still holds the
        money. Ask the gateway about payments that have waited longer than verify normally takes and settle those that were
        captured, through the same `settle`. `failed` is included because an abandoned attempt can still be paid late.
        Returns how many were settled."""
        if not RazorpayGateway.is_configured():
            return 0
        now = timezone.now()
        queryset = Payment.objects.filter(
            status__in=[PaymentStatus.PENDING, PaymentStatus.FAILED], gateway_order_id__isnull=False,
            refund_requested_date_time__isnull=True,
            created_date_time__gte=now - timedelta(hours=Configurations.payment_reconcile_max_age_hours),
            created_date_time__lte=now - timedelta(minutes=Configurations.payment_reconcile_min_age_minutes),
        ).order_by('payment_id')[:200]
        client, settled = RazorpayGateway.get_client(), 0
        for payment in queryset:
            gateway_payment_id = PaymentService._captured_payment_id(client, payment)
            if gateway_payment_id:
                PaymentService.settle(payment_id=payment.payment_id, gateway_payment_id=gateway_payment_id)
                settled += 1
        return settled
