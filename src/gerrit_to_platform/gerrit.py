# SPDX-License-Identifier: Apache-2.0
##############################################################################
# Copyright (c) 2026 The Linux Foundation and others.
#
# All rights reserved. This program and the accompanying materials are made
# available under the terms of the Apache-2.0 license which accompanies this
# distribution, and is available at
# https://opensource.org/licenses/Apache-2.0
##############################################################################
"""Gerrit REST helpers: change visibility and merged patch set lookup.

The hooks this package handles run server-side with full visibility of
every change, including private ones.  The platform-side service
account does not share that visibility: private change refs are not
replicated to the mirrors, so any workflow dispatched for a private
change fails immediately (see issue #116).

The Gerrit hooks plugin does not pass ``--private``/``--wip`` flags to
the ``patchset-created`` hook, so the private state cannot be read from
the hook payload.  Instead, this module probes the change anonymously
over the Gerrit REST API.  Gerrit answers HTTP 404 for changes the
requester cannot see, which is exactly the condition that matters:
a change invisible to anonymous users is also invisible to the
platform-side account and its refs are absent from the mirror.

The probe fails open: any outcome other than a definitive 404 (network
error, timeout, unexpected status, unparseable change URL) allows the
dispatch to proceed, so a Gerrit REST outage can never block CI.

The ``change-merged`` hook has the opposite gap: it passes the merged
commit but not the number of the patch set that commit belongs to.
``get_merged_patchset`` reads that number over the same anonymous
REST API, and likewise never blocks a dispatch: when it cannot tell,
it returns None and the caller keeps its fallback.
"""

import json
import re
import time
import urllib.error
import urllib.request
from configparser import Error as ConfigParserError
from typing import Optional

from gerrit_to_platform import __version__
from gerrit_to_platform._logging import get_logger
from gerrit_to_platform.config import get_setting

log = get_logger(__name__)

# Seconds to wait for the Gerrit REST endpoint before failing open.
REQUEST_TIMEOUT = 10

# Sent with every REST request.  urllib's default ("Python-urllib/3.x")
# is refused with HTTP 403 by the bot filtering in front of some Gerrit
# servers, which the probe below would then read as "fail open".
USER_AGENT = f"gerrit_to_platform/{__version__}"

# Gerrit prefixes every JSON response with this line to defeat XSSI.
_XSSI_PREFIX = ")]}'"

# Upper bound on a change detail response.  A change's revision list
# is a few hundred bytes per patch set; anything near this size is not
# a response worth parsing inside a hook.
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

# Matches change URLs of the shape emitted by Gerrit hooks:
#     https://gerrit.example.org/r/c/example%2Fproject/+/12345
# Group 1 captures the REST base URL (everything before "/c/").
# The anchored "https?://" prefix also guarantees only http(s)
# schemes ever reach urlopen below.
_CHANGE_URL_RE = re.compile(r"^(https?://.+?)/c/.+/\+/\d+$")


def is_visibility_check_enabled() -> bool:
    """
    Indicate whether the change visibility gate is enabled.

    The gate is on by default.  Operators of Gerrit servers that do not
    allow anonymous REST read access (where every change would probe as
    404 and dispatching would stop entirely) can disable it in
    ``gerrit_to_platform.ini``::

        [gerrit]
        visibility_check = false

    Returns:
        bool: False only when the option is explicitly set to a falsy
            value (``false``, ``no``, ``off`` or ``0``), True otherwise.
    """
    try:
        value = get_setting("gerrit", "visibility_check")
    except ConfigParserError:
        return True

    if isinstance(value, str) and value.strip().lower() in (
        "false",
        "no",
        "off",
        "0",
    ):
        return False

    return True


def get_rest_base_url(change_url: str) -> Optional[str]:
    """
    Derive the Gerrit REST base URL from a change URL.

    Args:
        change_url (str): the change URL passed by the Gerrit hook,
            e.g. ``https://gerrit.example.org/r/c/project/+/12345``

    Returns:
        Optional[str]: the base URL (e.g.
            ``https://gerrit.example.org/r``) or None when the URL does
            not match the expected shape.
    """
    match = _CHANGE_URL_RE.match(change_url)
    if match:
        return match.group(1)
    return None


def _request(url: str) -> urllib.request.Request:
    """
    Build an anonymous GET request that identifies this tool.

    Args:
        url (str): the REST URL to request

    Returns:
        urllib.request.Request: the request, carrying ``USER_AGENT``
    """
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})


