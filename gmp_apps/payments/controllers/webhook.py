from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from gmp_apps.common.serializers.response.api_response import ApiErrorSerializer
from gmp_apps.common.swagger import SwaggerPage
from gmp_apps.payments.views.webhook import RazorpayWebhookView


class RazorpayWebhookController:
    @extend_schema(
        description=(
            "Razorpay's server-to-server webhook (payment.captured, refund.processed, refund.failed). Not for the apps: set this URL and its secret on the "
            'Razorpay dashboard. Authenticated by the HMAC-SHA256 signature of the raw body in the X-Razorpay-Signature '
            'header, never by a user token. 503 while no webhook secret is configured; 400 for a bad signature.'
        ),
        request=None,
        responses={**SwaggerPage.response(description='Webhook processed', authenticated=False), 500: ApiErrorSerializer, 503: ApiErrorSerializer},
        tags=['payments-webhook'],
    )
    @api_view(['POST'])
    @authentication_classes([])
    @permission_classes([AllowAny])
    @throttle_classes([])   # the gateway's own bursts and retries must never be refused
    def razorpay_webhook(request: Request) -> Response:
        return RazorpayWebhookView().handle(raw_body=request.body, signature=request.headers.get('X-Razorpay-Signature', ''))
