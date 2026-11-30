import logging

from celery import shared_task

from gmp_apps.payments.service import PaymentService

logger = logging.getLogger(__name__)


@shared_task(name='gmp_apps.payments.tasks.retry_owed_refunds')
def retry_owed_refunds() -> dict[str, int]:
    """Timer job: finish every refund still owed, with backoff per payment, and alert the admins once when the attempts run out.
    Idempotent: a payment leaves the queue only when the gateway accepted its refund."""
    outcome = PaymentService.retry_owed_refunds()
    logger.info('Owed refunds: %s', outcome)
    return outcome


@shared_task(name='gmp_apps.payments.tasks.reconcile_pending_payments')
def reconcile_pending_payments() -> int:
    """Timer job: settle payments Razorpay captured but whose verify call and webhook never reached us. Idempotent: settle is."""
    settled = PaymentService.reconcile_pending()
    logger.info('Reconciled %s payment(s)', settled)
    return settled
