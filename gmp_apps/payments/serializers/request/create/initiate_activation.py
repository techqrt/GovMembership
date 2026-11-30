from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.create.initiate_activation import InitiateActivationRequest


class InitiateActivationRequestSerializer(serializers.Serializer):
    """No fields. Anything sent (an amount, a member id) is ignored."""

    def create(self, validated_data: dict[str, Any]) -> InitiateActivationRequest:
        return InitiateActivationRequest()
