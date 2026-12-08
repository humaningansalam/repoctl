import services.token_service as tokens
if False:
    selected_tokens = tokens

def login(user_id: str) -> str:
    return selected_tokens.issue_token(user_id)
