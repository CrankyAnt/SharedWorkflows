#!/usr/bin/env python3
"""Upload a selected asset and release notes of a published GitHub release to Nexus Mods.

    python3 nexus_release.py upload --plan FILE [--repository OWNER/NAME] [--github-api-url URL] [--nexus-api-url URL] [--summary FILE]

Reads ``parts['nexus-release']`` from the plan JSON written by ``release.py plan``, fetches the published non-draft
GitHub release and its asset using ``GITHUB_TOKEN`` (``contents: read``), and uploads the asset as a new version of
the configured file slot on the Nexus Mods v3 REST API using ``NEXUSMODS_API_KEY``.

Before uploading, checks existing file versions and mod changelogs on Nexus Mods:
- When the derived version already exists, skips file upload and version creation.
- Posts the GitHub release notes as a plain-text changelog, one line per list item or paragraph and without the release
  verification section that ``release.py`` appends, only when non-empty and absent for that version.
- When both already exist, exits 0 without writing.

Assets up to 100 MiB use single-part upload (``POST /uploads`` with 32-char hex ``md5``, then ``PUT`` with
``Content-Type: application/octet-stream``, ``Content-Length``, base64 ``Content-MD5`` and ``Content-Disposition``).
Larger assets use multipart upload (``POST /uploads/multipart``, part ``PUT`` requests with
``Content-Type: application/octet-stream`` and ``Content-Length``, and completion ``POST`` with
``Content-Type: application/xml``). The Nexus Mods v3 OpenAPI specification omits ``Content-Type`` on storage ``PUT``
requests, while Nexus Mods storage signs ``content-type`` as ``application/octet-stream``. Non-idempotent writes
(version creation and changelog submission) are never retried blindly within one run.

Exit codes: 0 on success, 1 on operational failure, 2 on unreadable or invalid plan input.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

PART_FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(PART_FOLDER))
import plan  # noqa: E402
from changelog import plain_text  # noqa: E402
from release import repository_notes  # noqa: E402

PART = "nexus-release"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_NEXUS_API_URL = "https://api.nexusmods.com/v3"
USER_AGENT = "CrankyAnt-SharedWorkflows/nexus-release"
SINGLE_PART_LIMIT = 100 * 1024 * 1024  # 100 MiB
DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB
API_TIMEOUT = 60
UPLOAD_TIMEOUT = 300
READ_RETRY_ATTEMPTS = 3
READ_RETRY_BACKOFF = 1.0
TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
POLL_INITIAL_DELAY = 2.0
POLL_BACKOFF_FACTOR = 1.5
POLL_MAX_DELAY = 30.0
POLL_MAX_ATTEMPTS = 60
CHANGELOG_PAGE_SIZE = 100
MAX_PAGES = 1000
CHANGELOG_MAX_LENGTH = 65535
DESCRIPTION_MAX_LENGTH = 255
CATEGORIES = frozenset({"main", "optional", "miscellaneous"})

VERSION_RE = re.compile(r"^[a-zA-Z0-9.-]{1,50}\Z")
MOD_ID_RE = re.compile(r"^[0-9]+\Z")
UNSAFE_FILENAME_RE = re.compile(r'["\r\n\x00/\\]')


class _NoAutoContentTypeHTTPHandler(urllib.request.HTTPHandler):
    def http_request(self, request):
        request = super().http_request(request)
        if request.unredirected_hdrs.get("Content-type") == "application/x-www-form-urlencoded" and not request.headers.get("Content-type"):
            request.unredirected_hdrs.pop("Content-type", None)
        return request


class _NoAutoContentTypeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_request(self, request):
        request = super().https_request(request)
        if request.unredirected_hdrs.get("Content-type") == "application/x-www-form-urlencoded" and not request.headers.get("Content-type"):
            request.unredirected_hdrs.pop("Content-type", None)
        return request


def _open_without_auto_content_type(request: urllib.request.Request, *, timeout: float):
    """Open ``request`` without urllib's automatic ``application/x-www-form-urlencoded`` header."""
    opener = urllib.request.build_opener(_NoAutoContentTypeHTTPHandler(), _NoAutoContentTypeHTTPSHandler())
    return opener.open(request, timeout=timeout)


