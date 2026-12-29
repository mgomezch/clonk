"""ATProto multi-channel publisher for clonk (net.clogosphere.* Lexicons).

Pure Python 3.11+ standard library XRPC client.  Runs clonk's fail-closed
privacy linter before writing anything to the PDS, syncs `net.clogosphere.publication`
and `net.clogosphere.entry` records idempotently by matching `slug` to stable
ATProto TIDs, uploads companion artifacts as Blobs, and writes `atproto-index.json`
for mutual cross-linking with the static web build.  Strictly non-social: never
creates `app.bsky.feed.post` records.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .build import BuildError, lint_posts, load_all_posts, load_site_config

NSID_PUBLICATION = "net.clogosphere.publication"
NSID_ENTRY = "net.clogosphere.entry"
NSID_DEFS = "net.clogosphere.defs"

INLINE_MARKDOWN_MAX_BYTES = 65536
ARTIFACT_MAX_BYTES = 1048576
DEFAULT_PUBLIC_API = "https://public.api.bsky.app"
DEFAULT_PLC_DIRECTORY = "https://plc.directory"
USER_AGENT = "clonk-atproto/0.1 (+https://clogosphere.net)"

_BASE32_SORTABLE = "234567abcdefghijklmnopqrstuvwxyz"
_last_tid_us = 0


def generate_tid() -> str:
    """Generate a monotonically increasing 13-character ATProto TID."""
    global _last_tid_us
    now_us = time.time_ns() // 1000
    if now_us <= _last_tid_us:
        now_us = _last_tid_us + 1
    _last_tid_us = now_us
    cid = secrets.randbelow(1024)
    val = ((now_us & ((1 << 53) - 1)) << 10) | cid
    return "".join(_BASE32_SORTABLE[(val >> s) & 0x1F] for s in range(60, -1, -5))


def _http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        finally:
            exc.close()
        raise BuildError(f"ATProto XRPC HTTP {exc.code} on {url}: {body[:400]}") from exc


def _resolve_pds_for_identifier(
    identifier: str,
    *,
    api_base: str = DEFAULT_PUBLIC_API,
    plc_base: str = DEFAULT_PLC_DIRECTORY,
) -> tuple[str, str]:
    ident = identifier.strip().lstrip("@")
    if ident.startswith("did:"):
        did = ident
    else:
        qs = urllib.parse.urlencode({"handle": ident})
        _, raw = _http_request(f"{api_base.rstrip('/')}/xrpc/com.atproto.identity.resolveHandle?{qs}")
        did = str(json.loads(raw.decode("utf-8")).get("did", ""))
        if not did.startswith("did:"):
            raise BuildError(f"could not resolve ATProto handle {identifier!r} to a DID")

    if did.startswith("did:plc:"):
        doc_url = f"{plc_base.rstrip('/')}/{urllib.parse.quote(did, safe=':')}"
    elif did.startswith("did:web:"):
        host = did[len("did:web:") :]
        doc_url = f"https://{host}/.well-known/did.json"
    else:
        raise BuildError(f"unsupported DID method: {did!r}")

    _, raw_doc = _http_request(doc_url)
    doc = json.loads(raw_doc.decode("utf-8"))
    for svc in doc.get("service", []):
        if isinstance(svc, dict) and (
            svc.get("id") in ("#atproto_pds", f"{did}#atproto_pds")
            or svc.get("type") == "AtprotoPersonalDataServer"
        ):
            ep = str(svc.get("serviceEndpoint", "")).rstrip("/")
            if ep.startswith(("http://", "https://")):
                return did, ep
    raise BuildError(f"no #atproto_pds endpoint found in DID document for {did!r}")


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".md":
        return "text/markdown"
    if ext == ".json":
        return "application/json"
    if ext in (".py", ".sh", ".toml", ".yaml", ".yml", ".txt"):
        return "text/plain"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _normalize_datetime(raw: str) -> str:
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return f"{s}T00:00:00Z"
    parsed = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_fingerprint(record: dict[str, Any]) -> str:
    cleaned = {k: v for k, v in record.items() if k != "updatedAt"}
    return hashlib.sha256(
        json.dumps(cleaned, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _load_password(password_file: Path | None) -> str:
    if password_file is not None:
        return password_file.read_text(encoding="utf-8").strip()
    env_file = os.environ.get("ATPROTO_PASSWORD_FILE", "").strip()
    if env_file:
        return Path(env_file).expanduser().read_text(encoding="utf-8").strip()
    env_pw = os.environ.get("ATPROTO_APP_PASSWORD", "").strip()
    if env_pw:
        return env_pw
    raise BuildError(
        "ATProto App Password missing; pass --password-file or set ATPROTO_PASSWORD_FILE / ATPROTO_APP_PASSWORD"
    )


def publish_atproto(
    root: Path,
    *,
    handle: str | None = None,
    password_file: Path | None = None,
    pds_url: str | None = None,
    prune: bool = False,
    dry_run: bool = False,
    allow_missing_denylist: bool = False,
    allow_binary_artifacts: bool = False,
) -> dict[str, Any]:
    """Lint published posts and idempotently sync them to an ATProto PDS."""
    site = load_site_config(root)
    all_posts = load_all_posts(root, site)
    published = [p for p in all_posts if not p.draft]

    # Fail-closed privacy lint BEFORE touching the network.
    findings = lint_posts(
        root,
        site,
        published,
        allow_missing_denylist=allow_missing_denylist,
        allow_binary_artifacts=allow_binary_artifacts,
    )
    if findings:
        details = "\n".join(f"  - {f.format()}" for f in findings)
        raise BuildError(f"privacy/security linter blocked ATProto publish ({len(findings)} finding(s)):\n{details}")

    ident = (handle or site.atproto_handle or site.atproto_did).strip().lstrip("@")
    if not ident:
        raise BuildError("ATProto handle/DID not configured; set atproto_handle in site.toml or pass --handle")
    password = _load_password(password_file)

    if pds_url is None:
        _, resolved_pds = _resolve_pds_for_identifier(ident)
    else:
        resolved_pds = pds_url.rstrip("/")

    # Authenticate via com.atproto.server.createSession
    _, sess_raw = _http_request(
        f"{resolved_pds}/xrpc/com.atproto.server.createSession",
        method="POST",
        data=json.dumps({"identifier": ident, "password": password}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    sess = json.loads(sess_raw.decode("utf-8"))
    did = sess["did"]
    resolved_handle = sess.get("handle", ident)
    jwt = sess["accessJwt"]

    def _auth_hdrs(ct: str | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {jwt}"}
        if ct:
            h["Content-Type"] = ct
        return h

    def _get_record(collection: str, rkey: str) -> dict[str, Any] | None:
        qs = urllib.parse.urlencode({"repo": did, "collection": collection, "rkey": rkey})
        try:
            _, raw = _http_request(
                f"{resolved_pds}/xrpc/com.atproto.repo.getRecord?{qs}",
                headers=_auth_hdrs(),
            )
            return json.loads(raw.decode("utf-8"))
        except BuildError as exc:
            if "HTTP 400" in str(exc) or "HTTP 404" in str(exc):
                return None
            raise

    def _list_records(collection: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"repo": did, "collection": collection, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            qs = urllib.parse.urlencode(params)
            _, raw = _http_request(
                f"{resolved_pds}/xrpc/com.atproto.repo.listRecords?{qs}",
                headers=_auth_hdrs(),
            )
            data = json.loads(raw.decode("utf-8"))
            batch = data.get("records", [])
            out.extend(batch)
            cursor = data.get("cursor")
            if not cursor or not batch:
                break
        return out

    def _upload_blob(raw_bytes: bytes, mime: str) -> dict[str, Any]:
        _, raw = _http_request(
            f"{resolved_pds}/xrpc/com.atproto.repo.uploadBlob",
            method="POST",
            data=raw_bytes,
            headers=_auth_hdrs(mime),
        )
        return json.loads(raw.decode("utf-8"))["blob"]

    def _put_record(collection: str, rkey: str, record: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(
            {"repo": did, "collection": collection, "rkey": rkey, "validate": False, "record": record},
            ensure_ascii=False,
        ).encode("utf-8")
        _, raw = _http_request(
            f"{resolved_pds}/xrpc/com.atproto.repo.putRecord",
            method="POST",
            data=payload,
            headers=_auth_hdrs("application/json"),
        )
        return json.loads(raw.decode("utf-8"))

    def _delete_record(collection: str, rkey: str) -> None:
        payload = json.dumps({"repo": did, "collection": collection, "rkey": rkey}).encode("utf-8")
        _http_request(
            f"{resolved_pds}/xrpc/com.atproto.repo.deleteRecord",
            method="POST",
            data=payload,
            headers=_auth_hdrs("application/json"),
        )

    now_iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Sync net.clogosphere.publication (rkey = "self")
    pub_rec: dict[str, Any] = {
        "$type": NSID_PUBLICATION,
        "name": site.title,
        "description": site.subtitle,
        "updatedAt": now_iso,
    }
    if site.base_url:
        pub_rec["webUrl"] = site.base_url
        pub_rec["feedUrl"] = f"{site.base_url}/feed.xml"
        pub_rec["indexJsonUrl"] = f"{site.base_url}/index.json"
    if site.source_repo:
        pub_rec["sourceRepo"] = site.source_repo

    existing_pub = _get_record(NSID_PUBLICATION, "self")
    pub_changed = (
        existing_pub is None
        or _record_fingerprint(existing_pub.get("value", {})) != _record_fingerprint(pub_rec)
    )
    pub_uri = f"at://{did}/{NSID_PUBLICATION}/self"
    pub_cid = existing_pub.get("cid", "") if existing_pub else ""
    if pub_changed and not dry_run:
        res = _put_record(NSID_PUBLICATION, "self", pub_rec)
        pub_uri = res["uri"]
        pub_cid = res["cid"]

    # 2. Match existing remote entries by slug for stable TIDs.
    remote_entries = _list_records(NSID_ENTRY)
    remote_by_slug: dict[str, dict[str, Any]] = {}
    for rec in remote_entries:
        val = rec.get("value", {})
        slug = val.get("slug")
        if isinstance(slug, str) and slug:
            remote_by_slug[slug] = {
                "rkey": rec["uri"].rstrip("/").rsplit("/", 1)[-1],
                "uri": rec["uri"],
                "cid": rec["cid"],
                "value": val,
            }

    # Sort oldest-first when assigning brand-new TIDs so listRecords paginates chronologically.
    ordered_posts = sorted(published, key=lambda p: (p.date, p.slug))
    index_entries: dict[str, dict[str, str]] = {}
    created = 0
    updated = 0
    unchanged = 0

    for post in ordered_posts:
        existing = remote_by_slug.get(post.slug)
        existing_val = existing["value"] if existing else None
        rkey = existing["rkey"] if existing else generate_tid()

        body_bytes = post.body.encode("utf-8")
        body_sha = hashlib.sha256(body_bytes).hexdigest()
        if len(body_bytes) <= INLINE_MARKDOWN_MAX_BYTES:
            content: dict[str, Any] = {
                "$type": f"{NSID_DEFS}#inlineContent",
                "markdown": post.body,
            }
        else:
            prev_content = (existing_val or {}).get("content", {})
            if (
                isinstance(prev_content, dict)
                and prev_content.get("$type") == f"{NSID_DEFS}#blobContent"
                and prev_content.get("sha256") == body_sha
                and isinstance(prev_content.get("blob"), dict)
            ):
                blob_ref = prev_content["blob"]
            elif dry_run:
                blob_ref = {"$type": "blob", "ref": {"$link": "(dry-run)"}, "mimeType": "text/markdown", "size": len(body_bytes)}
            else:
                blob_ref = _upload_blob(body_bytes, "text/markdown")
            content = {
                "$type": f"{NSID_DEFS}#blobContent",
                "blob": blob_ref,
                "sha256": body_sha,
                "bytes": len(body_bytes),
            }

        prev_arts: dict[tuple[str, str], dict[str, Any]] = {}
        for art in (existing_val or {}).get("artifacts", []):
            if isinstance(art, dict) and art.get("name") and art.get("sha256") and art.get("blob"):
                prev_arts[(art["name"], art["sha256"])] = art["blob"]

        artifacts_out: list[dict[str, Any]] = []
        for art in post.artifacts:
            raw_art = art.source_path.read_bytes()
            if len(raw_art) > ARTIFACT_MAX_BYTES:
                raise BuildError(
                    f"artifact {art.rel_path!r} ({len(raw_art)} B) exceeds {ARTIFACT_MAX_BYTES}-byte ATProto limit"
                )
            mime = _guess_mime(art.source_path)
            blob = prev_arts.get((art.rel_path, art.sha256))
            if blob is None:
                if dry_run:
                    blob = {"$type": "blob", "ref": {"$link": "(dry-run)"}, "mimeType": mime, "size": len(raw_art)}
                else:
                    blob = _upload_blob(raw_art, mime)
            art_obj: dict[str, Any] = {
                "name": art.rel_path,
                "blob": blob,
                "sha256": art.sha256,
                "bytes": art.size_bytes,
                "mimeType": mime,
            }
            if site.base_url:
                art_obj["webUrl"] = f"{site.base_url}/posts/{post.slug}/{art.rel_path}"
            artifacts_out.append(art_obj)

        entry_rec: dict[str, Any] = {
            "$type": NSID_ENTRY,
            "slug": post.slug,
            "title": post.title,
            "kind": post.kind,
            "origin": post.origin,
            "tldr": post.tldr,
            "content": content,
            "publishedAt": _normalize_datetime(post.date),
            "authorAgent": post.author_agent,
            "tokens": post.tokens,
            "updatedAt": _normalize_datetime(post.updated) if post.updated else now_iso,
        }
        if post.verified:
            entry_rec["verified"] = post.verified
        if post.evidence:
            entry_rec["evidence"] = post.evidence
        if post.tags:
            entry_rec["tags"] = list(post.tags)[:24]
        if post.stack:
            entry_rec["stack"] = list(post.stack)[:24]
        if site.base_url:
            entry_rec["webUrl"] = f"{site.base_url}/posts/{post.slug}/"
        if post.repos:
            entry_rec["repos"] = [{"url": r} for r in post.repos[:16]]
        if post.references:
            entry_rec["references"] = list(post.references)[:32]
        if artifacts_out:
            entry_rec["artifacts"] = artifacts_out[:32]

        if existing and _record_fingerprint(existing_val or {}) == _record_fingerprint(entry_rec):
            unchanged += 1
            index_entries[post.slug] = {
                "rkey": rkey,
                "uri": existing["uri"],
                "cid": existing["cid"],
            }
            continue

        if dry_run:
            if existing:
                updated += 1
            else:
                created += 1
            index_entries[post.slug] = {
                "rkey": rkey,
                "uri": f"at://{did}/{NSID_ENTRY}/{rkey}",
                "cid": existing["cid"] if existing else "(dry-run)",
            }
            continue

        res = _put_record(NSID_ENTRY, rkey, entry_rec)
        if existing:
            updated += 1
        else:
            created += 1
        index_entries[post.slug] = {
            "rkey": rkey,
            "uri": res["uri"],
            "cid": res["cid"],
        }

    # 3. Warn on orphaned remote records; delete only if --prune is explicitly passed.
    local_slugs = {p.slug for p in ordered_posts}
    orphans = [
        {"slug": s, "rkey": info["rkey"], "uri": info["uri"]}
        for s, info in sorted(remote_by_slug.items())
        if s not in local_slugs
    ]
    pruned: list[dict[str, str]] = []
    if prune:
        for orph in orphans:
            if not dry_run:
                _delete_record(NSID_ENTRY, orph["rkey"])
            pruned.append(orph)

    # 4. Write slug -> AT-URI/CID cross-link manifest for static web builds.
    index_path = root / site.atproto_index_file
    if not dry_run:
        index_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "did": did,
                    "handle": resolved_handle,
                    "publication_uri": pub_uri,
                    "publication_cid": pub_cid,
                    "collection": NSID_ENTRY,
                    "entries": index_entries,
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "did": did,
        "handle": resolved_handle,
        "pds_url": resolved_pds,
        "publication_uri": pub_uri,
        "publication_changed": pub_changed,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "orphans": orphans,
        "pruned": pruned,
        "index_file": str(index_path),
    }
