"""The orchestration credentials must never reach the droplet's env file."""

from operations.config import LOCAL_ONLY_KEYS, flatten_to_env


def test_do_token_is_local_only():
    assert "DO_API_TOKEN" in LOCAL_ONLY_KEYS
    assert "DIGITALOCEAN_ACCESS_TOKEN" in LOCAL_ONLY_KEYS


def test_do_token_is_not_uploaded():
    env = flatten_to_env({
        "DO_API_TOKEN": "dop_v1_secret",
        "DIGITALOCEAN_ACCESS_TOKEN": "dop_v1_other",
        "GITLAB_TOKEN": "glpat-secret",
        "SQLALCHEMY_DATABASE_URI": "postgresql://keep/me",
    })
    assert "dop_v1_secret" not in env
    assert "dop_v1_other" not in env
    assert "glpat-secret" not in env
    assert "SQLALCHEMY_DATABASE_URI=postgresql://keep/me" in env


def test_gitlab_management_key_is_not_uploaded():
    assert "OPERATIONS_GITLAB_API_KEY" in LOCAL_ONLY_KEYS
    assert "ops_gitlab" not in flatten_to_env({"OPERATIONS_GITLAB_API_KEY": "ops_gitlab_key"})