class NexusReleaseError(Exception):
    """Operational failure during Nexus Mods release upload."""


def redact(text: str, secret: str) -> str:
    """Remove any occurrence of ``secret`` from diagnostic text."""
    return text.replace(secret, "[REDACTED]") if secret else text


def derive_version(tag: str) -> str:
    """Strip at most one leading ``v`` from ``tag`` and validate against Nexus Mods' version format."""
    version = tag.removeprefix("v")
    if not VERSION_RE.fullmatch(version):
        raise NexusReleaseError(
            f"the derived Nexus Mods version `{version}` (from tag `{tag}`) must be 1 to 50 characters matching `^[a-zA-Z0-9.-]+$`."
        )
    return version


def _is_loopback_http(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")


def validate_presigned_url(url: str, api_url: str) -> str:
    """Ensure a presigned storage URL uses HTTPS (or loopback HTTP during local stand-in runs) without embedded credentials."""
    parsed = urllib.parse.urlsplit(url)
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise NexusReleaseError("Nexus Mods returned an invalid presigned upload URL.")
    if parsed.scheme == "https":
        return url
    if _is_loopback_http(api_url) and _is_loopback_http(url):
        return url
    raise NexusReleaseError("Nexus Mods returned a non-HTTPS presigned upload URL.")


def _error_detail(error: urllib.error.HTTPError, secret: str) -> str:
    try:
        raw = error.read(4096)
    except OSError:
        return ""
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        document = json.loads(text)
    except ValueError:
        excerpt = text
    else:
        if isinstance(document, dict):
            parts = [str(document[key]).strip() for key in ("title", "detail", "message") if isinstance(document.get(key), str) and document[key].strip()]
            excerpt = ": ".join(dict.fromkeys(parts)) if parts else text
        else:
            excerpt = text
    excerpt = " ".join(excerpt.split())
    if len(excerpt) > 300:
        excerpt = excerpt[:297] + "..."
    return redact(excerpt, secret)


def _github_request(method: str, url: str, token: str | None, *, what: str) -> tuple[int, object]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method=method)  # noqa: S310 - caller-supplied API host
    for attempt in range(1, READ_RETRY_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as response:  # noqa: S310
                text = response.read().decode("utf-8")
                return response.status, json.loads(text) if text else None
        except urllib.error.HTTPError as error:
            code = error.code
            detail = _error_detail(error, token or "")
            error.close()
            if code == 404:
                return 404, None
            if code in TRANSIENT_STATUSES and attempt < READ_RETRY_ATTEMPTS:
                time.sleep(READ_RETRY_BACKOFF * attempt)
                continue
            raise NexusReleaseError(f"{what} failed: HTTP {code}" + (f" ({detail})" if detail else "") + ".") from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            if attempt < READ_RETRY_ATTEMPTS:
                time.sleep(READ_RETRY_BACKOFF * attempt)
                continue
            reason = redact(str(getattr(error, "reason", error)), token or "")
            raise NexusReleaseError(f"{what} failed: {reason}.") from error
    raise NexusReleaseError(f"{what} failed: exhausted retries.")


class _AssetRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_loopback_http: bool) -> None:
        self.allow_loopback_http = allow_loopback_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        valid_scheme = target.scheme == "https" or (self.allow_loopback_http and _is_loopback_http(newurl))
        if not valid_scheme or not target.netloc or target.username is not None or target.password is not None:
            raise NexusReleaseError("GitHub redirected the asset download to an invalid URL.")
        return urllib.request.Request(newurl, headers={"Accept": "application/octet-stream", "User-Agent": USER_AGENT})  # noqa: S310


