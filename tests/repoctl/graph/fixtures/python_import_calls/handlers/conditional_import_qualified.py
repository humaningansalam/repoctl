if False:
    import services.token_service as tokens

def login(user_id: str) -> str:
    return tokens.issue_token(user_id)
