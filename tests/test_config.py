"""test_config.py

Credentials of MongoDB: each connection URI needs only those of its own user.
"""

import pytest

from mongotle.config import mongo_settings


@pytest.mark.parametrize(
    ("missing", "uri", "other"), [("ROOT", "admin_uri", "app_uri"), ("APP", "app_uri", "admin_uri")]
)
def test_only_the_credentials_of_the_user_are_required(monkeypatch, missing, uri, other):

    for user in ("ROOT", "APP"):
        monkeypatch.setenv(f"MONGO_{user}_USERNAME", user.lower())
        monkeypatch.setenv(f"MONGO_{user}_PASSWORD", "p@ss")

    monkeypatch.delenv(f"MONGO_{missing}_PASSWORD")

    assert "p%40ss" in getattr(mongo_settings(), other)
    with pytest.raises(RuntimeError, match=f"MONGO_{missing}_PASSWORD"):
        getattr(mongo_settings(), uri)
