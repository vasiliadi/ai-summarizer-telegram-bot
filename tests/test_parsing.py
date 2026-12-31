import http.server
import logging
import threading
import traceback

import pytest
from curl_cffi import CurlOpt
from curl_cffi.requests import exceptions as curl_errors
from tavily.errors import TimeoutError as TavilyTimeoutError
from tenacity import RetryError

from config import (
    BLOCK_DETECTOR_MODEL_ID,
    OPENROUTER_APP_TITLE,
    OPENROUTER_APP_URL,
    OPENROUTER_DECISIONS_URL,
)
from exceptions import WebParseError
from parsing import (
    BlockedPageDetector,
    ExaBackend,
    TavilyBackend,
    UrlResolver,
    WebParser,
)
from utils import pin_public_url

PINS = {CurlOpt.RESOLVE: ["*:443:93.184.216.34"], CurlOpt.PROXY: ""}
NO_DEADLINE = 1e9

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_parser(mocker, detector=None):
    """Return (parser, mock_exa_client, mock_tavily_client).

    Injects a stub resolver that passes the URL through unchanged, and by
    default a detector that blocks nothing, so the orchestration tests never
    touch the network.
    """
    mock_exa = mocker.MagicMock()
    mock_tavily = mocker.MagicMock()
    resolver = mocker.Mock()
    resolver.resolve.side_effect = lambda url: url
    if detector is None:
        detector = mocker.Mock()
        detector.is_blocked.return_value = False
    parser = WebParser(
        ExaBackend(mock_exa),
        TavilyBackend(mock_tavily),
        resolver,
        detector,
    )
    return parser, mock_exa, mock_tavily


# ---------------------------------------------------------------------------
# WebParser orchestration tests
# ---------------------------------------------------------------------------


def test_parse_url_returns_exa_content(mocker):
    """Test parse returns Exa's text and does not call Tavily on success."""
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="Hello world.")],
    )

    result = parser.parse("https://example.com")

    assert result.text == "Hello world."
    assert result.prefix == "🌐"
    mock_exa.get_contents.assert_called_once_with(
        urls=["https://example.com"],
        text={"verbosity": "compact"},
        max_age_hours=0,
    )
    mock_tavily.extract.assert_not_called()


def test_parse_url_falls_back_to_tavily_when_exa_has_no_results(mocker, caplog):
    """Test parse falls back to Tavily when Exa returns no results."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "From Tavily."}],
        "failed_results": [],
    }

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = parser.parse("https://example.com")

    assert result.text == "From Tavily."
    assert result.prefix == "🕸️"
    assert mock_exa.get_contents.call_count == 2
    mock_tavily.extract.assert_called_once_with(
        urls=["https://example.com"],
        format="markdown",
    )
    assert "Exa parsing backend failed, falling back to Tavily" in caplog.text


def test_parse_url_falls_back_to_tavily_on_exa_empty_content(mocker):
    """Test parse falls back to Tavily when Exa returns empty content."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="   ")],
    )
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "From Tavily."}],
        "failed_results": [],
    }

    result = parser.parse("https://example.com")

    assert result.text == "From Tavily."
    assert result.prefix == "🕸️"


def test_parse_url_retries_exa_empty_then_succeeds(mocker):
    """Test parse retries a transient empty Exa result and returns content."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.side_effect = [
        mocker.Mock(results=[]),
        mocker.Mock(results=[mocker.Mock(text="Hello world.")]),
    ]

    result = parser.parse("https://example.com")

    assert result.text == "Hello world."
    assert result.prefix == "🌐"
    assert mock_exa.get_contents.call_count == 2
    mock_tavily.extract.assert_not_called()


def test_parse_url_tavily_fallback_retries_timeout_then_succeeds(mocker):
    """Test parse's Tavily fallback retries a transient timeout then succeeds."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mock_tavily.extract.side_effect = [
        TavilyTimeoutError("Request timed out after 30 seconds."),
        {
            "results": [{"url": "https://example.com", "raw_content": "From Tavily."}],
            "failed_results": [],
        },
    ]

    result = parser.parse("https://example.com")

    assert result.text == "From Tavily."
    assert result.prefix == "🕸️"
    assert mock_tavily.extract.call_count == 2


