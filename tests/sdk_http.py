"""Route the SDK's HTTP into a test's recorder.

The CLI talks to operations.do through `operationsdo_sdk`, which sends with a `requests.Session`.
Tests that fake `requests.request` call this too, so the same recorder sees those calls — with the
session's headers (the credential the CLI chose), exactly as before.
"""

import requests


def route_sdk_http(monkeypatch, fake):
    def session_request(self, method, url, params=None, json=None, timeout=None, **_):
        return fake(method, url, headers=dict(self.headers), params=params, json=json, timeout=timeout)

    monkeypatch.setattr(requests.Session, "request", session_request)


def sdk_over(fake, client_id=None):
    """A real OperationsdoApiClient whose requests go to a test fake's get/post/put/delete.

    For fakes that stand in for the CLI's `Api` (they record `(method, path, body)`): commands now
    call named SDK methods (`api.sdk.gitlab.runners.state()`), and this turns those back into the
    calls the fake already understands — so the tests still pin paths and bodies.
    """
    from urllib.parse import urlencode

    from operationsdo_sdk import OperationsdoApiClient

    client = OperationsdoApiClient("http://fake.invalid", "ops_fake", client_id=client_id)

    def request(method, path, *, json_body=None, params=None, timeout=None):
        if method == "GET":  # the URL as the server sees it, query string included
            return fake.get(path + ("?" + urlencode(params) if params else ""))
        if method == "DELETE":
            return fake.delete(path + ("?" + urlencode(params) if params else ""))
        if method == "POST":
            # The SDK sends {} for a bodyless POST, as the CLI's old Api.post always did.
            return fake.post(path, json_body) if json_body else fake.post(path)
        return fake.put(path, json_body)

    client._transport.request = request
    return client


class FakeApiSdk:
    """Mixin for test fakes of the CLI's `Api`: gives them `client_id` and `sdk` like the real one."""

    client_id = None

    @property
    def sdk(self):
        return sdk_over(self, self.client_id)
