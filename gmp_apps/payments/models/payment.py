from decimal import Decimal

from django.conf import settings
from django.db import models


class PaymentPurpose(models.TextChoices):
    ACTIVATION = 'activation', 'Active membership activation'
    TRAINING = 'training', 'Training'   # PAY3: the model knows it, no endpoint starts one yet


class PaymentStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'            # order made, no money yet
    PAID = 'paid', 'Paid'                     # captured and applied
    FAILED = 'failed', 'Failed'               # abandoned or refused, no money taken
    REFUND_OWED = 'refund_owed', 'Refund owed'  # captured but could not be applied: money is owed back
    REFUNDED = 'refunded', 'Refunded'         # the gateway accepted the refund


class Payment(models.Model):
    """One attempt to pay a fixed fee. The amount is fixed by the server when the attempt starts. Money that cannot be
    applied is never kept: the row becomes `refund_owed` and is `refunded` only once the gateway accepted the refund."""

    payment_id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='payments')
    purpose = models.CharField(max_length=16, choices=PaymentPurpose.choices)
    amount = models.DecimalField(max_digits=10, decimal_places=2)   # rupees
    currency = models.CharField(max_length=3, default='INR')
    status = models.CharField(max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.PENDING)
    gateway_order_id = models.CharField(max_length=100, null=True, blank=True, unique=True)
    gateway_payment_id = models.CharField(max_length=100, null=True, blank=True)
    paid_date_time = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=300, blank=True, default='')   # internal: admins only
    # Refund ledger: refund_requested_date_time is set the moment money is owed back; gateway_refund_id ends the obligation.
    refund_requested_date_time = models.DateTimeField(null=True, blank=True)
    refund_attempts = models.PositiveSmallIntegerField(default=0)
    refund_last_attempt_date_time = models.DateTimeField(null=True, blank=True)
    gateway_refund_id = models.CharField(max_length=100, null=True, blank=True)
    created_date_time = models.DateTimeField(auto_now_add=True)
    updated_date_time = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'payment'
        indexes = [models.Index(fields=['user', 'purpose', 'status'])]
        constraints = [
            # One completed payment per member per purpose, enforced by the database.
            models.UniqueConstraint(
                fields=['user', 'purpose'], condition=models.Q(status='paid'), name='one_paid_payment_per_user_and_purpose',
            ),
        ]

    def __str__(self) -> str:
        return f'Payment {self.payment_id} ({self.purpose}, {self.status})'

    @staticmethod
    def is_paid(user_id: int, purpose: str) -> bool:
        """A settled payment of this purpose exists for the member (the single source for `paid` and `trainingUnlocked`)."""
        return Payment.objects.filter(user_id=user_id, purpose=purpose, status=PaymentStatus.PAID).exists()

    @property
    def amount_paise(self) -> int:
        return int((self.amount * Decimal(100)).to_integral_value())
