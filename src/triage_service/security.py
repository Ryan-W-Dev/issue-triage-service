"""API keys and webhook signatures."""

import hashlib
import hmac
import secrets

KEY_PREFIX = "tsk_"


def generate_api_key() -> str:
    # 32 random bytes from the OS. The prefix makes a leaked key easy to recognise.
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    # A plain SHA-256 is enough here because the key is 256 bits of randomness, not a
    # human password: there is nothing to brute-force, so a slow hash such as bcrypt
    # would only add latency to every request.
    return hashlib.sha256(key.encode()).hexdigest()


def sign_payload(secret: str, body: bytes) -> str:
    """The value GitHub sends in X-Hub-Signature-256 for this body and secret."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def signature_is_valid(secret: str, body: bytes, signature: str | None) -> bool:
    if not secret or not signature:
        return False
    # compare_digest takes the same time whether the strings differ at the first
    # character or the last, so response timing does not leak the correct signature.
    return hmac.compare_digest(sign_payload(secret, body), signature)
