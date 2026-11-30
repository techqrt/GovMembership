from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from unfold.admin import ModelAdmin

from gmp.config import Configurations

from gmp_apps.payments.models import Payment


class RefundFilter(admin.SimpleListFilter):
    """Money owed back: all of it, or only what the retry job has given up on (needs a person)."""

    title = 'refund'
    parameter_name = 'refund'

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:
        return [('owed', 'Owed (not refunded yet)'), ('stuck', 'Owed, retries used up')]

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if self.value() in ('owed', 'stuck'):
            queryset = queryset.filter(status='refund_owed')
        if self.value() == 'stuck':
            queryset = queryset.filter(refund_attempts__gte=Configurations.payment_refund_max_attempts)
        return queryset


@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
    """Payments are a record, never edited here: nothing can be added, changed or deleted, and no action marks one paid."""

    list_display = ('payment_id', 'user', 'purpose', 'amount', 'status', 'refund_state', 'refund_attempts', 'created_date_time', 'paid_date_time')
    list_filter = ('purpose', 'status', RefundFilter)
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
