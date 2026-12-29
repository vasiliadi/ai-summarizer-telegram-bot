import importlib
import json
import logging
from urllib.parse import urljoin

import pytest
import requests
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

import config
from redaction import redact_event, redact_log, redact_text, redact_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/a/b", "https://example.com/a/b"),
        ("https://example.com/a?token=SECRET#SECRET", "https://example.com/a"),
        ("https://SECRET:SECRET@example.com:8443/a", "https://example.com:8443/a"),
        (
            "https://example.com/a;jsessionid=SECRET/b;v=SECRET",
            "https://example.com/a/b",
        ),
        ("https://[SECRET", "<malformed URL>"),
    ],
)
def test_redact_url_keeps_scheme_host_and_path(url, expected):
    """Test userinfo, path parameters, query and fragment are dropped, even from a malformed URL."""
    assert redact_url(url) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            'status code 400: {"error":"bad https://u:SECRET@e.com/a?t=SECRET"}',
            'status code 400: {"error":"bad https://e.com/a"}',
        ),
        (
            "Max retries exceeded with url: /bot123:SECRET/sendMessage?text=SECRET (x)",
            "Max retries exceeded with url: /bot<token>/sendMessage (x)",
        ),
        (
            "https://api.telegram.org/file/bot123:SEC-RET_/voice/file_1.oga",
            "https://api.telegram.org/file/bot<token>/voice/file_1.oga",
        ),
        ("no URL here; just text?", "no URL here; just text?"),
    ],
)
def test_redact_text(text, expected):
    """Test URLs and bot tokens inside library error text are redacted."""
    assert redact_text(text) == expected


def test_redact_text_drops_userinfo_from_a_rejected_netloc():
    """Test the password `urljoin` quotes in its own error is dropped."""
    with pytest.raises(ValueError, match="SECRET") as exc_info:
        urljoin("https://e.com/", "https://user:SECRET\u2100@h/a")

    redacted = redact_text(str(exc_info.value))

    assert redacted.startswith("netloc 'h' contains invalid characters")


def test_config_passes_the_redaction_hooks_to_sentry(mocker):
    """Test Sentry is initialized with both hooks; without them secrets leak silently."""
    mock_init = mocker.patch("sentry_sdk.init")

    importlib.reload(config)

    assert mock_init.call_args.kwargs["before_send"] is redact_event
    assert mock_init.call_args.kwargs["before_send_log"] is redact_log


@pytest.mark.parametrize(
    ("hooks", "leaks"),
    [
        ({}, True),
        ({"before_send": redact_event, "before_send_log": redact_log}, False),
    ],
)
def test_sentry_receives_no_url_secrets(mocker, hooks, leaks):
    """Test the exception, breadcrumbs and logs of a real client hold no secret.

    The client without hooks is the control: it does leak, so the test can tell.
    """
    # Built here: events quote this file's source lines, which must not match.
    marker = "marker".upper()
    sent = []

    class CollectingTransport(Transport):
        def capture_envelope(self, envelope):
            sent.extend(item.get_bytes().decode() for item in envelope.items)

    client = sentry_sdk.Client(
        dsn="https://key@o0.ingest.sentry.io/0",
        transport=CollectingTransport,
        integrations=[LoggingIntegration()],
        data_collection=config.SENTRY_DATA_COLLECTION,
        **hooks,
    )
    # Fails below `requests`, so the error text is real and no network is used.
    mocker.patch(
        "urllib3.util.connection.create_connection",
        side_effect=ConnectionRefusedError("refused"),
    )
    session = requests.Session()
    session.trust_env = False  # an environment proxy would change the error
    path = f"/bot123:{marker}/sendMessage"

    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.add_breadcrumb(
            type="http",
            data={
                "url.full": f"https://e.com{path}?t={marker}",
                "url.query": f"t={marker}",
            },
        )
        logging.getLogger("redaction_test").error("Failed: %s", f"https://e.com{path}")
        with pytest.raises(requests.ConnectionError) as exc_info:
            session.get(f"http://e.com{path}?t={marker}", timeout=1)
        scope.capture_exception(exc_info.value)
        client.flush()

    payload = json.dumps(sent)
    assert "Max retries exceeded" in payload
    assert "Failed: https://e.com/bot" in payload
    assert (marker in payload) is leaks
