"""Rules shared by the HTTP clients of the providers."""

import requests


def refuse_redirect(response: requests.Response) -> None:
    """Raises on a 3xx reply.

    The clients send `allow_redirects=False`: the registry confirmed one URL, and
    a redirect would carry the prompts to another one. Without this check a 3xx
    would pass for a success, because `raise_for_status` raises from 400 on.

    Raises:
        requests.HTTPError: With the status only, not the target, which the
            server controls.
    """
    if 300 <= response.status_code < 400:
        response.close()
        raise requests.HTTPError(
            f"{response.status_code}: the server redirected the request; "
            "redirects are not followed.",
            response=response,
        )