def fetch_github_release(repository_url: str, tag: str, asset_name: str, token: str | None) -> tuple[int, dict, str]:
    """Read the published, non-draft GitHub release for ``tag`` and locate the uploaded asset."""
    what = f"reading the published GitHub release for tag `{tag}`"
    status, document = _github_request("GET", f"{repository_url}/releases/tags/{urllib.parse.quote(tag, safe='')}", token, what=what)
    if status == 404 or not isinstance(document, dict):
        raise NexusReleaseError(f"no published non-draft GitHub release exists for tag `{tag}`.")
    if document.get("draft") is not False:
        raise NexusReleaseError(f"the GitHub release for tag `{tag}` is still a draft.")
    release_id = document.get("id")
    if type(release_id) is not int or document.get("tag_name") != tag:
        raise NexusReleaseError(f"{what} failed: GitHub did not confirm the release identity.")
    body = document.get("body")
    release_notes = body if isinstance(body, str) else ""

    assets_what = f"listing assets of GitHub release `{tag}` ({release_id})"
    matched: dict | None = None
    for page in range(1, MAX_PAGES + 1):
        a_status, listed = _github_request("GET", f"{repository_url}/releases/{release_id}/assets?per_page=100&page={page}", token, what=assets_what)
        if a_status == 404 or not isinstance(listed, list):
            raise NexusReleaseError(f"{assets_what} failed: GitHub returned no asset list.")
        for item in listed:
            if isinstance(item, dict) and item.get("name") == asset_name and item.get("state") == "uploaded" and type(item.get("id")) is int:
                matched = item
                break
        if matched is not None or len(listed) < 100:
            break
    if matched is None:
        raise NexusReleaseError(f"the published GitHub release for tag `{tag}` has no uploaded asset `{asset_name}`.")
    return release_id, matched, release_notes


def download_github_asset(repository_url: str, asset_id: int, target: Path, token: str | None) -> tuple[int, bytes, str]:
    """Stream the exact GitHub release asset bytes to ``target`` and return ``(size_bytes, md5_digest, md5_hex)``."""
    url = f"{repository_url}/releases/assets/{asset_id}"
    headers = {"Accept": "application/octet-stream", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT}
    req = urllib.request.Request(url, headers=headers)  # noqa: S310
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_AssetRedirect(_is_loopback_http(repository_url)))
    what = f"downloading GitHub asset `{target.name}` ({asset_id})"
    for attempt in range(1, READ_RETRY_ATTEMPTS + 1):
        digest = hashlib.md5()  # noqa: S324 - required by Nexus Mods POST /uploads since 2026-12-01
        size = 0
        try:
            with opener.open(req, timeout=UPLOAD_TIMEOUT) as response, target.open("wb") as output:
                while chunk := response.read(DOWNLOAD_CHUNK_SIZE):
                    output.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            return size, digest.digest(), digest.hexdigest()
        except urllib.error.HTTPError as error:
            code = error.code
            detail = _error_detail(error, token or "")
            error.close()
            if code in TRANSIENT_STATUSES and attempt < READ_RETRY_ATTEMPTS:
                time.sleep(READ_RETRY_BACKOFF * attempt)
                continue
            raise NexusReleaseError(f"{what} failed: HTTP {code}" + (f" ({detail})" if detail else "") + ".") from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            if attempt < READ_RETRY_ATTEMPTS:
                time.sleep(READ_RETRY_BACKOFF * attempt)
                continue
            reason = redact(str(getattr(error, "reason", error)), token or "")
            raise NexusReleaseError(f"{what} failed: {reason}.") from error
    raise NexusReleaseError(f"{what} failed: exhausted retries.")