def test_parse_url_raises_when_both_backends_fail(mocker, caplog):
    """Test parse raises WebParseError when both Exa and Tavily fail."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mock_tavily.extract.return_value = {"results": [], "failed_results": []}

    with (
        caplog.at_level(logging.WARNING, logger="parsing"),
        pytest.raises(WebParseError, match="Both parsing backends failed") as exc_info,
    ):
        parser.parse("https://example.com")

    assert "Exa parsing backend failed, falling back to Tavily" in caplog.text
    assert "Tavily fallback backend also failed" in caplog.text
    assert mock_exa.get_contents.call_count == 2
    assert isinstance(exc_info.value.__cause__, WebParseError)


SECRET_URL = "https://user:s3cr3t@example.com/a?token=s3cr3t#s3cr3t"


@pytest.mark.parametrize(
    ("exa_text", "tavily_response", "blocked"),
    [
        (
            None,
            {
                "results": [],
                "failed_results": [
                    {"url": SECRET_URL, "error": f"Failed to fetch {SECRET_URL}"},
                ],
            },
            False,
        ),
        ("", {"results": [{"raw_content": ""}]}, False),
        ("text", {"results": [{"raw_content": "text"}]}, True),
    ],
    ids=["no results", "empty content", "block page"],
)
def test_parse_url_failure_carries_no_url_secrets(
    mocker,
    caplog,
    exa_text,
    tavily_response,
    blocked,
):
    """Test the exception chain and the logs, both sent to Sentry, hold no secret."""
    mocker.patch("time.sleep")
    detector = mocker.Mock()
    detector.is_blocked.return_value = blocked
    parser, mock_exa, mock_tavily = _make_parser(mocker, detector)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[] if exa_text is None else [mocker.Mock(text=exa_text)],
    )
    mock_tavily.extract.return_value = tavily_response

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(WebParseError) as exc_info,
    ):
        parser.parse(SECRET_URL)

    chain = "".join(traceback.format_exception(exc_info.value))
    assert "https://example.com/a" in chain
    assert "s3cr3t" not in chain
    assert "s3cr3t" not in caplog.text


@pytest.mark.parametrize(
    "outcome",
    ["blocked", "blocked redirect", "resolved", "too many", "request error"],
)
def test_resolve_logs_carry_no_url_secrets(mocker, caplog, outcome):
    """Test every way a resolution can end logs the URLs without their secrets."""
    mocker.patch("time.sleep")
    target = "https://user:s3cr3t@example.org/b?token=s3cr3t"
    pins = {
        "blocked": [None],
        "blocked redirect": [PINS, None],
    }.get(outcome)
    mocker.patch(
        "parsing.pin_public_url",
        side_effect=pins,
        return_value=PINS,
    )
    targets = {
        "resolved": [target, None],
        "request error": curl_errors.ConnectionError("dropped"),
    }.get(outcome)
    mocker.patch.object(
        UrlResolver,
        "_redirect_target",
        side_effect=targets,
        return_value=target,
    )

    with caplog.at_level(logging.DEBUG, logger="parsing"):
        UrlResolver().resolve(SECRET_URL)

    assert "https://example.com/a" in caplog.text
    assert "s3cr3t" not in caplog.text


def test_resolve_redacts_the_traceback_of_a_malformed_redirect(mocker, caplog):
    """Test the password `urljoin` quotes when it rejects a Location is not logged."""
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    location = "https://user:s3cr3t\u2100@example.org/b"
    _patch_get(mocker, return_value=_response(mocker, 302, location))

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = UrlResolver().resolve("https://example.com/a")

    assert result == "https://example.com/a"
    assert "contains invalid characters under NFKC normalization" in caplog.text
    assert "s3cr3t" not in caplog.text


@pytest.mark.parametrize("probability", [0.9, None], ids=["flagged", "failed"])
def test_block_detector_logs_carry_no_url_secrets(mocker, caplog, probability):
    """Test the detector logs the URL without its secrets."""
    response = mocker.Mock()
    response.json.return_value = {"answers": {"blocked": {"noul": probability}}}
    mocker.patch("parsing.requests.post", return_value=response)

    with caplog.at_level(logging.DEBUG, logger="parsing"):
        BlockedPageDetector("key").is_blocked("text", SECRET_URL)

    assert "https://example.com/a" in caplog.text
    assert "s3cr3t" not in caplog.text


def test_parse_url_raises_when_tavily_fallback_returns_empty_content(mocker, caplog):
    """Test parse raises WebParseError when the Tavily fallback returns empty content."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "   "}],
        "failed_results": [],
    }

    with (
        caplog.at_level(logging.WARNING, logger="parsing"),
        pytest.raises(WebParseError, match="Both parsing backends failed") as exc_info,
    ):
        parser.parse("https://example.com")

    assert "Tavily returned empty content for" in caplog.text
    mock_tavily.extract.assert_called_once()
    assert isinstance(exc_info.value.__cause__, WebParseError)


