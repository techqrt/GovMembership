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
            if _text(event.get('event')) == 'payment.captured':   # refund events arrive with PAY2
                self._payment_captured(_dict(event.get('payload')))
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
