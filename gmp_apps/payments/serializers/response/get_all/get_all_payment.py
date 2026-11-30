from rest_framework import serializers

from gmp_apps.payments.serializers.response.get.get_payment import PaymentItemSerializer


class PageSerializer(serializers.Serializer):
    presentPage = serializers.IntegerField()
    totalPage = serializers.IntegerField()
    nextPageUrl = serializers.CharField(required=False)
    previousPageUrl = serializers.CharField(required=False)


class PaymentResponseGetAllSerializer(PageSerializer):
    data = PaymentItemSerializer(many=True)