def test_parse_url_falls_back_when_tavily_times_out(mocker, caplog):
    """Test parse raises combined failure when the Tavily fallback keeps timing out."""
    mocker.patch("time.sleep")
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mock_tavily.extract.side_effect = TavilyTimeoutError(
        "Request timed out after 30 seconds.",
    )

    with (
        caplog.at_level(logging.WARNING, logger="parsing"),
        pytest.raises(WebParseError, match="Both parsing backends failed") as exc_info,
    ):
        parser.parse("https://example.com")

    assert mock_tavily.extract.call_count == 2
    assert "Tavily fallback backend also failed" in caplog.text
    assert isinstance(exc_info.value.__cause__, RetryError)


def test_parse_url_propagates_non_retryable_exa_error(mocker):
    """Test parse lets non-retryable Exa errors propagate without trying Tavily."""
    parser, mock_exa, mock_tavily = _make_parser(mocker)
    mock_exa.get_contents.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        parser.parse("https://example.com")

    mock_exa.get_contents.assert_called_once()
    mock_tavily.extract.assert_not_called()


def test_parse_resolves_url_before_extracting(mocker):
    """Test parse resolves the URL via the injected resolver before calling backends."""
    mock_exa = mocker.MagicMock()
    mock_tavily = mocker.MagicMock()
    resolver = mocker.Mock()
    resolver.resolve.return_value = "https://example.com/final"
    detector = mocker.Mock()
    detector.is_blocked.return_value = False
    parser = WebParser(
        ExaBackend(mock_exa),
        TavilyBackend(mock_tavily),
        resolver,
        detector,
    )
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="Hi.")],
    )

    result = parser.parse("https://example.com/start")

    assert result.text == "Hi."
    resolver.resolve.assert_called_once_with("https://example.com/start")
    mock_exa.get_contents.assert_called_once_with(
        urls=["https://example.com/final"],
        text={"verbosity": "compact"},
        max_age_hours=0,
    )


# ---------------------------------------------------------------------------
# pin_public_url tests
# ---------------------------------------------------------------------------


def test_is_public_returns_false_for_missing_hostname():
    """pin_public_url returns None when the URL has no hostname."""
    assert pin_public_url("https:///path", NO_DEADLINE) is None


@pytest.mark.parametrize(
    "url",
    ["gopher://example.com:25/_HELO", "ftp://example.com/", "file:///etc/passwd"],
)
def test_is_public_rejects_non_http_schemes(mocker, url):
    """pin_public_url returns None for any scheme other than http(s)."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("93.184.216.34", 0))],
    )
    assert pin_public_url(url, NO_DEADLINE) is None


def test_is_public_returns_true_for_public_ip(mocker):
    """pin_public_url pins the address when the hostname resolves to a public IP."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("93.184.216.34", 0))],
    )
    assert pin_public_url("https://example.com/article", NO_DEADLINE) == PINS


def test_is_public_returns_false_for_private_ip(mocker):
    """pin_public_url returns None when the hostname resolves to a private IP."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("192.168.1.1", 0))],
    )
    assert pin_public_url("https://internal.example.com/", NO_DEADLINE) is None


def test_is_public_returns_false_for_loopback(mocker):
    """pin_public_url returns None for localhost."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("127.0.0.1", 0))],
    )
    assert pin_public_url("http://localhost/admin", NO_DEADLINE) is None


def test_is_public_returns_false_for_link_local(mocker):
    """pin_public_url returns None for cloud metadata endpoint."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("169.254.169.254", 0))],
    )
    assert (
        pin_public_url("http://169.254.169.254/latest/meta-data/", NO_DEADLINE) is None
    )


def test_is_public_returns_false_when_dns_fails(mocker):
    """pin_public_url returns None when DNS resolution raises OSError."""
    mocker.patch("utils.socket.getaddrinfo", side_effect=OSError("NXDOMAIN"))
    assert pin_public_url("https://nonexistent.invalid/", NO_DEADLINE) is None


def test_is_public_returns_false_on_invalid_idna_hostname(mocker):
    """pin_public_url returns None when getaddrinfo raises UnicodeError (bad IDNA label)."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        side_effect=UnicodeError("label empty or too long"),
    )
    assert pin_public_url("http://" + "a" * 64 + ".com/", NO_DEADLINE) is None


