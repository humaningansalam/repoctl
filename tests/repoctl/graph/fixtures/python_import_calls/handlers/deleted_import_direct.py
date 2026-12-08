from services.token_service import issue_token
del issue_token

def login(user_id: str) -> str:
    return issue_token(user_id)
