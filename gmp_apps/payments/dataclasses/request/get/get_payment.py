import dataclasses


@dataclasses.dataclass
class GetPaymentRequest:
    payment_id: int