def test_is_public_returns_false_when_any_addr_is_private(mocker):
    """pin_public_url returns None if any resolved address is private (dual-stack)."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[
            (None, None, None, None, ("93.184.216.34", 0)),
            (None, None, None, None, ("10.0.0.1", 0)),
        ],
    )
    assert pin_public_url("https://example.com/", NO_DEADLINE) is None


@pytest.mark.parametrize(
    ("url", "port"),
    [
        ("http://example.com/", 80),
        ("https://example.com./", 443),
        ("https://example.com:8443/", 8443),
        ("http://example.com:0/", 0),
    ],
)
def test_pin_public_url_pins_every_address_on_the_url_port(mocker, url, port):
    """pin_public_url lists all checked addresses, IPv6 bracketed, for the URL's port."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[
            (None, None, None, None, ("2606:4700::1111", 0, 0, 0)),
            (None, None, None, None, ("93.184.216.34", 0)),
        ],
    )
    assert pin_public_url(url, NO_DEADLINE) == {
        CurlOpt.RESOLVE: [f"*:{port}:[2606:4700::1111],93.184.216.34"],
        CurlOpt.PROXY: "",
    }


@pytest.mark.parametrize(
    ("address", "public"),
    [("64:ff9b::a9fe:a9fe", False), ("64:ff9b::5db8:d822", True)],
    ids=["169.254.169.254", "93.184.216.34"],
)
def test_pin_public_url_checks_the_ipv4_inside_a_nat64_address(mocker, address, public):
    """pin_public_url judges a NAT64 address by the IPv4 address it leads to."""
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, (address, 0, 0, 0))],
    )
    assert (pin_public_url("https://example.com/", NO_DEADLINE) is not None) is public


def test_pin_public_url_looks_up_an_absolute_hostname_unchanged(mocker):
    """pin_public_url keeps the trailing dot, so no DNS search suffix is tried."""
    lookup = mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("93.184.216.34", 0))],
    )

    assert pin_public_url("https://example.com./", NO_DEADLINE) == PINS
    assert lookup.call_args.args[0] == "example.com."


@pytest.mark.parametrize("url", ["https://./", "https://../", "http://localhost./"])
def test_pin_public_url_rejects_dotted_local_or_empty_hosts(url):
    """pin_public_url still refuses dot-only hosts and an absolute localhost."""
    assert pin_public_url(url, NO_DEADLINE) is None


def test_pin_public_url_rejects_an_invalid_port():
    """pin_public_url returns None for a port outside the valid range."""
    assert pin_public_url("https://example.com:99999/", NO_DEADLINE) is None


# ---------------------------------------------------------------------------
# UrlResolver.resolve tests
# ---------------------------------------------------------------------------


def _patch_get(mocker, **kwargs):
    session = mocker.patch(
        "parsing.requests.Session",
    ).return_value.__enter__.return_value
    session.get = mocker.Mock(**kwargs)
    return session.get


def _response(mocker, status_code=200, location=None):
    headers = {"location": location} if location else {}
    return mocker.Mock(status_code=status_code, headers=headers)


def test_resolve_follows_redirects_hop_by_hop(mocker):
    """Test resolve follows each hop itself, resolving relative locations."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    # proxy_rotation() reads config.PROXIES, which python-dotenv backfills from the
    # developer's real .env (conftest.py never sets PROXY) — patch it so the
    # test result does not depend on what happens to be in that file.
    mocker.patch("utils.PROXIES", [])
    responses = [
        _response(mocker, 301, "https://t.example.com/x"),
        _response(mocker, 302, "/final"),
        _response(mocker, 200),
    ]
    mock_get = _patch_get(mocker, side_effect=responses)

    result = resolver.resolve("https://example.com/start")

    assert result == "https://t.example.com/final"
    assert [c.args[0] for c in mock_get.call_args_list] == [
        "https://example.com/start",
        "https://t.example.com/x",
        "https://t.example.com/final",
    ]
    assert all(c.kwargs["allow_redirects"] is False for c in mock_get.call_args_list)
    assert all(c.kwargs["stream"] is True for c in mock_get.call_args_list)
    for response in responses:
        response.close.assert_called_once_with()


def test_resolve_returns_original_when_no_redirect(mocker):
    """Test resolve returns the input unchanged when there is no redirect."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    _patch_get(mocker, return_value=_response(mocker, 200))

    assert resolver.resolve("https://example.com/article") == (
        "https://example.com/article"
    )


