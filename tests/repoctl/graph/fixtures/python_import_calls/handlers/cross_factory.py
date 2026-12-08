from services.token_service import TokenIssuer


def build() -> TokenIssuer:
    return TokenIssuer()
