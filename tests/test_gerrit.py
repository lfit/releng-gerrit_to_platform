# SPDX-License-Identifier: Apache-2.0
##############################################################################
# Copyright (c) 2026 The Linux Foundation and others.
#
# All rights reserved. This program and the accompanying materials are made
# available under the terms of the Apache-2.0 license which accompanies this
# distribution, and is available at
# https://opensource.org/licenses/Apache-2.0
##############################################################################
"""Unit tests for the gerrit REST helpers."""

import json
import urllib.error
from configparser import NoSectionError
from typing import Any

import pytest

import gerrit_to_platform.gerrit  # type: ignore
from gerrit_to_platform.gerrit import (  # type: ignore
    get_merged_patchset,
    get_rest_base_url,
    is_change_readable,
    is_visibility_check_enabled,
)

CHANGE_URL = "https://gerrit.example.org/r/c/example/project/+/46421"
CHANGE_NUMBER = "46421"

# Three patch sets of one change, keyed by revision as Gerrit returns
# them.  MERGED is patch set 2; the change's current revision is 3.
FIRST = "1111111111111111111111111111111111111111"
MERGED = "2222222222222222222222222222222222222222"
CURRENT = "3333333333333333333333333333333333333333"
UNKNOWN = "9999999999999999999999999999999999999999"
CHANGE_DETAIL = {
    "_number": int(CHANGE_NUMBER),
    "current_revision": CURRENT,
    "revisions": {
        FIRST: {"_number": 1},
        MERGED: {"_number": 2},
        CURRENT: {"_number": 3},
    },
}


def _http_error(code: int) -> urllib.error.HTTPError:
    """Build an HTTPError with the given status code."""
    return urllib.error.HTTPError(
        url=f"https://gerrit.example.org/r/changes/{CHANGE_NUMBER}",
        code=code,
        msg="error",
        hdrs=None,  # type: ignore[arg-type]
        fp=None,
    )


def test_get_rest_base_url():
    """Base URL is everything before the /c/ component."""
    assert get_rest_base_url(CHANGE_URL) == "https://gerrit.example.org/r"
    assert (
        get_rest_base_url("https://gerrit.example.org/c/foo/+/1")
        == "https://gerrit.example.org"
    )
    assert (
        get_rest_base_url("https://gerrit.example.org/r/c/foo%2Fbar/+/12")
        == "https://gerrit.example.org/r"
    )


def test_get_rest_base_url_invalid():
    """Unexpected URL shapes return None."""
    assert get_rest_base_url("not-a-url") is None
    assert get_rest_base_url("ftp://gerrit.example.org/c/foo/+/1") is None
    assert get_rest_base_url("https://gerrit.example.org/r/12345") is None


def test_is_visibility_check_enabled_default(mocker):
    """The gate defaults to enabled when unconfigured."""
    mocker.patch(
        "gerrit_to_platform.gerrit.get_setting",
        side_effect=NoSectionError("gerrit"),
    )
    assert is_visibility_check_enabled() is True


def test_is_visibility_check_enabled_disabled(mocker):
    """Explicit falsy values disable the gate."""
    for value in ["false", "False", "no", "off", "0", " false "]:
        mocker.patch(
            "gerrit_to_platform.gerrit.get_setting",
            return_value=value,
        )
        assert is_visibility_check_enabled() is False


def test_is_visibility_check_enabled_truthy(mocker):
    """Any other configured value keeps the gate enabled."""
    for value in ["true", "yes", "on", "1", "anything"]:
        mocker.patch(
            "gerrit_to_platform.gerrit.get_setting",
            return_value=value,
        )
        assert is_visibility_check_enabled() is True


def test_is_change_readable_visible(mocker):
    """A 200 response reports the change as readable."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    urlopen = mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        return_value=mocker.MagicMock(),
    )
    assert is_change_readable(CHANGE_URL, CHANGE_NUMBER) is True
    request = urlopen.call_args[0][0]
    assert request.full_url == "https://gerrit.example.org/r/changes/46421"
    assert request.get_method() == "GET"


def test_is_change_readable_identifies_itself(mocker):
    """The probe names this tool instead of urllib's default agent."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    urlopen = mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        return_value=mocker.MagicMock(),
    )
    is_change_readable(CHANGE_URL, CHANGE_NUMBER)
    agent = urlopen.call_args[0][0].get_header("User-agent")
    assert agent == gerrit_to_platform.gerrit.USER_AGENT
    assert agent.startswith("gerrit_to_platform/")
    assert "urllib" not in agent.lower()


def test_is_change_readable_not_found(mocker):
    """A 404 response reports the change as unreadable."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        side_effect=_http_error(404),
    )
    assert is_change_readable(CHANGE_URL, CHANGE_NUMBER) is False


def test_is_change_readable_unexpected_status_fails_open(mocker):
    """Statuses other than 404 fail open."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    for code in [401, 403, 500, 503]:
        mocker.patch(
            "gerrit_to_platform.gerrit.urllib.request.urlopen",
            side_effect=_http_error(code),
        )
        assert is_change_readable(CHANGE_URL, CHANGE_NUMBER) is True


def test_is_change_readable_network_error_fails_open(mocker):
    """Network errors and timeouts fail open."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    for error in [
        urllib.error.URLError("connection refused"),
        OSError("timed out"),
    ]:
        mocker.patch(
            "gerrit_to_platform.gerrit.urllib.request.urlopen",
            side_effect=error,
        )
        assert is_change_readable(CHANGE_URL, CHANGE_NUMBER) is True


def test_is_change_readable_bad_url_fails_open(mocker):
    """An unparseable change URL skips the probe and fails open."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    urlopen = mocker.patch("gerrit_to_platform.gerrit.urllib.request.urlopen")
    assert is_change_readable("not-a-url", CHANGE_NUMBER) is True
    urlopen.assert_not_called()