def test_resolve_stops_at_a_redirect_without_location(mocker):
    """Test resolve treats a redirect status with no Location as the destination."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    _patch_get(mocker, return_value=_response(mocker, 302))

    assert resolver.resolve("https://example.com/a") == "https://example.com/a"


def test_resolve_gives_up_on_a_redirect_loop(mocker, caplog):
    """Test resolve returns the original URL once the request cap is reached."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mock_get = _patch_get(
        mocker,
        side_effect=lambda *_a, **_k: _response(mocker, 302, "https://example.com/b"),
    )

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = resolver.resolve("https://example.com/a")

    assert result == "https://example.com/a"
    assert mock_get.call_count == UrlResolver._MAX_REQUESTS
    assert "Too many redirects" in caplog.text


def test_resolve_falls_back_to_original_on_error(mocker, caplog):
    """Test resolve returns the original URL once every attempt has dropped."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    sleep = mocker.patch("parsing.time.sleep")
    mock_get = _patch_get(mocker, side_effect=curl_errors.SSLError("dropped"))

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = resolver.resolve("https://example.com/article")

    assert result == "https://example.com/article"
    assert mock_get.call_count == UrlResolver._ATTEMPTS
    assert sleep.call_count == UrlResolver._ATTEMPTS - 1
    # Only the last attempt carries a traceback.
    assert ["Traceback" in r.getMessage() for r in caplog.records] == [
        False,
        False,
        True,
    ]


@pytest.mark.parametrize(
    "error",
    [
        curl_errors.ReadTimeout("slow"),
        curl_errors.ConnectTimeout("slow"),
        ValueError("bad Location"),
    ],
    ids=["read-timeout", "connect-timeout", "not-a-request-error"],
)
def test_resolve_does_not_retry_timeouts_or_other_errors(mocker, error):
    """Test only a dropped connection is retried: a timeout or a bug fails once."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    sleep = mocker.patch("parsing.time.sleep")
    mock_get = _patch_get(mocker, side_effect=error)

    assert resolver.resolve("https://example.com/a") == "https://example.com/a"
    assert mock_get.call_count == 1
    sleep.assert_not_called()


def test_resolve_retries_a_failed_request_through_the_next_proxy(mocker):
    """Test a dropped request is retried via another proxy, not the one that failed."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch(
        "utils.PROXIES",
        ["https://a:1@p1.example:1", "https://a:1@p2.example:1"],
    )
    mocker.patch("parsing.time.sleep")
    mock_get = _patch_get(
        mocker,
        side_effect=[
            curl_errors.ProxyError("proxy refused"),
            _response(mocker, 302, "https://example.com/final"),
            _response(mocker, 200),
        ],
    )

    result = resolver.resolve("https://example.com/start")

    assert result == "https://example.com/final"
    first, second, _ = (c.kwargs["proxy"] for c in mock_get.call_args_list)
    assert first != second


def test_resolve_retry_resumes_from_the_last_good_hop(mocker):
    """Test a retry after a mid-chain error does not request earlier hops again."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mocker.patch("parsing.time.sleep")
    mock_get = _patch_get(
        mocker,
        side_effect=[
            _response(mocker, 302, "https://example.com/mid"),
            curl_errors.ConnectionError("reset"),
            _response(mocker, 302, "https://example.com/final"),
            _response(mocker, 200),
        ],
    )

    result = resolver.resolve("https://example.com/start")

    assert result == "https://example.com/final"
    assert [c.args[0] for c in mock_get.call_args_list] == [
        "https://example.com/start",
        "https://example.com/mid",
        "https://example.com/mid",
        "https://example.com/final",
    ]


