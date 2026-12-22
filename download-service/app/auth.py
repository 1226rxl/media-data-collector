import os

from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer(auto_error=False)


def verify_api_key(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> None:
    from app.constants import is_standalone_mode

    if is_standalone_mode():
        expected = os.environ.get("STANDALONE_API_KEY") or os.environ.get("DOWNLOAD_API_KEY", "")
    else:
        expected = os.environ.get("DOWNLOAD_API_KEY", "")
    if not expected:
        raise HTTPException(status_code=500, detail="DOWNLOAD_API_KEY / STANDALONE_API_KEY 未配置")
    if not credentials or credentials.credentials != expected:
        raise HTTPException(status_code=401, detail="无效或缺失 API Key")
