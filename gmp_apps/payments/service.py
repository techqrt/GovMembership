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
    def activation_amount() -> int:
        return Configurations.activation_amount_rupees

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
    def activation_status(user: User) -> dict[str, Any]:
        """The activation card: price, eligibility and whether it is paid."""
        paid = Payment.objects.filter(user=user, purpose=PaymentPurpose.ACTIVATION, status=PaymentStatus.PAID).exists()
        verified = Referral.verified_count(user.user_id)
        required = Configurations.active_referrals_required
        already_active = user.membership_level != MembershipLevel.GENERAL
        eligible = PaymentService.activation_blocker(user) is None
        if eligible:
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
        """Returns (order data, created). A repeat call returns the open order instead of making another."""
        if not RazorpayGateway.is_configured():
            raise ServiceUnavailableError(Constants.payment_not_configured)
        with transaction.atomic():
            user = User.objects.select_for_update().get(user_id=user_id)   # one attempt at a time per member
            if Payment.objects.filter(user=user, purpose=PaymentPurpose.ACTIVATION, status=PaymentStatus.PAID).exists():
                raise ValueError(Constants.activation_already_paid)
            if user.membership_level != MembershipLevel.GENERAL and user.is_active:
                raise ValueError(Constants.activation_already_active)
            if PaymentService.activation_blocker(user) is not None:
                raise ValueError(Constants.activation_not_eligible)
            window = timezone.now() - timedelta(minutes=Configurations.payment_pending_window_minutes)
            open_payment = Payment.objects.select_for_update().filter(
                user=user, purpose=PaymentPurpose.ACTIVATION, status=PaymentStatus.PENDING,
                gateway_order_id__isnull=False, created_date_time__gte=window,
            ).order_by('-payment_id').first()
            if open_payment is not None:
                return PaymentService._order_response(open_payment), False
            # Anything else still pending is abandoned. A late capture for it can still be settled.
            Payment.objects.filter(
                user=user, purpose=PaymentPurpose.ACTIVATION, status=PaymentStatus.PENDING,
            ).update(status=PaymentStatus.FAILED, failure_reason='Abandoned: a new payment was started')
            payment = Payment.objects.create(
                user=user, purpose=PaymentPurpose.ACTIVATION, amount=PaymentService.activation_amount(),
                currency=Configurations.razorpay_currency,
            )
        # The gateway is called after the rows are committed, never inside the transaction.
        try:
            order = RazorpayGateway.get_client().order.create(data={
                'amount': payment.amount_paise,
                'currency': payment.currency,
                'receipt': f'activation_{payment.payment_id}',   # Razorpay allows 40 characters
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
        if payment.purpose == PaymentPurpose.ACTIVATION:
            return PaymentService.activation_blocker(user)
        return 'this kind of payment is not open yet'   # training arrives in PAY3: until then its money is returned

    @staticmethod
    def _apply(user: User, payment: Payment) -> None:
        """The one place a payment changes a membership. Only activation exists; Permanent can never come from here."""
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
        stays `refund_owed` with the attempt recorded, so we never claim money was returned when it was not."""
        payment = Payment.objects.get(pk=payment_id)
        if payment.status == PaymentStatus.REFUNDED or payment.gateway_refund_id:
            return True
        now = timezone.now()
        problem = ''
        if not payment.gateway_payment_id:
            problem = 'No gateway payment to refund'
        else:
            try:
                refund = RazorpayGateway.get_client().payment.refund(payment.gateway_payment_id, {
                    'amount': payment.amount_paise, 'notes': {'payment_id': str(payment.payment_id)},
                })
                refund_id = refund.get('id') if isinstance(refund, dict) else None
                if isinstance(refund_id, str) and refund_id:
                    payment.gateway_refund_id = refund_id
                else:
                    problem = 'Refund not confirmed by the gateway'
            except Exception as error:   # any gateway failure leaves the money owed, never "refunded"
                logger.exception('Refund failed for payment %s', payment_id)
                problem = f'Refund failed: {str(error)[:200]}'
        if problem:
            Payment.objects.filter(pk=payment.pk).update(
                failure_reason=problem, refund_attempts=payment.refund_attempts + 1,
                refund_last_attempt_date_time=now, updated_date_time=now,
            )
            if payment.refund_attempts == 0:
                Notification.send(
                    payment.user_id, NotificationKind.PAYMENT_UPDATE, 'Refund being processed',
                    'We could not return your payment automatically yet. Our team will complete the refund.', 'payment', payment.payment_id,
                )
            return False
        Payment.objects.filter(pk=payment.pk).update(
            status=PaymentStatus.REFUNDED, gateway_refund_id=payment.gateway_refund_id,
            refund_attempts=payment.refund_attempts + 1, refund_last_attempt_date_time=now, updated_date_time=now,
        )
        Notification.send(
            payment.user_id, NotificationKind.PAYMENT_UPDATE, 'Refund initiated',
            f'A refund of Rs {payment.amount} has been initiated to your original payment method.', 'payment', payment.payment_id,
        )
        return True
