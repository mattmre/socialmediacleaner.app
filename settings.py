"""
Shared settings loader for the Twitter Nuclear Waste Removal pipeline.

All scripts import configuration from this module. It reads ``config.json``
from the project root and optionally overrides values with environment
variables so that secrets never need to be committed to version control.
"""
import json
import os
from pathlib import Path

# Resolve config.json relative to this file so it works regardless of cwd.
CONFIG_PATH = Path(__file__).parent / "config.json"


def load_config() -> dict:
    """Load the project configuration, merging file settings with env overrides.

    Reads ``config.json`` first, then checks a predefined set of environment
    variables.  When an env var is present and non-empty its value replaces
    the corresponding key inside the nested config dict.  This allows CI or
    Docker environments to inject secrets without touching the JSON file.

    Returns:
        dict: The full configuration dictionary with all sections
            (``twitter_api``, ``ollama``, ``opensearch``, ``claude``, etc.).

    Raises:
        FileNotFoundError: If ``config.json`` does not exist next to this file.
        json.JSONDecodeError: If ``config.json`` contains invalid JSON.
    """
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    # Map environment variable names to their (section, key) location inside
    # the config dict.  Only non-empty env values will override the file.
    env_map = {
        "TWITTER_API_KEY": ("twitter_api", "api_key"),
        "TWITTER_API_SECRET": ("twitter_api", "api_secret"),
        "TWITTER_ACCESS_TOKEN": ("twitter_api", "access_token"),
        "TWITTER_ACCESS_SECRET": ("twitter_api", "access_secret"),
        "TWITTER_BEARER_TOKEN": ("twitter_api", "bearer_token"),
        "OLLAMA_URL": ("ollama", "url"),
        "OLLAMA_MODEL": ("ollama", "model"),
        "OPENSEARCH_URL": ("opensearch", "url"),
        "OPENSEARCH_USER": ("opensearch", "username"),
        "OPENSEARCH_PASS": ("opensearch", "password"),
        "ANTHROPIC_API_KEY": ("claude", "api_key"),
        "CLAUDE_MODEL": ("claude", "model"),
    }

    for env_var, (section, key) in env_map.items():
        val = os.environ.get(env_var)
        if val:
            config[section][key] = val

    return config


def get_twitter_auth(config: dict):
    """Build an OAuth1 authentication object for Twitter API write operations.

    Write endpoints (e.g. tweet deletion) require OAuth 1.0a user-context
    authentication, which needs all four credentials: API key, API secret,
    access token, and access secret.

    Args:
        config: The full configuration dictionary as returned by
            :func:`load_config`.

    Returns:
        requests_oauthlib.OAuth1: A ready-to-use auth object that can be
        passed directly to ``requests.delete()`` or ``requests.post()``.

    Raises:
        RuntimeError: If the API key or access token is missing/empty.
    """
    # Lazy import so projects that only need read access (Bearer token) do
    # not require requests_oauthlib to be installed.
    from requests_oauthlib import OAuth1
    api = config["twitter_api"]
    if not api["api_key"] or not api["access_token"]:
        raise RuntimeError(
            "Twitter API credentials not set. "
            "Fill them in config.json or set env vars: "
            "TWITTER_API_KEY, TWITTER_API_SECRET, TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET"
        )
    return OAuth1(api["api_key"], api["api_secret"], api["access_token"], api["access_secret"])


def get_bearer_headers(config: dict) -> dict:
    """Build HTTP headers for Twitter API v2 read-only (app-context) access.

    Bearer token auth is simpler than OAuth1 and is sufficient for endpoints
    that only read public data (e.g. user timeline lookup).

    Args:
        config: The full configuration dictionary as returned by
            :func:`load_config`.

    Returns:
        dict: A headers dictionary containing the ``Authorization`` header
        with the Bearer token.

    Raises:
        RuntimeError: If the bearer token is missing/empty.
    """
    token = config["twitter_api"]["bearer_token"]
    if not token:
        raise RuntimeError(
            "Twitter Bearer token not set. "
            "Fill it in config.json or set env var TWITTER_BEARER_TOKEN"
        )
    return {"Authorization": f"Bearer {token}"}
