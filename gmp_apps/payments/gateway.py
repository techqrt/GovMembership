import razorpay

from gmp.config import Configurations


class RazorpayGateway:
    """Lazy singleton Razorpay SDK client. Building it makes no network call; the SDK calls (order.create,
    payment.fetch, payment.refund) are what reach the network, and those are what tests mock."""

    _client: razorpay.Client | None = None

    @classmethod
    def is_configured(cls) -> bool:
        return bool(Configurations.razorpay_key_id and Configurations.razorpay_key_secret)

    @classmethod
    def get_client(cls) -> razorpay.Client:
        if cls._client is None:
            cls._client = razorpay.Client(auth=(Configurations.razorpay_key_id, Configurations.razorpay_key_secret))
        return cls._client
