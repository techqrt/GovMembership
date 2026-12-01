import logging
import time
from typing import Any

import razorpay
from rest_framework import status
from rest_framework.response import Response

from gmp.config import Configurations
from gmp.constants import Constants
from gmp_apps.authentication.models import User
from gmp_apps.common.common import Common
from gmp_apps.common.dataclasses.request.get_all import GetAll
from gmp_apps.common.exceptions.errors import NotFoundError
from gmp_apps.common.query import GetAllQuery
from gmp_apps.common.utils import Utils
from gmp_apps.payments.dataclasses.request.create.initiate_activation import InitiateActivationRequest
from gmp_apps.payments.dataclasses.request.create.verify_payment import VerifyPaymentRequest
from gmp_apps.payments.dataclasses.request.get.get_activation import GetActivationRequest
from gmp_apps.payments.dataclasses.request.create.initiate_training import InitiateTrainingRequest
from gmp_apps.payments.dataclasses.request.get.get_payment import GetPaymentRequest
from gmp_apps.payments.dataclasses.request.get.get_training import GetTrainingRequest
from gmp_apps.payments.gateway import RazorpayGateway
from gmp_apps.payments.models import Payment, PaymentStatus
from gmp_apps.payments.service import ALREADY_APPLIED, APPLIED, PaymentService
from gmp_apps.payments.utils import PaymentUtils

logger = logging.getLogger(__name__)


class PaymentView:
    """Every method works on the caller's own payments only (the token's user, never a parameter)."""

    @Common().exception_handler
    def get_activation_extract(self, params: GetActivationRequest) -> Response:
        user = User.objects.get(user_id=params.user_id)
        return Response(Utils.success_response_data(message=Constants.payment_data_get, data=PaymentService.activation_status(user)))

    @Common().exception_handler
    def initiate_activation_extract(self, params: InitiateActivationRequest) -> Response:
        data, created = PaymentService.initiate_activation(user_id=params.user_id)
        return Response(
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            data=Utils.success_response_data(
                message=Constants.payment_started if created else Constants.payment_reused, data=data,
            ),
        )

    @Common().exception_handler
    def get_training_extract(self, params: GetTrainingRequest) -> Response:
        user = User.objects.get(user_id=params.user_id)
        return Response(Utils.success_response_data(message=Constants.payment_data_get, data=PaymentService.training_status(user)))

    @Common().exception_handler
    def initiate_training_extract(self, params: InitiateTrainingRequest) -> Response:
        data, created = PaymentService.initiate_training(user_id=params.user_id)
        return Response(
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            data=Utils.success_response_data(
                message=Constants.payment_started if created else Constants.payment_reused, data=data,
            ),
        )

    @Common().exception_handler
    def verify_extract(self, params: VerifyPaymentRequest) -> Response:
        """Called right after Razorpay Checkout succeeds. Two independent checks: the signature (the values were not made
        up by the client) and a live Razorpay lookup (captured, same order, same amount and currency). The level changes
        only inside PaymentService.settle. Someone else's order is reported as not found."""
        payment = Payment.objects.filter(gateway_order_id=params.razorpay_order_id).first()
        if payment is None or payment.user_id != params.user_id:
            raise NotFoundError(Constants.payment_not_found)
        if payment.status in (PaymentStatus.REFUND_OWED, PaymentStatus.REFUNDED):
            raise ValueError(Constants.payment_not_verifiable)
        if payment.status == PaymentStatus.PAID:
            return Response(Utils.success_response_data(message=Constants.payment_already_verified))
        client = RazorpayGateway.get_client()
        try:
            client.utility.verify_payment_signature({
                'razorpay_order_id': payment.gateway_order_id,   # our own record of the order, not the client's copy
                'razorpay_payment_id': params.razorpay_payment_id,
                'razorpay_signature': params.razorpay_signature,
            })
        except razorpay.errors.SignatureVerificationError:
            logger.warning('Payment %s: signature verification failed', payment.payment_id)
            raise ValueError(Constants.payment_signature_invalid)
        try:
            gateway_payment, gateway_order, settling = self._lookup_waiting_for_capture(client, payment, params.razorpay_payment_id)
        except (razorpay.errors.BadRequestError, razorpay.errors.ServerError, razorpay.errors.GatewayError):
            raise ValueError(Constants.payment_verification_mismatch)
        if settling:   # the right payment on our order, only not captured yet: say so, the server applies it once it is captured
            raise ValueError(Constants.payment_pending_capture)
        expected = payment.amount_paise
        valid = (
            gateway_payment.get('order_id') == payment.gateway_order_id
            and gateway_payment.get('status') == 'captured'
            and gateway_payment.get('currency', Configurations.razorpay_currency) == payment.currency
            and gateway_payment.get('amount', expected) == expected
            and gateway_order.get('amount') == expected
            and gateway_order.get('amount_paid') == expected
            and gateway_order.get('status') == 'paid'
        )
        if not valid:
            raise ValueError(Constants.payment_verification_mismatch)
        outcome = PaymentService.settle(payment_id=payment.payment_id, gateway_payment_id=params.razorpay_payment_id)
        if outcome not in (APPLIED, ALREADY_APPLIED):
            raise ValueError(Constants.payment_not_applied)
        return Response(Utils.success_response_data(message=Constants.payment_verified))

    @staticmethod
    def _lookup_waiting_for_capture(client: Any, payment: Payment, gateway_payment_id: str) -> tuple[dict, dict, bool]:
        """Ask Razorpay about the payment and the order. A payment for OUR order that is only `authorized` (or captured but
        the order not yet `paid`) is given a few seconds to be captured, because Razorpay may capture just after Checkout
        returns. Returns (payment, order, still_settling). Nothing is trusted or applied before the checks in the caller."""
        deadline = time.monotonic() + max(Configurations.payment_verify_capture_wait_seconds, 0)
        while True:
            gateway_payment = client.payment.fetch(gateway_payment_id)
            gateway_order = client.order.fetch(payment.gateway_order_id)
            settling = gateway_payment.get('order_id') == payment.gateway_order_id and (
                gateway_payment.get('status') == 'authorized'
                or (gateway_payment.get('status') == 'captured' and gateway_order.get('status') != 'paid')
            )
            if not settling or time.monotonic() >= deadline:
                return gateway_payment, gateway_order, settling
            time.sleep(Configurations.payment_verify_capture_poll_seconds)

    @Common().exception_handler
    def get_all_extract(self, params: GetAll) -> Response:
        queryset = GetAllQuery.apply(
            Payment.objects.filter(user_id=params.user_id), params,
            sort_columns=PaymentUtils.sort_columns, filter_columns=PaymentUtils.filter_columns,
            search_columns=[], default_ordering='-created_date_time',
        )
        rows, total_page = Utils.paginate_queryset(queryset, params.page_num, params.limit)
        data = GetAllQuery.select_values([PaymentUtils.row(p) for p in rows], params)
        page = Utils.add_page_parameter(final_data=data, page_num=params.page_num, total_page=total_page, present_url=params.present_url)
        return Response(Utils.success_response_data(message=Constants.payment_data_get, data=page))

    @Common().exception_handler
    def get_extract(self, params: GetPaymentRequest) -> Response:
        payment = Payment.objects.filter(payment_id=params.payment_id, user_id=params.user_id).first()
        if payment is None:
            raise NotFoundError(Constants.payment_not_found)
        return Response(Utils.success_response_data(message=Constants.payment_data_get, data=PaymentUtils.row(payment)))
