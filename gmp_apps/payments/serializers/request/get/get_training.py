from typing import Any

from rest_framework import serializers

from gmp_apps.payments.dataclasses.request.get.get_training import GetTrainingRequest


class GetTrainingRequestSerializer(serializers.Serializer):
    def create(self, validated_data: dict[str, Any]) -> GetTrainingRequest:
        return GetTrainingRequest()
