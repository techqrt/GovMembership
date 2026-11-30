from typing import Any

from gmp_apps.payments.models import Payment, PaymentPurpose, PaymentStatus


class PaymentUtils:
    # camelCase key -> column. Only these can be filtered or sorted on: nothing internal is reachable.
    filter_columns: dict[str, str] = {'purpose': 'purpose', 'status': 'status'}
    sort_columns: dict[str, str] = {
        'paymentId': 'payment_id', 'amount': 'amount', 'status': 'status', 'purpose': 'purpose',
        'createdDateTime': 'created_date_time', 'paidDateTime': 'paid_date_time',
    }

    @staticmethod
    def refund_status(payment: Payment) -> str:
        if payment.status == PaymentStatus.REFUNDED:
            return 'refunded'
        return 'owed' if payment.status == PaymentStatus.REFUND_OWED else 'none'

    @staticmethod
    def status_message(payment: Payment) -> str:
        """Plain words for the member. Fixed text only: the gateway's own error text (kept for admins) never reaches them."""
        if payment.status == PaymentStatus.PAID:
            if payment.purpose == PaymentPurpose.ACTIVATION:
                return 'Payment received. Your membership is Active.'
            return 'Payment received. Training is unlocked.'
        return {
            PaymentStatus.PENDING: 'Waiting for the payment to be completed.',
            PaymentStatus.FAILED: 'The payment was not completed. No money was taken for this attempt.',
            PaymentStatus.REFUND_OWED: 'The payment could not be applied to your membership. Your refund is being processed.',
            PaymentStatus.REFUNDED: 'The payment could not be applied to your membership and has been refunded.',
        }[payment.status]

    @staticmethod
    def row(payment: Payment) -> dict[str, Any]:
        return {
            'paymentId': payment.payment_id,
            'purpose': payment.purpose,
            'amount': f'{payment.amount:.2f}',
            'currency': payment.currency,
            'status': payment.status,
            'statusMessage': PaymentUtils.status_message(payment),
            'refundStatus': PaymentUtils.refund_status(payment),
            'createdDateTime': payment.created_date_time,
            'paidDateTime': payment.paid_date_time,
        }
