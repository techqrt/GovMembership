from rest_framework import serializers


class ProgressApplicationSerializer(serializers.Serializer):
    applicationId = serializers.IntegerField()
    status = serializers.CharField()


class ProgressResponseGetSerializer(serializers.Serializer):
    membershipLevel = serializers.CharField()
    referralCode = serializers.CharField()
    referralLink = serializers.CharField()
    verifiedReferrals = serializers.IntegerField()
    pendingReferrals = serializers.IntegerField()
    requiredReferrals = serializers.IntegerField()
    remainingReferrals = serializers.IntegerField()
    eligibleToActivate = serializers.BooleanField(help_text='Enough verified referrals: the member may pay the activation fee')
    trainingUnlocked = serializers.BooleanField(help_text='The Rs 5000 training payment has settled')
    activationAmount = serializers.CharField(help_text='Rupees, from the server')
    canApplyForPermanent = serializers.BooleanField()
    permanentApplication = ProgressApplicationSerializer(allow_null=True)