def is_change_readable(change_url: str, change_number: str) -> bool:
    """
    Best-effort probe of whether a change is readable platform-side.

    Performs an anonymous ``GET <base>/changes/<number>`` against the
    Gerrit server named in the change URL.  Gerrit responds 404 for
    changes the requester cannot see (private changes in particular),
    which mirrors what the platform-side service account and the
    replication mirror can access.

    The check fails open: only a definitive HTTP 404 reports the change
    as unreadable.  Network errors, timeouts, unexpected statuses and
    malformed URLs all return True so that dispatching continues as
    before this check existed.

    Args:
        change_url (str): the change URL passed by the Gerrit hook
        change_number (str): the change number extracted from the URL

    Returns:
        bool: False when Gerrit definitively reports the change as not
            visible, True otherwise.
    """
    if not is_visibility_check_enabled():
        log.debug("visibility check disabled by configuration")
        return True

    base_url = get_rest_base_url(change_url)
    if base_url is None:
        log.warning(
            "cannot derive REST base url from change_url=%s; skipping visibility check",
            change_url,
        )
        return True

    if not change_number.isdigit():
        log.warning(
            "invalid change_number=%r; skipping visibility check",
            change_number,
        )
        return True

    url = f"{base_url}/changes/{change_number}"
    started = time.monotonic()
    try:
        # Scheme is constrained to http(s) by _CHANGE_URL_RE above.
        with urllib.request.urlopen(  # nosec B310
            _request(url), timeout=REQUEST_TIMEOUT
        ):
            pass
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if exc.code == 404:
            log.info(
                "change_number=%s is not visible anonymously (HTTP 404) elapsed_ms=%d",
                change_number,
                elapsed_ms,
            )
            return False
        log.warning(
            "visibility check for change_number=%s returned "
            "unexpected HTTP %d; failing open elapsed_ms=%d",
            change_number,
            exc.code,
            elapsed_ms,
        )
        return True
    except (urllib.error.URLError, OSError) as exc:
        log.warning(
            "visibility check for change_number=%s failed (%s); "
            "failing open elapsed_ms=%d",
            change_number,
            exc,
            int((time.monotonic() - started) * 1000),
        )
        return True

    log.debug(
        "change_number=%s is visible anonymously elapsed_ms=%d",
        change_number,
        int((time.monotonic() - started) * 1000),
    )
    return True


def _patchset_from_change(change: object, commit: str) -> Optional[str]:
    """
    Pick the merged patch set's number out of a change detail document.

    Args:
        change (object): the parsed ``GET /changes/<number>`` response
        commit (str): the merged commit, as the hook reported it

    Returns:
        Optional[str]: the number of the patch set whose revision is
            ``commit``, else of the change's current revision, else
            None when the document names neither.
    """
    if not isinstance(change, dict):
        return None
    revisions = change.get("revisions")
    if not isinstance(revisions, dict):
        return None

    for revision in (commit, change.get("current_revision")):
        entry = revisions.get(revision) if isinstance(revision, str) else None
        number = entry.get("_number") if isinstance(entry, dict) else None
        # bool is an int subclass; a patch set number is never one.
        if isinstance(number, int) and not isinstance(number, bool) and number > 0:
            return str(number)
    return None


def get_merged_patchset(
    change_url: str, change_number: str, commit: str
) -> Optional[str]:
    """
    Look up the number of the patch set a merged commit belongs to.

    The ``change-merged`` hook passes the merged commit but no patch
    set number.  This asks Gerrit, anonymously, for the change's
    revisions (``GET <base>/changes/<number>?o=ALL_REVISIONS``) and
    returns the number of the one matching ``commit``.  When no
    revision matches, it returns the current revision's number: the
    submit strategies that rewrite the commit (rebase, cherry-pick)
    record the result as a new patch set, which is then the current
    one.

    A merged change is always public, so the anonymous request works
    wherever anonymous REST read access is allowed.  The lookup never
    raises: a malformed URL or change number, a network error, a
    timeout, an HTTP error or an unexpected response all return None,
    so the caller can fall back and the dispatch goes ahead.

    Args:
        change_url (str): the change URL passed by the Gerrit hook
        change_number (str): the change number extracted from the URL
        commit (str): the merged commit SHA passed by the Gerrit hook

    Returns:
        Optional[str]: the patch set number, or None when it could not
            be established.
    """
    base_url = get_rest_base_url(change_url)
    if base_url is None:
        log.warning(
            "cannot derive REST base url from change_url=%s; merged patch set unknown",
            change_url,
        )
        return None

    if not change_number.isdigit():
        log.warning(
            "invalid change_number=%r; merged patch set unknown",
            change_number,
        )
        return None

    url = f"{base_url}/changes/{change_number}?o=ALL_REVISIONS"
    started = time.monotonic()
    try:
        # Scheme is constrained to http(s) by _CHANGE_URL_RE above.
        with urllib.request.urlopen(  # nosec B310
            _request(url), timeout=REQUEST_TIMEOUT
        ) as reply:
            body = reply.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError("response exceeds the size limit")
        text = body.decode("utf-8")
        if text.startswith(_XSSI_PREFIX):
            text = text[len(_XSSI_PREFIX) :]
        patchset = _patchset_from_change(json.loads(text), commit)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # HTTPError is a URLError; JSONDecodeError and
        # UnicodeDecodeError are ValueErrors.
        log.warning(
            "merged patch set lookup for change_number=%s failed (%s) elapsed_ms=%d",
            change_number,
            exc,
            int((time.monotonic() - started) * 1000),
        )
        return None

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if patchset is None:
        log.warning(
            "merged patch set lookup for change_number=%s found no "
            "revision for commit=%s elapsed_ms=%d",
            change_number,
            commit,
            elapsed_ms,
        )
        return None

    log.debug(
        "change_number=%s commit=%s is patchset=%s elapsed_ms=%d",
        change_number,
        commit,
        patchset,
        elapsed_ms,
    )
    return patchset
