from django.core.management.base import BaseCommand

from gmp_apps.payments.service import PaymentService


class Command(BaseCommand):
    help = 'Try every refund still owed. --force ignores the backoff and the attempt cap (for refunds the timer job gave up on).'

    def add_arguments(self, parser) -> None:  # noqa: ANN001
        parser.add_argument('--force', action='store_true', help='Ignore the backoff and the attempt cap')

    def handle(self, *args: object, **options: object) -> None:
        outcome = PaymentService.retry_owed_refunds(force=bool(options['force']))
        self.stdout.write(f'Refunded: {outcome["refunded"]}, still owed: {outcome["pending"]}, waiting: {outcome["waiting"]}, given up: {outcome["escalated"]}.')
