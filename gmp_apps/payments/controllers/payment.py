from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.request import Request
from rest_framework.response import Response

from gmp_apps.common.permissions import IsMemberRole
from gmp_apps.common.serializer_validations import SerializerValidations
from gmp_apps.common.serializers.response.api_response import ApiErrorSerializer
from gmp_apps.common.serializers.request.get_all import GetAllSerializer
from gmp_apps.common.swagger import SwaggerPage
from gmp_apps.common.throttles import PaymentWriteThrottle
from gmp_apps.payments.serializers.request.create.initiate_activation import InitiateActivationRequestSerializer
from gmp_apps.payments.serializers.request.create.initiate_training import InitiateTrainingRequestSerializer
from gmp_apps.payments.serializers.request.create.verify_payment import VerifyPaymentRequestSerializer
from gmp_apps.payments.serializers.request.get.get_activation import GetActivationRequestSerializer
from gmp_apps.payments.serializers.request.get.get_payment import GetPaymentRequestSerializer
from gmp_apps.payments.serializers.request.get.get_training import GetTrainingRequestSerializer
from gmp_apps.payments.serializers.response.get.get_payment import (
    ActivationResponseSerializer, OrderResponseSerializer, PaymentItemSerializer, TrainingResponseSerializer,
)
from gmp_apps.payments.serializers.response.get_all.get_all_payment import PaymentResponseGetAllSerializer
from gmp_apps.payments.views.payment import PaymentView


class PaymentViewController:
    @extend_schema(
        description=(
            'The Rs 100 activation card: price, whether the member is eligible (General level and the required verified '
            'referrals), whether it is already paid, and a plain-words message. Own data only.'
        ),
        responses=SwaggerPage.response(response=ActivationResponseSerializer),
    )
    @api_view(['GET'])
    @permission_classes([IsMemberRole])
    @SerializerValidations(serializer=GetActivationRequestSerializer).validate
    def get_activation(request: Request) -> Response:
        return PaymentView().get_activation_extract(params=request.params)

    @extend_schema(
        description=(
            'Start the one-time Rs 100 activation payment. No body: the amount is fixed by the server. Needs a General '
            'member with the required verified referrals. A repeat call returns the same open order (200) instead of '
            'making another (201). Open Razorpay Checkout with razorpayKeyId, gatewayOrderId, amount and currency, then '
            'call payments/verify/. 503 when payments are not configured or Razorpay is unavailable.'
        ),
        request=InitiateActivationRequestSerializer,
        responses={
            **SwaggerPage.response(response=OrderResponseSerializer), 201: SwaggerPage.envelope(None, OrderResponseSerializer), 503: ApiErrorSerializer,
        },
    )
    @api_view(['POST'])
    @permission_classes([IsMemberRole])
    @throttle_classes([PaymentWriteThrottle])
    @SerializerValidations(serializer=InitiateActivationRequestSerializer).validate
    def initiate_activation(request: Request) -> Response:
        return PaymentView().initiate_activation_extract(params=request.params)

    @extend_schema(
        description=(
            'The one-time Rs 5000 training card: price, whether the member may pay (an Active member whose Rs 100 activation '
            'payment has settled), whether training is already unlocked, and a plain-words message. Own data only.'
        ),
        responses=SwaggerPage.response(response=TrainingResponseSerializer),
    )
    @api_view(['GET'])
    @permission_classes([IsMemberRole])
    @SerializerValidations(serializer=GetTrainingRequestSerializer).validate
    def get_training(request: Request) -> Response:
        return PaymentView().get_training_extract(params=request.params)

    @extend_schema(
        description=(
            'Start the one-time Rs 5000 training payment. No body: the amount is fixed by the server. Needs an Active member '
            'whose Rs 100 activation payment has settled (checked again when the payment is applied). A repeat call returns '
            'the same open order (200) instead of making another (201). Then use Razorpay Checkout and payments/verify/ exactly '
            'as for activation. There is no refund on request: money is returned automatically only when a payment cannot be '
            'applied (not eligible any more, duplicate, gateway problem). 503 when payments are not configured or Razorpay is unavailable.'
        ),
        request=InitiateTrainingRequestSerializer,
        responses={
            **SwaggerPage.response(response=OrderResponseSerializer), 201: SwaggerPage.envelope(None, OrderResponseSerializer), 503: ApiErrorSerializer,
        },
    )
    @api_view(['POST'])
    @permission_classes([IsMemberRole])
    @throttle_classes([PaymentWriteThrottle])
    @SerializerValidations(serializer=InitiateTrainingRequestSerializer).validate
    def initiate_training(request: Request) -> Response:
        return PaymentView().initiate_training_extract(params=request.params)

    @extend_schema(
        description=(
            'Send the three values Razorpay Checkout returns (razorpay_order_id, razorpay_payment_id, razorpay_signature) '
            'after a successful payment. The server checks the signature and asks Razorpay whether the payment was '
            'captured for exactly this order and amount, then applies it. The membership becomes Active only here (or by '
            'the signed webhook), never by the app saying so. Another member\'s order is 404. If the payment cannot be '
            'applied (for example the member is no longer eligible) it is refunded and the level does not change. If Razorpay has the '
            'payment but has not captured it yet, the call waits up to about 6 seconds for the capture; if it is still not captured it answers 400 '
            '"Your payment was received and is being confirmed. Please check again in a moment" (call verify again or re-read progress; the '
            'server also applies it on its own).'
        ),
        request=VerifyPaymentRequestSerializer,
        responses={**SwaggerPage.response(description='Payment verified successfully'), 404: ApiErrorSerializer},
    )
    @api_view(['POST'])
    @permission_classes([IsMemberRole])
    @throttle_classes([PaymentWriteThrottle])
    @SerializerValidations(serializer=VerifyPaymentRequestSerializer).validate
    def verify(request: Request) -> Response:
        return PaymentView().verify_extract(params=request.params)

    @extend_schema(
        description=(
            'Own payment history (activation and, later, training), including failed, refund-owed and refunded ones. '
            'Filter keys: purpose, status. Sort keys: paymentId, amount, status, purpose, createdDateTime, paidDateTime. '
            'from_date and to_date filter by the day the payment was started.'
        ),
        parameters=SwaggerPage.get_all_parameters(),
        responses=SwaggerPage.response(response=PaymentResponseGetAllSerializer),
    )
    @api_view(['GET'])
    @permission_classes([IsMemberRole])
    @SerializerValidations(serializer=GetAllSerializer).validate
    def get_all(request: Request) -> Response:
        return PaymentView().get_all_extract(params=request.params)

    @extend_schema(
        description='One of the caller\'s own payments. Another member\'s payment id is 404, the same as a missing one.',
        parameters=[OpenApiParameter('payment_id', int, required=True)],
        responses={**SwaggerPage.response(response=PaymentItemSerializer), 404: ApiErrorSerializer},
    )
    @api_view(['GET'])
    @permission_classes([IsMemberRole])
    @SerializerValidations(serializer=GetPaymentRequestSerializer).validate
    def get(request: Request) -> Response:
        return PaymentView().get_extract(params=request.params)