def test_resolve_keeps_the_last_good_hop_when_attempts_run_out(mocker):
    """Test resolve passes on the last hop that passed the guard after all retries."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mocker.patch("parsing.time.sleep")
    _patch_get(
        mocker,
        side_effect=[
            _response(mocker, 302, "https://example.com/mid"),
            *[curl_errors.SSLError("dropped")] * UrlResolver._ATTEMPTS,
        ],
    )

    assert resolver.resolve("https://example.com/start") == "https://example.com/mid"


@pytest.mark.parametrize(
    ("side_effect", "public", "expected"),
    [
        (
            lambda m: [_response(m, 302, "https://example.com/mid"), ValueError("x")],
            True,
            ("https://example.com/mid", True),
        ),
        (
            lambda m: [_response(m, 302, "https://example.com/mid"), _response(m)],
            True,
            ("https://example.com/mid", False),
        ),
        (
            lambda m: [_response(m, 302, "http://10.0.0.1/")],
            False,
            ("https://example.com/start", False),
        ),
    ],
    ids=["request-error", "completed", "blocked-hop"],
)
def test_resolution_flags_only_a_request_error_as_interrupted(
    mocker,
    side_effect,
    public,
    expected,
):
    """Test `interrupted` is set by a request error, not by a finished or blocked chain."""
    resolver = UrlResolver()
    mocker.patch(
        "parsing.pin_public_url",
        side_effect=lambda u, _deadline: (
            PINS if public or "10.0.0.1" not in u else None
        ),
    )
    mocker.patch("utils.PROXIES", [])
    _patch_get(mocker, side_effect=side_effect(mocker))

    result = resolver.resolution("https://example.com/start")

    assert (result.url, result.interrupted) == expected


def test_resolve_passes_proxy_when_configured(mocker):
    """Test resolve forwards a configured proxy to requests.get."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", ["https://user:pass@proxy.com:1234"])
    mock_get = _patch_get(mocker, return_value=_response(mocker))

    resolver.resolve("https://example.com/article")

    assert mock_get.call_args.kwargs["proxy"] == "https://user:pass@proxy.com:1234"


def test_resolve_omits_proxy_when_none_configured(mocker):
    """Test resolve passes proxy=None when no proxy is set."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mock_get = _patch_get(mocker, return_value=_response(mocker))

    resolver.resolve("https://example.com/article")

    assert mock_get.call_args.kwargs["proxy"] is None


def test_resolve_connects_only_to_the_checked_addresses(mocker, monkeypatch):
    """Test real curl uses each hop's pinned address, not DNS or an environment proxy."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            first = len(hosts) == 1
            self.send_response(302 if first else 200)
            if first:
                self.send_header("Location", f"http://second.invalid:{port}/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    hosts = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    mocker.patch(
        "utils.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("127.0.0.1", 0))],
    )
    mocker.patch("utils._is_global", return_value=True)
    mocker.patch("utils.PROXIES", [])
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # .invalid never resolves, so only the pinned address can answer.
        result = UrlResolver().resolution(f"http://first.invalid:{port}/")
    finally:
        server.shutdown()
        server.server_close()

    assert (result.url, result.interrupted) == (f"http://second.invalid:{port}/", False)
    assert hosts == [f"first.invalid:{port}", f"second.invalid:{port}"]


def test_resolution_reports_a_dns_timeout_as_interrupted(mocker, caplog):
    """Test a first lookup that hits the deadline is transient and sends nothing."""
    mocker.patch("parsing.pin_public_url", side_effect=curl_errors.Timeout("dns"))
    session = mocker.patch("parsing.requests.Session")

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = UrlResolver().resolution(SECRET_URL)

    assert (result.url, result.interrupted) == (SECRET_URL, True)
    assert "s3cr3t" not in caplog.text
    session.assert_not_called()


def test_resolve_pins_each_hop_to_its_own_addresses(mocker):
    """Test a redirect hop is requested with its own pins, not the previous hop's."""
    final_pins = {CurlOpt.RESOLVE: ["*:443:93.184.216.35"], CurlOpt.PROXY: ""}
    mocker.patch(
        "parsing.pin_public_url",
        side_effect=lambda u, _deadline: final_pins if "b.example" in u else PINS,
    )
    mocker.patch("utils.PROXIES", [])
    session = mocker.patch(
        "parsing.requests.Session",
    ).return_value.__enter__.return_value
    responses = iter(
        [_response(mocker, 302, "https://b.example/final"), _response(mocker)],
    )
    used = []

    def get(*_args, **_kwargs):
        used.append(session.curl_options)
        return next(responses)

    session.get.side_effect = get

    assert UrlResolver().resolve("https://a.example/x") == "https://b.example/final"
    assert used == [
        {**PINS, CurlOpt.TIMEOUT_MS: mocker.ANY},
        {**final_pins, CurlOpt.TIMEOUT_MS: mocker.ANY},
    ]


def test_resolve_does_not_pin_through_a_proxy(mocker):
    """Test a proxied request carries no pins: the wildcard could match the proxy."""
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", ["https://user:pass@proxy.com:443"])
    session = mocker.patch(
        "parsing.requests.Session",
    ).return_value.__enter__.return_value
    session.get.return_value = _response(mocker)

    UrlResolver().resolve("https://example.com/article")

    assert session.curl_options == {CurlOpt.TIMEOUT_MS: mocker.ANY}