def test_is_change_readable_bad_change_number_fails_open(mocker):
    """A non-numeric change number skips the probe and fails open."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=True,
    )
    urlopen = mocker.patch("gerrit_to_platform.gerrit.urllib.request.urlopen")
    assert is_change_readable(CHANGE_URL, "46421; rm -rf /") is True
    urlopen.assert_not_called()


def test_is_change_readable_disabled_skips_probe(mocker):
    """A disabled gate never touches the network."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=False,
    )
    urlopen = mocker.patch("gerrit_to_platform.gerrit.urllib.request.urlopen")
    assert is_change_readable(CHANGE_URL, CHANGE_NUMBER) is True
    urlopen.assert_not_called()


def _reply(mocker, body: bytes):
    """Patch urlopen to answer with ``body``; return the mock."""
    reply = mocker.MagicMock()
    reply.__enter__.return_value.read.return_value = body
    return mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        return_value=reply,
    )


def _gerrit_json(document: Any) -> bytes:
    """Encode a document as Gerrit does, behind its XSSI guard line."""
    return (")]}'\n" + json.dumps(document)).encode("utf-8")


def test_get_merged_patchset_matches_commit(mocker):
    """The patch set whose revision is the merged commit wins."""
    urlopen = _reply(mocker, _gerrit_json(CHANGE_DETAIL))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) == "2"
    request = urlopen.call_args[0][0]
    assert (
        request.full_url == "https://gerrit.example.org/r/changes/46421?o=ALL_REVISIONS"
    )
    assert request.get_header("User-agent") == gerrit_to_platform.gerrit.USER_AGENT


def test_get_merged_patchset_falls_back_to_current_revision(mocker):
    """A commit that is no revision of the change reports the current one."""
    _reply(mocker, _gerrit_json(CHANGE_DETAIL))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, UNKNOWN) == "3"


def test_get_merged_patchset_without_xssi_prefix(mocker):
    """A response lacking the guard line still parses."""
    _reply(mocker, json.dumps(CHANGE_DETAIL).encode("utf-8"))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) == "2"


@pytest.mark.parametrize(
    "document",
    [
        [],
        "text",
        {},
        {"revisions": []},
        {"revisions": {}, "current_revision": CURRENT},
        {"revisions": {MERGED: "2"}},
        {"revisions": {MERGED: {}}},
        {"revisions": {MERGED: {"_number": "2"}}},
        {"revisions": {MERGED: {"_number": 0}}},
        {"revisions": {MERGED: {"_number": -1}}},
        {"revisions": {MERGED: {"_number": True}}},
        {"revisions": {MERGED: {"_number": 2.5}}},
        {"revisions": {FIRST: {"_number": 1}}, "current_revision": 7},
    ],
)
def test_get_merged_patchset_unusable_document(mocker, document):
    """A document naming no usable patch set number yields None."""
    _reply(mocker, _gerrit_json(document))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) is None


@pytest.mark.parametrize(
    "body",
    [b"", b")]}'\n", b")]}'\n{not json", b"<html>login</html>", b"\xff\xfe"],
)
def test_get_merged_patchset_unparseable_response(mocker, body):
    """A response that is not JSON yields None instead of raising."""
    _reply(mocker, body)
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) is None


def test_get_merged_patchset_oversized_response(mocker):
    """A response past the size limit is refused unparsed."""
    limit = gerrit_to_platform.gerrit._MAX_RESPONSE_BYTES
    urlopen = _reply(mocker, b" " * (limit + 1))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) is None
    read = urlopen.return_value.__enter__.return_value.read
    assert read.call_args[0][0] == limit + 1


@pytest.mark.parametrize("code", [401, 403, 404, 500, 503])
def test_get_merged_patchset_http_error(mocker, code):
    """An HTTP error yields None instead of raising."""
    mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        side_effect=_http_error(code),
    )
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) is None


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
    ],
)
def test_get_merged_patchset_network_error(mocker, error):
    """A network failure yields None instead of raising."""
    mocker.patch(
        "gerrit_to_platform.gerrit.urllib.request.urlopen",
        side_effect=error,
    )
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) is None


def test_get_merged_patchset_bad_url(mocker):
    """An unparseable change URL makes no request."""
    urlopen = mocker.patch("gerrit_to_platform.gerrit.urllib.request.urlopen")
    assert get_merged_patchset("not-a-url", CHANGE_NUMBER, MERGED) is None
    urlopen.assert_not_called()


def test_get_merged_patchset_bad_change_number(mocker):
    """A non-numeric change number makes no request."""
    urlopen = mocker.patch("gerrit_to_platform.gerrit.urllib.request.urlopen")
    assert get_merged_patchset(CHANGE_URL, "12/../3", MERGED) is None
    urlopen.assert_not_called()


def test_get_merged_patchset_ignores_visibility_setting(mocker):
    """The lookup does not depend on the visibility gate's setting."""
    mocker.patch(
        "gerrit_to_platform.gerrit.is_visibility_check_enabled",
        return_value=False,
    )
    _reply(mocker, _gerrit_json(CHANGE_DETAIL))
    assert get_merged_patchset(CHANGE_URL, CHANGE_NUMBER, MERGED) == "2"


def test_module_reference():
    """The module exposes the expected public helpers."""
    assert callable(gerrit_to_platform.gerrit.is_change_readable)
    assert callable(gerrit_to_platform.gerrit.get_merged_patchset)
