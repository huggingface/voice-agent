"""Local HF credential lookup and actionable, non-retryable authentication errors."""

import os
from pathlib import Path
from urllib.parse import urlsplit


LOGIN_HELP = ("Sign in to Hugging Face with `uvx hf auth login`, then run "
              "`uvx hf-voice-agent` again. You can also set HF_TOKEN.")
HOSTED_HF_VOICE = "https://hkbax8u9qwedr1uv.endpoints.huggingface.cloud"


class AuthenticationError(ConnectionError):
    """Credentials or endpoint access need user action, not automatic retries."""


def hf_token(url: str = HOSTED_HF_VOICE) -> str | None:
    """Use explicit HF_TOKEN anywhere; saved HF login only on secure HF endpoints."""
    if token := os.environ.get("HF_TOKEN", "").strip():
        return token
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    if parsed.scheme not in {"https", "wss"} or not (
        host == "endpoints.huggingface.cloud" or host.endswith(".endpoints.huggingface.cloud")
    ):
        return None
    cache = Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache").expanduser()
    home = Path(os.environ.get("HF_HOME") or cache / "huggingface").expanduser()
    path = Path(os.environ.get("HF_TOKEN_PATH") or home / "token").expanduser()
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def requires_hf_token(url: str) -> bool:
    """Only require HF login for this app's default hosted HTTP service.

    Custom HTTP/WebSocket services may allow anonymous access. Direct WebSocket
    URLs can also contain their own short-lived connection credential.
    """
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    return parsed.scheme in {"http", "https"} and host == urlsplit(HOSTED_HF_VOICE).hostname


def require_hf_token(url: str, token: str | None) -> None:
    if requires_hf_token(url) and not (token or "").strip():
        raise AuthenticationError(LOGIN_HELP)


def check_auth_status(status: int, url: str) -> None:
    """Check status before reading a body: auth gateways can return HTML, not JSON."""
    if status not in {401, 403}:
        return
    host = (urlsplit(url).hostname or "").rstrip(".")
    if host == "endpoints.huggingface.cloud" or host.endswith(".endpoints.huggingface.cloud"):
        reason = "rejected your credentials" if status == 401 else "denied access to this endpoint"
        hint = ("Run `uvx hf auth login` and check that your token/account can access the endpoint. "
                "HF_TOKEN overrides the saved login; update or unset it and restart if it is set.")
        raise AuthenticationError(f"HF-voice {reason} (HTTP {status}). {hint}")
    raise AuthenticationError(
        f"The voice endpoint rejected authentication or access (HTTP {status}). "
        "Check that endpoint's credentials and access settings. HF_TOKEN supplies the bearer token if needed.")
