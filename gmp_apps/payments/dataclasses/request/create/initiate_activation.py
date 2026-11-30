import dataclasses


@dataclasses.dataclass
class InitiateActivationRequest:
    pass   # no fields: the amount is the server's, and the member is the token's
