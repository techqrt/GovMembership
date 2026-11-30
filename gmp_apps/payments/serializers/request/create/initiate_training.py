from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.create.initiate_training import InitiateTrainingRequest


class InitiateTrainingRequestSerializer(serializers.Serializer):
    """No fields. Anything sent (an amount, a member id) is ignored."""

    def create(self, validated_data: dict[str, Any]) -> InitiateTrainingRequest:
        return InitiateTrainingRequest()
