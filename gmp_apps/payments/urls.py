from django.urls import path

from gmp_apps.payments.controllers.payment import PaymentViewController as Payment
from gmp_apps.payments.controllers.webhook import RazorpayWebhookController as Webhook

urlpatterns = [
    path('activation/get/', Payment.get_activation, name='get_payments_activation'),
    path('activation/initiate/', Payment.initiate_activation, name='initiate_payments_activation'),
    path('verify/', Payment.verify, name='verify_payments_payment'),
    path('get_all/', Payment.get_all, name='get_all_payments_payment'),
    path('get/', Payment.get, name='get_payments_payment'),
    path('webhook/razorpay/', Webhook.razorpay_webhook, name='razorpay_webhook'),
]