def test_resolve_passes_its_timeout(mocker):
    """Test resolve bounds the request with a timeout."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mock_get = _patch_get(mocker, return_value=_response(mocker))

    resolver.resolve("https://example.com/article")

    assert mock_get.call_args.kwargs["timeout"] == 10


def test_resolve_blocks_non_public_initial_url(mocker, caplog):
    """Test resolve returns the original URL without fetching for a private host."""
    resolver = UrlResolver()
    mocker.patch(
        "parsing.pin_public_url",
        side_effect=lambda u, _deadline: None if u == "http://192.168.1.1/" else PINS,
    )
    mock_get = _patch_get(mocker)

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = resolver.resolve("http://192.168.1.1/")

    assert result == "http://192.168.1.1/"
    mock_get.assert_not_called()
    assert "Blocked non-public URL" in caplog.text


def test_resolve_never_requests_a_private_redirect_hop(mocker, caplog):
    """Test a redirect to a private host is refused before that host is requested."""
    resolver = UrlResolver()
    metadata = "http://169.254.169.254/latest/meta-data/"
    mocker.patch(
        "parsing.pin_public_url",
        side_effect=lambda u, _deadline: None if u == metadata else PINS,
    )
    mocker.patch("utils.PROXIES", [])
    mock_get = _patch_get(
        mocker,
        return_value=_response(mocker, 302, metadata),
    )

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = resolver.resolve("https://example.com/start")

    assert result == "https://example.com/start"
    assert [c.args[0] for c in mock_get.call_args_list] == ["https://example.com/start"]
    assert "Blocked redirect to non-public host" in caplog.text


def test_resolve_keeps_the_last_good_hop_when_a_later_one_fails(mocker, caplog):
    """Test a failing hop returns the last target that passed the guard."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    _patch_get(
        mocker,
        side_effect=[
            _response(mocker, 301, "https://news.example.com/article"),
            RuntimeError("timeout"),
        ],
    )

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = resolver.resolve("https://t.example.com/abc")

    assert result == "https://news.example.com/article"
    assert "Could not resolve redirects" in caplog.text


def test_resolve_requotes_a_non_ascii_location(mocker):
    """Test a Location with raw non-ASCII characters and spaces is percent-encoded."""
    resolver = UrlResolver()
    mocker.patch("parsing.pin_public_url", return_value=PINS)
    mocker.patch("utils.PROXIES", [])
    mock_get = _patch_get(
        mocker,
        side_effect=[_response(mocker, 302, "/статья/my article"), _response(mocker)],
    )

    result = resolver.resolve("https://example.com/start")

    assert (
        result
        == "https://example.com/%D1%81%D1%82%D0%B0%D1%82%D1%8C%D1%8F/my%20article"
    )
    assert mock_get.call_args.args == (result,)


# ---------------------------------------------------------------------------
# Block-page detection
# ---------------------------------------------------------------------------


def test_parse_url_keeps_exa_content_when_not_blocked(mocker):
    """Test parse returns Exa's text when the detector passes it."""
    detector = mocker.Mock()
    detector.is_blocked.return_value = False
    parser, mock_exa, mock_tavily = _make_parser(mocker, detector)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="Hello world.")],
    )

    result = parser.parse("https://example.com")

    assert result.text == "Hello world."
    assert result.prefix == "🌐"
    detector.is_blocked.assert_called_once_with("Hello world.", "https://example.com")
    mock_tavily.extract.assert_not_called()


def test_parse_url_falls_back_to_tavily_on_block_page(mocker, caplog):
    """Test a block page falls back to Tavily without re-running Exa."""
    mock_sleep = mocker.patch("time.sleep")
    detector = mocker.Mock()
    detector.is_blocked.side_effect = [True, False]
    parser, mock_exa, mock_tavily = _make_parser(mocker, detector)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="App unavailable in your region.")],
    )
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "From Tavily."}],
        "failed_results": [],
    }

    with caplog.at_level(logging.WARNING, logger="parsing"):
        result = parser.parse("https://example.com")

    assert result.text == "From Tavily."
    assert result.prefix == "🕸️"
    mock_exa.get_contents.assert_called_once()
    mock_sleep.assert_not_called()
    assert "Exa returned a block page for https://example.com" in caplog.text
    assert detector.is_blocked.call_args_list == [
        mocker.call("App unavailable in your region.", "https://example.com"),
        mocker.call("From Tavily.", "https://example.com"),
    ]