class NexusClient:
    """Direct HTTP client for the Nexus Mods v3 REST API and S3 presigned upload URLs."""

    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key

    def _api_request(self, method: str, path: str, *, what: str, body: dict | None = None, retry_transient: bool = False) -> object:
        url = f"{self.api_url}{path}"
        headers = {"apikey": self.api_key, "Accept": "application/json", "User-Agent": USER_AGENT}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method == "POST":
            payload = b""
            headers["Content-Length"] = "0"
        attempts = READ_RETRY_ATTEMPTS if retry_transient else 1
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(url, data=payload, headers=headers, method=method)  # noqa: S310
            try:
                with _open_without_auto_content_type(req, timeout=API_TIMEOUT) as response:
                    text = response.read().decode("utf-8")
                    return json.loads(text) if text else None
            except urllib.error.HTTPError as error:
                code = error.code
                detail = _error_detail(error, self.api_key)
                error.close()
                if retry_transient and code in TRANSIENT_STATUSES and attempt < attempts:
                    time.sleep(READ_RETRY_BACKOFF * attempt)
                    continue
                raise NexusReleaseError(f"{what} failed: HTTP {code}" + (f" ({detail})" if detail else "") + ".") from error
            except (urllib.error.URLError, OSError, ValueError) as error:
                if retry_transient and attempt < attempts:
                    time.sleep(READ_RETRY_BACKOFF * attempt)
                    continue
                reason = redact(str(getattr(error, "reason", error)), self.api_key)
                raise NexusReleaseError(f"{what} failed: {reason}.") from error
        raise NexusReleaseError(f"{what} failed: exhausted retries.")

    def _s3_request(self, method: str, url: str, *, what: str, data: object, headers: dict[str, str]) -> dict[str, str]:
        safe_url = validate_presigned_url(url, self.api_url)
        full_headers = {"User-Agent": USER_AGENT, **headers}
        req = urllib.request.Request(safe_url, data=data, headers=full_headers, method=method)  # type: ignore[arg-type]  # noqa: S310
        try:
            with _open_without_auto_content_type(req, timeout=UPLOAD_TIMEOUT) as response:
                response.read()
                return {name.lower(): value for name, value in response.headers.items()}
        except urllib.error.HTTPError as error:
            code = error.code
            detail = _error_detail(error, self.api_key)
            error.close()
            raise NexusReleaseError(f"{what} failed: HTTP {code}" + (f" ({detail})" if detail else "") + ".") from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            reason = redact(str(getattr(error, "reason", error)), self.api_key)
            raise NexusReleaseError(f"{what} failed: {reason}.") from error

    def version_exists(self, file_id: str, version: str) -> bool:
        what = f"checking existing Nexus Mods versions for file `{file_id}`"
        doc = self._api_request("GET", f"/mod-files/{urllib.parse.quote(file_id, safe='')}/versions", what=what, retry_transient=True)
        data = doc.get("data") if isinstance(doc, dict) else None
        versions = data.get("versions") if isinstance(data, dict) else None
        if not isinstance(versions, list):
            raise NexusReleaseError(f"{what} failed: unexpected response structure.")
        return any(isinstance(item, dict) and item.get("version") == version for item in versions)

    def changelog_exists(self, mod_id: str, version: str) -> bool:
        what = f"checking existing Nexus Mods changelogs for mod `{mod_id}`"
        for page in range(1, MAX_PAGES + 1):
            query = urllib.parse.urlencode({"page": page, "page_size": CHANGELOG_PAGE_SIZE})
            doc = self._api_request("GET", f"/mods/{mod_id}/changelogs?{query}", what=what, retry_transient=True)
            items = doc.get("data") if isinstance(doc, dict) else None
            meta = doc.get("meta") if isinstance(doc, dict) else None
            if not isinstance(items, list) or not isinstance(meta, dict):
                raise NexusReleaseError(f"{what} failed: unexpected response structure.")
            total_count = meta.get("total_count")
            page_size = meta.get("page_size")
            if type(total_count) is not int or total_count < 0 or type(page_size) is not int or page_size <= 0:
                raise NexusReleaseError(f"{what} failed: unexpected pagination metadata.")
            for item in items:
                if (
                    isinstance(item, dict)
                    and item.get("version") == version
                    and isinstance(item.get("entries"), list)
                    and bool(item["entries"])
                ):
                    return True
            if not items or page * page_size >= total_count:
                return False
        raise NexusReleaseError(f"{what} failed: changelog pagination exceeded {MAX_PAGES} pages.")

    def upload_single_part(self, path: Path, filename: str, size_bytes: int, md5_digest: bytes, md5_hex: str) -> str:
        what = f"starting single-part Nexus Mods upload for `{filename}`"
        doc = self._api_request(
            "POST",
            "/uploads",
            what=what,
            body={"size_bytes": size_bytes, "filename": filename, "md5": md5_hex},
            retry_transient=False,
        )
        data = doc.get("data") if isinstance(doc, dict) else None
        upload_id = data.get("id") if isinstance(data, dict) else None
        presigned_url = data.get("presigned_url") if isinstance(data, dict) else None
        if not isinstance(upload_id, str) or not upload_id or not isinstance(presigned_url, str) or not presigned_url:
            raise NexusReleaseError(f"{what} failed: response did not include upload ID and presigned URL.")
        md5_b64 = base64.b64encode(md5_digest).decode("ascii")
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size_bytes),
            "Content-MD5": md5_b64,
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        with path.open("rb") as stream:
            self._s3_request("PUT", presigned_url, what=f"uploading `{filename}` bytes to Nexus Mods storage", data=stream, headers=headers)
        return upload_id

    def upload_multipart(self, path: Path, filename: str, size_bytes: int) -> str:
        what = f"starting multipart Nexus Mods upload for `{filename}`"
        doc = self._api_request(
            "POST",
            "/uploads/multipart",
            what=what,
            body={"size_bytes": size_bytes, "filename": filename},
            retry_transient=False,
        )
        data = doc.get("data") if isinstance(doc, dict) else None
        upload_id = data.get("id") if isinstance(data, dict) else None
        part_size = data.get("part_size_bytes") if isinstance(data, dict) else None
        part_urls = data.get("part_presigned_urls") if isinstance(data, dict) else None
        complete_url = data.get("complete_presigned_url") if isinstance(data, dict) else None
        if (
            not isinstance(upload_id, str)
            or not upload_id
            or type(part_size) is not int
            or part_size <= 0
            or not isinstance(part_urls, list)
            or not part_urls
            or not all(isinstance(url, str) and url for url in part_urls)
            or not isinstance(complete_url, str)
            or not complete_url
        ):
            raise NexusReleaseError(f"{what} failed: response did not include valid multipart upload fields.")
        expected_parts = max(1, math.ceil(size_bytes / part_size))
        if len(part_urls) != expected_parts:
            raise NexusReleaseError(f"{what} failed: expected {expected_parts} part URLs, received {len(part_urls)}.")
        etags: list[tuple[int, str]] = []
        with path.open("rb") as stream:
            for index, part_url in enumerate(part_urls, start=1):
                chunk = stream.read(part_size)
                response_headers = self._s3_request(
                    "PUT",
                    part_url,
                    what=f"uploading part {index} of {expected_parts} for `{filename}`",
                    data=chunk,
                    headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(chunk))},
                )
                etag = response_headers.get("etag", "").strip().strip('"')
                if not etag:
                    raise NexusReleaseError(f"uploading part {index} of `{filename}` failed: storage response omitted ETag.")
                etags.append((index, etag))
        parts_xml = "".join(f"<Part><PartNumber>{num}</PartNumber><ETag>{xml_escape(etag)}</ETag></Part>" for num, etag in etags)
        complete_body = f"<CompleteMultipartUpload>{parts_xml}</CompleteMultipartUpload>".encode("utf-8")
        self._s3_request(
            "POST",
            complete_url,
            what=f"completing multipart upload for `{filename}`",
            data=complete_body,
            headers={"Content-Type": "application/xml", "Content-Length": str(len(complete_body))},
        )
        return upload_id

    def finalise_and_wait(self, upload_id: str) -> None:
        encoded_id = urllib.parse.quote(upload_id, safe="")
        finalise_what = f"finalising Nexus Mods upload `{upload_id}`"
        doc = self._api_request("POST", f"/uploads/{encoded_id}/finalise", what=finalise_what, retry_transient=False)
        data = doc.get("data") if isinstance(doc, dict) else None
        state = data.get("state") if isinstance(data, dict) else None
        if state == "available":
            return
        if state not in (None, "created"):
            raise NexusReleaseError(f"{finalise_what} failed: unexpected upload state `{state}`.")
        poll_what = f"polling Nexus Mods upload `{upload_id}`"
        delay = POLL_INITIAL_DELAY
        for _ in range(POLL_MAX_ATTEMPTS):
            if delay > 0:
                time.sleep(delay)
            doc = self._api_request("GET", f"/uploads/{encoded_id}", what=poll_what, retry_transient=True)
            data = doc.get("data") if isinstance(doc, dict) else None
            state = data.get("state") if isinstance(data, dict) else None
            if state == "available":
                return
            if state != "created":
                raise NexusReleaseError(f"{poll_what} failed: unexpected upload state `{state}`.")
            delay = min(delay * POLL_BACKOFF_FACTOR, POLL_MAX_DELAY)
        raise NexusReleaseError(f"{poll_what} failed: timed out waiting for upload to become available.")

    def create_version(
        self,
        *,
        file_id: str,
        upload_id: str,
        version: str,
        display_name: str,
        category: str,
        archive_previous: bool,
        update_mod_version: bool,
        description: str | None,
    ) -> str:
        what = f"creating Nexus Mods file version `{version}` on file `{file_id}`"
        body: dict[str, object] = {
            "upload_id": upload_id,
            "name": display_name,
            "version": version,
            "file_category": category,
            "archive_existing_file": archive_previous,
            "update_mod_version": update_mod_version,
        }
        if description:
            body["description"] = description
        doc = self._api_request(
            "POST",
            f"/mod-files/{urllib.parse.quote(file_id, safe='')}/versions",
            what=what,
            body=body,
            retry_transient=False,
        )
        data = doc.get("data") if isinstance(doc, dict) else None
        version_info = data.get("version") if isinstance(data, dict) else None
        version_id = version_info.get("id") if isinstance(version_info, dict) else None
        if not isinstance(version_id, str) or not version_id:
            raise NexusReleaseError(f"{what} failed: response did not include a created version ID.")
        return version_id

    def add_changelog(self, mod_id: str, version: str, changelog: str) -> None:
        what = f"posting Nexus Mods changelog for mod `{mod_id}` version `{version}`"
        self._api_request(
            "POST",
            f"/mods/{mod_id}/changelogs",
            what=what,
            body={"version": version, "changelog": changelog},
            retry_transient=False,
        )


