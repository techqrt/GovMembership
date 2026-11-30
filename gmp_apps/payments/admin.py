from django.contrib import admin
from django.http import HttpRequest
from unfold.admin import ModelAdmin

from gmp_apps.payments.models import Payment


@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
    """Payments are a record, never edited here: nothing can be added, changed or deleted, and no action marks one paid."""

    list_display = ('payment_id', 'user', 'purpose', 'amount', 'status', 'refund_state', 'created_date_time', 'paid_date_time')
    list_filter = ('purpose', 'status')
    search_fields = ('user__membership_id', 'user__full_name', 'user__email', 'user__mobile_number', 'gateway_order_id', 'gateway_payment_id')
    list_select_related = ('user',)
    ordering = ('-created_date_time',)

    @admin.display(description='Refund')
    def refund_state(self, obj: Payment) -> str:
        return {'refund_owed': 'OWED', 'refunded': 'Refunded'}.get(obj.status, '')

    def get_readonly_fields(self, request: HttpRequest, obj: Payment | None = None) -> list[str]:
        return [field.name for field in Payment._meta.fields]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Payment | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Payment | None = None) -> bool:
        return False