def test_parse_url_rejects_tavily_block_page(mocker, caplog):
    """Test a block page from the fallback fails the parse, not summarized."""
    detector = mocker.Mock()
    detector.is_blocked.return_value = True
    parser, mock_exa, mock_tavily = _make_parser(mocker, detector)
    mock_exa.get_contents.return_value = mocker.Mock(results=[])
    mocker.patch("time.sleep")
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "Just a moment..."}],
        "failed_results": [],
    }

    with (
        caplog.at_level(logging.WARNING, logger="parsing"),
        pytest.raises(WebParseError, match="Both parsing backends failed"),
    ):
        parser.parse("https://example.com")

    assert "Tavily returned a block page for https://example.com" in caplog.text


def test_parse_url_fails_when_both_backends_return_block_pages(mocker):
    """Test block pages from both backends fail the parse with one fetch each."""
    mock_sleep = mocker.patch("time.sleep")
    detector = mocker.Mock()
    detector.is_blocked.return_value = True
    parser, mock_exa, mock_tavily = _make_parser(mocker, detector)
    mock_exa.get_contents.return_value = mocker.Mock(
        results=[mocker.Mock(text="Access Denied")],
    )
    mock_tavily.extract.return_value = {
        "results": [{"url": "https://example.com", "raw_content": "Access Denied"}],
        "failed_results": [],
    }

    with pytest.raises(WebParseError, match="Both parsing backends failed"):
        parser.parse("https://example.com")

    mock_exa.get_contents.assert_called_once()
    mock_tavily.extract.assert_called_once()
    mock_sleep.assert_not_called()


def _decisions_response(mocker, noul):
    response = mocker.Mock()
    response.json.return_value = {
        "model": "typesafe/jev-1.13-20260917",
        "answers": {"blocked": {"type": "noul", "noul": noul}},
    }
    return response


def test_is_blocked_asks_jev_with_the_page_as_state(mocker):
    """Test is_blocked posts one noul question over the whole page."""
    mock_post = mocker.patch(
        "parsing.requests.post",
        return_value=_decisions_response(mocker, 0.02),
    )

    assert not BlockedPageDetector("key").is_blocked("Page.", "https://e.com")

    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert args == (OPENROUTER_DECISIONS_URL,)
    assert kwargs["timeout"] == 30
    assert kwargs["headers"] == {
        "Authorization": "Bearer key",
        "HTTP-Referer": OPENROUTER_APP_URL,
        "X-Title": OPENROUTER_APP_TITLE,
    }
    body = kwargs["json"]
    assert body["model"] == BLOCK_DETECTOR_MODEL_ID
    assert body["state"] == "Page."
    question = body["questions"]["blocked"]
    assert question["type"] == "noul"
    assert question["instructions"]
    assert set(question["criteria"]) == {"true", "false"}


def test_is_blocked_true_at_threshold_logs_probability(mocker, caplog):
    """Test is_blocked flags a probability at the threshold and logs it."""
    mocker.patch(
        "parsing.requests.post",
        return_value=_decisions_response(mocker, 0.5),
    )
    detector = BlockedPageDetector("key")

    with caplog.at_level(logging.WARNING, logger="parsing"):
        assert detector.is_blocked("Access Denied", "https://e.com")

    assert "JEV flagged https://e.com as a block page (p=0.50)" in caplog.text


def _http_error(mocker):
    response = mocker.Mock()
    response.raise_for_status.side_effect = RuntimeError("502 Bad Gateway")
    return {"return_value": response}


def _malformed(mocker):
    response = mocker.Mock()
    response.json.return_value = {"error": "no answers"}
    return {"return_value": response}


@pytest.mark.parametrize(
    "failure",
    [
        lambda mocker: {"side_effect": RuntimeError("boom")},
        _http_error,
        _malformed,
    ],
    ids=["network", "http_error", "malformed"],
)
def test_is_blocked_fails_open(mocker, caplog, failure):
    """Test any detector failure is logged and treated as not blocked."""
    mocker.patch("parsing.requests.post", **failure(mocker))

    with caplog.at_level(logging.WARNING, logger="parsing"):
        assert not BlockedPageDetector("key").is_blocked("Page.", "https://e.com")

    assert "Block-page check failed for https://e.com" in caplog.text


def test_is_blocked_caps_state_at_max_chars(mocker):
    """Test is_blocked sends only the first 20 000 characters of the page to JEV."""
    mock_post = mocker.patch(
        "parsing.requests.post",
        return_value=_decisions_response(mocker, 0.02),
    )

    BlockedPageDetector("key").is_blocked("a" * 20000 + "tail", "https://e.com")

    assert mock_post.call_args.kwargs["json"]["state"] == "a" * 20000
