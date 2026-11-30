
"""Password hashing and signed bearer tokens using Python's standard library."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from backend.app.config import settings
from backend.app.database import User, get_db

# Reads the 'Authorization: Bearer <token>' header the app sends with every request.
_bearer = HTTPBearer(auto_error=False)
# PBKDF2 repeats the hash 310,000 times so guessing passwords is very slow for an attacker.
_PASSWORD_ROUNDS = 310_000


def hash_password(password: str) -> str:
    """Hash a password with a random salt before storing it."""
    # A random salt per password, so two students with the same password get different hashes.
    salt = secrets.token_bytes(16)
    # PBKDF2 with SHA-256: the actual hashing.
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PASSWORD_ROUNDS)
    # Stored as algorithm$rounds$salt$hash; the real password is never stored.
    return f"pbkdf2_sha256${_PASSWORD_ROUNDS}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    """Check a typed password against the stored hash."""
    # Very old accounts made before hashing was added are still accepted once, then upgraded on sign-in.
    if not encoded.startswith("pbkdf2_sha256$"):
        return hmac.compare_digest(password.encode(), encoded.encode())
    try:
        # Split the stored value back into its parts.
        algorithm, rounds, salt, expected = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        # Hash the typed password the same way, with the same salt and rounds.
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(rounds))
        # compare_digest compares in constant time so timing can't leak the hash.
        return hmac.compare_digest(actual, _unb64(expected))
    except (ValueError, TypeError):
        return False


def is_password_hashed(encoded: str) -> bool:
    """Tell apart hashed passwords from any old plain ones."""
    return encoded.startswith("pbkdf2_sha256$")


def create_access_token(user: User) -> str:
    """Make a signed token that identifies the user for a while."""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    # What the token says: who the user is (sub), their role, when it was issued and when it expires.
    payload = {
        "sub": user.user_id,
        "role": user.role,
        "iat": now,
        "exp": now + int(timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES).total_seconds()),
    }
    # A token is header.payload.signature, the same layout as a standard JWT.
    unsigned = f"{_json_b64(header)}.{_json_b64(payload)}"
    # Sign it with the server's secret key, so nobody can change the role or user inside it.
    signature = hmac.new(settings.SECRET_KEY.encode(), unsigned.encode(), hashlib.sha256).digest()
    return f"{unsigned}.{_b64(signature)}"


def _b64(value: bytes) -> str:
    """URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
    """Reverse of _b64."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _json_b64(value: dict) -> str:
    """Encode a dictionary as base64 JSON."""
    return _b64(json.dumps(value, separators=(",", ":")).encode())


def _decode_token(token: str) -> dict:
    """Check a token's signature and expiry and return what is inside."""
    try:
        # Split the token into its three parts.
        header_part, payload_part, signature_part = token.split(".")
        unsigned = f"{header_part}.{payload_part}"
        # Re-sign the header and payload and check the signature matches.
        expected = hmac.new(settings.SECRET_KEY.encode(), unsigned.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(signature_part)):
            raise ValueError("Invalid signature")
        header = json.loads(_unb64(header_part))
        payload = json.loads(_unb64(payload_part))
        # Reject tokens that use another algorithm or have expired.
        if header.get("alg") != "HS256" or int(payload.get("exp", 0)) <= int(time.time()):
            raise ValueError("Expired or invalid token")
        return payload
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired access token", headers={"WWW-Authenticate": "Bearer"}) from exc


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """Find the signed-in user from the request's token."""
    # No token: the user must sign in first.
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
    payload = _decode_token(credentials.credentials)
    # The user must exist and must not be deactivated by the admin.
    user = db.query(User).filter(User.user_id == payload.get("sub"), User.is_active.is_(True)).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Account is unavailable", headers={"WWW-Authenticate": "Bearer"})
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    """Stop the request unless the user is an admin."""
    # Only admins get through; students get 403 Forbidden.
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user
