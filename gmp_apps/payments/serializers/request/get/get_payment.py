from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.get.get_payment import GetPaymentRequest


class GetPaymentRequestSerializer(serializers.Serializer):
    payment_id = serializers.IntegerField(min_value=1)

    def create(self, validated_data: dict[str, Any]) -> GetPaymentRequest:
        return GetPaymentRequest(**validated_data)
