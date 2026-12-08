import services.token_service

def login(user_id: str) -> str:
    return services.issue_token(user_id)
