import hashlib
import hmac
import json
import logging
from typing import Any

from rest_framework import status
from rest_framework.response import Response

from gmp.config import Configurations
from gmp.constants import Constants
from gmp_apps.common.utils import Utils
from gmp_apps.payments.models import Payment
from gmp_apps.payments.service import PaymentService

logger = logging.getLogger(__name__)


def _dict(value: Any) -> dict:
    """The value if it is a JSON object, else an empty one, so a body of the wrong shape reads as "nothing here"."""
    return value if isinstance(value, dict) else {}


def _text(value: Any, max_length: int = 100) -> str:
    return value if isinstance(value, str) and len(value) <= max_length else ''


class RazorpayWebhookView:
    """Razorpay's server-to-server notifications. Every request must carry a valid HMAC-SHA256 signature of the raw body
    made with the webhook secret; with no secret configured nothing is accepted (an unsigned webhook would let anyone mark
    payments paid). Handling is idempotent: a repeat or reordered event ends in the same `settle`.

    An event we can never act on is acknowledged with 200 (the gateway would only repeat it); a failure on our side
    answers 500 so the gateway retries and no payment is lost."""

    def handle(self, raw_body: bytes, signature: str) -> Response:
        secret = Configurations.razorpay_webhook_secret
        if not secret:
            return Response(
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                data=Utils.error_response_data(Constants.webhook_not_configured, [Constants.webhook_not_configured]),
            )
        if not self._signature_is_valid(raw_body, signature, secret):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data=Utils.error_response_data(Constants.webhook_signature_invalid, [Constants.webhook_signature_invalid]),
            )
        try:
            event = json.loads(raw_body)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            logger.warning('Razorpay webhook with a body that is not a JSON object was ignored')
            return Response(Utils.success_response_data(message='Webhook ignored'))
        try:
            handler = {
                'payment.captured': self._payment_captured, 'refund.processed': self._refund_processed, 'refund.failed': self._refund_failed,
            }.get(_text(event.get('event')))
            if handler:
                handler(_dict(event.get('payload')))
        except Exception:
            logger.exception('Razorpay webhook processing failed')
            return Response(
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                data=Utils.error_response_data(Constants.server_error, [Constants.server_error]),
            )
        return Response(Utils.success_response_data(message='Webhook processed'))

    @staticmethod
    def _signature_is_valid(raw_body: bytes, signature: str, secret: str) -> bool:
        """HMAC-SHA256 of the exact bytes received, hex encoded, compared in constant time. Done here directly, not through
        the SDK, so this security check depends on nothing that can be swapped or mocked."""
        expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode('ascii'), (signature or '').strip().lower().encode('utf-8'))

    @staticmethod
    def _refund_ids(payload: dict) -> tuple[int | None, str, str, int | None]:
        """(our payment id, refund id, gateway payment id, amount) from a refund event. Only refunds this system made carry our
        payment id in their notes; a refund done by hand on the dashboard has none and is left alone."""
        entity = _dict(_dict(payload.get('refund')).get('entity'))
        raw = _dict(entity.get('notes')).get('payment_id')
        ours = int(raw) if isinstance(raw, (str, int)) and str(raw).isdigit() and len(str(raw)) <= 18 else None
        amount = entity.get('amount') if isinstance(entity.get('amount'), int) else None
        return ours, _text(entity.get('id')), _text(entity.get('payment_id')), amount

    def _refund_processed(self, payload: dict) -> None:
        payment_id, refund_id, gateway_payment_id, amount = self._refund_ids(payload)
        if payment_id and refund_id and gateway_payment_id:
            PaymentService.record_refund_processed(payment_id, refund_id, gateway_payment_id, amount)

    def _refund_failed(self, payload: dict) -> None:
        payment_id, refund_id, _, _ = self._refund_ids(payload)
        logger.error('Gateway reported refund %s failed (payment %s)', refund_id, payment_id)
        if payment_id and refund_id:
            PaymentService.record_refund_failed(payment_id, refund_id)

    @staticmethod
    def _payment_captured(payload: dict) -> None:
        entity = _dict(_dict(payload.get('payment')).get('entity'))
        gateway_payment_id, gateway_order_id = _text(entity.get('id')), _text(entity.get('order_id'))
        if entity.get('status') != 'captured' or not gateway_payment_id or not gateway_order_id:
            return
        payment = Payment.objects.filter(gateway_order_id=gateway_order_id).first()
        if payment is None:
            logger.warning('Webhook for unknown gateway order %s', gateway_order_id)
            return
        if entity.get('amount') != payment.amount_paise or _text(entity.get('currency')) not in ('', payment.currency):
            logger.error('Webhook amount or currency does not match payment %s', payment.payment_id)
            return
        PaymentService.settle(payment_id=payment.payment_id, gateway_payment_id=gateway_payment_id)