def load_nexus_plan(path: str) -> dict:
    """Load and validate the ``nexus-release`` section from a release plan file."""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    part = document["parts"][PART]
    if not isinstance(part, dict) or part.get("run") is not True:
        raise ValueError("the plan does not schedule nexus-release")
    target = part.get("target")
    if (
        not isinstance(part.get("tag"), str)
        or not part["tag"]
        or not isinstance(part.get("mod-id"), str)
        or not MOD_ID_RE.fullmatch(part["mod-id"])
        or not isinstance(target, dict)
        or not isinstance(target.get("file-id"), str)
        or not target["file-id"].strip()
        or not isinstance(target.get("asset"), str)
        or not target["asset"]
    ):
        raise ValueError("the nexus-release plan is missing required fields")
    return part


def upload_release(
    part: dict,
    *,
    repository: str,
    github_api_url: str,
    github_token: str | None,
    nexus_api_url: str,
    nexus_api_key: str,
) -> list[str]:
    """Execute idempotent Nexus Mods file version upload and changelog submission; returns summary bullet lines."""
    tag = str(part["tag"])
    mod_id = str(part["mod-id"])
    target = part["target"]
    file_id = str(target["file-id"])
    asset_name = str(target["asset"])
    category = str(target.get("category", "main"))
    archive_previous = bool(target.get("archive-previous", False))
    update_mod_version = bool(target.get("update-mod-version", False))
    display_name = str(target.get("display-name") or asset_name)
    description = target.get("description")

    version = derive_version(tag)
    if category not in CATEGORIES:
        raise NexusReleaseError(f"unsupported Nexus Mods category `{category}`.")
    if not plan.NEXUS_DISPLAY_NAME.fullmatch(display_name):
        raise NexusReleaseError(f"display name `{display_name}` must be 1 to 50 characters matching `^[a-zA-Z0-9 _'().-]+$`.")
    if description is not None and (not isinstance(description, str) or len(description) > DESCRIPTION_MAX_LENGTH):
        raise NexusReleaseError(f"description exceeds {DESCRIPTION_MAX_LENGTH} characters.")
    if UNSAFE_FILENAME_RE.search(asset_name):
        raise NexusReleaseError(f"asset name `{asset_name}` contains characters disallowed in upload headers.")
    if not nexus_api_key or not nexus_api_key.strip():
        raise NexusReleaseError("`NEXUSMODS_API_KEY` is not set.")
    if not repository:
        raise NexusReleaseError("the repository is not set, so the published GitHub release cannot be read.")

    repository_url = f"{github_api_url.rstrip('/')}/repos/{repository}"
    _, asset_info, raw_body = fetch_github_release(repository_url, tag, asset_name, github_token)
    changelog = plain_text(repository_notes(raw_body), version)
    if len(changelog) > CHANGELOG_MAX_LENGTH:
        raise NexusReleaseError(f"the plain-text changelog holds {len(changelog)} characters; Nexus Mods accepts at most {CHANGELOG_MAX_LENGTH}.")

    client = NexusClient(nexus_api_url, nexus_api_key.strip())
    has_version = client.version_exists(file_id, version)
    has_changelog = client.changelog_exists(mod_id, version) if changelog else False

    if has_version and (not changelog or has_changelog):
        return [
            f"Version `{version}` (and its changelog) already exist on Nexus Mods mod `{mod_id}` file `{file_id}`."
            if changelog
            else f"Version `{version}` already exists on Nexus Mods mod `{mod_id}` file `{file_id}`; no changelog to submit.",
            "No writes were performed.",
        ]

    notes: list[str] = []
    if has_version:
        notes.append(f"Skipped file upload: version `{version}` already exists on Nexus Mods file `{file_id}`.")
    else:
        with tempfile.TemporaryDirectory() as directory:
            local_asset = Path(directory) / asset_name
            size_bytes, md5_digest, md5_hex = download_github_asset(repository_url, asset_info["id"], local_asset, github_token)
            if size_bytes <= SINGLE_PART_LIMIT:
                upload_id = client.upload_single_part(local_asset, asset_name, size_bytes, md5_digest, md5_hex)
            else:
                upload_id = client.upload_multipart(local_asset, asset_name, size_bytes)
        client.finalise_and_wait(upload_id)
        version_id = client.create_version(
            file_id=file_id,
            upload_id=upload_id,
            version=version,
            display_name=display_name,
            category=category,
            archive_previous=archive_previous,
            update_mod_version=update_mod_version,
            description=description,
        )
        notes.append(f"Uploaded `{asset_name}` as version `{version}` (version ID `{version_id}`) on Nexus Mods mod `{mod_id}` file `{file_id}`.")

    if not changelog:
        notes.append("Skipped changelog submission: the GitHub release notes hold no text.")
    elif has_changelog:
        notes.append(f"Skipped changelog submission: changelog for version `{version}` already exists on Nexus Mods mod `{mod_id}`.")
    else:
        client.add_changelog(mod_id, version, changelog)
        notes.append(f"Posted changelog for version `{version}` on Nexus Mods mod `{mod_id}`.")

    return notes


