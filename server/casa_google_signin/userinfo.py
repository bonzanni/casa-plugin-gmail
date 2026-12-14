"""Whose grant it is: the signed-in address, from Google's OpenID userinfo
endpoint.

A plugin whose scopes include `openid` and `userinfo.email` passes
`account_email` as its `PluginConfig.identity`. A plugin without those scopes
asks its own product instead.
"""
from __future__ import annotations

import json
import urllib.request

from . import records
from .errors import RefreshRetryable

USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def account_email(credentials, *, timeout: float = 15.0) -> str:
    """The verified address the just-refreshed `credentials` were granted
    by, stripped and lower-cased; "" when the answer carries no address or
    Google does not call it verified.

    Every failure to get an answer, a 401 or 403 included, raises
    RefreshRetryable: the access token has just been made, so a refusal here
    says nothing about the refresh token behind it. The error carries the
    failure's text (its type when it says nothing), not the failure.
    """
    request = urllib.request.Request(
        USERINFO_URL, headers={"Authorization": f"Bearer {credentials.token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read())
        email = body.get("email")
        verified = body.get("email_verified")
    except Exception as exc:
        raise RefreshRetryable(str(exc) or type(exc).__name__) from None
    if not isinstance(email, str) or verified is not True:
        return ""
    return records.normalise(email)
