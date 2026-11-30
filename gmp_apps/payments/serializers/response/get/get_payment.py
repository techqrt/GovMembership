from rest_framework import serializers


class PaymentItemSerializer(serializers.Serializer):
    paymentId = serializers.IntegerField()
    purpose = serializers.CharField()
    amount = serializers.CharField()
    currency = serializers.CharField()
    status = serializers.CharField()
    statusMessage = serializers.CharField()
    refundStatus = serializers.ChoiceField(choices=['none', 'owed', 'refunded'])
    createdDateTime = serializers.DateTimeField()
    paidDateTime = serializers.DateTimeField(allow_null=True)


class OrderResponseSerializer(serializers.Serializer):
    paymentId = serializers.IntegerField()
    gatewayOrderId = serializers.CharField()
    razorpayKeyId = serializers.CharField()
    amount = serializers.IntegerField(help_text='In paise')
    currency = serializers.CharField()
    purpose = serializers.CharField()


class ActivationResponseSerializer(serializers.Serializer):
    amount = serializers.CharField()
    currency = serializers.CharField()
    verifiedReferrals = serializers.IntegerField()
    requiredReferrals = serializers.IntegerField()
    eligibleToActivate = serializers.BooleanField()
    paid = serializers.BooleanField()
    alreadyActive = serializers.BooleanField()
    canPay = serializers.BooleanField()
    message = serializers.CharField()


class TrainingResponseSerializer(serializers.Serializer):
    amount = serializers.CharField()
    currency = serializers.CharField()
    activationPaid = serializers.BooleanField()
    trainingUnlocked = serializers.BooleanField()
    canPay = serializers.BooleanField()
    message = serializers.CharField()