def run_upload(options: argparse.Namespace) -> int:
    try:
        part = load_nexus_plan(options.plan)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"::error::The plan {options.plan} cannot be used: {error}", file=sys.stderr)
        return 2
    api_key = os.environ.get("NEXUSMODS_API_KEY", "")
    title = "## Nexus Mods release"
    try:
        notes = upload_release(
            part,
            repository=options.repository,
            github_api_url=options.github_api_url,
            github_token=os.environ.get("GITHUB_TOKEN"),
            nexus_api_url=options.nexus_api_url,
            nexus_api_key=api_key,
        )
    except NexusReleaseError as error:
        message = redact(str(error), api_key)
        print(f"Nexus Mods release failed: {message}")
        plan.append(options.summary, f"{title}\n\n**Failed.** {message}\n")
        return 1
    for line in notes:
        print(redact(line, api_key))
    body = "\n".join([title, "", *[f"- {redact(line, api_key)}" for line in notes]]) + "\n"
    plan.append(options.summary, body)
    return 0


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(description="Upload a published GitHub release asset to Nexus Mods.")
    commands = main_parser.add_subparsers(dest="command", required=True)
    uploading = commands.add_parser("upload", help="upload the configured release asset and changelog to Nexus Mods")
    uploading.add_argument("--plan", required=True, help="the release plan JSON file written by release.py plan")
    uploading.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="the repository of the run, as OWNER/NAME")
    uploading.add_argument("--github-api-url", default=os.environ.get("GITHUB_API_URL", DEFAULT_GITHUB_API_URL), help="the GitHub API base URL")
    uploading.add_argument("--nexus-api-url", default=os.environ.get("NEXUSMODS_API_URL", DEFAULT_NEXUS_API_URL), help="the Nexus Mods v3 API base URL")
    uploading.add_argument("--summary", help="the file that receives the Markdown summary")
    return main_parser


def main(argv: list[str] | None = None) -> int:
    options = parser().parse_args(argv)
    return {"upload": run_upload}[options.command](options)


if __name__ == "__main__":
    sys.exit(main())
