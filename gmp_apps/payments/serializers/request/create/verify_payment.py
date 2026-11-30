from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.create.verify_payment import VerifyPaymentRequest


class VerifyPaymentRequestSerializer(serializers.Serializer):
    """The three values Razorpay Checkout hands to the success handler."""

    razorpay_order_id = serializers.CharField(max_length=100)
    razorpay_payment_id = serializers.CharField(max_length=100)
    razorpay_signature = serializers.CharField(max_length=200)

    def create(self, validated_data: dict[str, Any]) -> VerifyPaymentRequest:
        return VerifyPaymentRequest(**validated_data)
