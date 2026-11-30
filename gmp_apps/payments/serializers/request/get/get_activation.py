from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.get.get_activation import GetActivationRequest


class GetActivationRequestSerializer(serializers.Serializer):
    def create(self, validated_data: dict[str, Any]) -> GetActivationRequest:
        return GetActivationRequest()
