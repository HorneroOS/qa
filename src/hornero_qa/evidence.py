"""Evidence bundles: one directory per run, readable by humans and machines.

Layout (docs/EVIDENCE.md):
    run.json, scenario.yaml, actions.jsonl, assertions.json, result.json,
    [artifact_digests.json], screenshots/NNN-<name>.png (+ .json sidecar),
    logs/, report.html
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hornero_qa.vision import frame_sha256

BUNDLE_SCHEMA = "hornero.qa.run/1"
SIDECAR_SCHEMA = "hornero.qa.screenshot/1"
ARTIFACT_DIGESTS_SCHEMA = "hornero.qa.artifact-digests/1"
DEFAULT_R2_PUBLIC_BASE = "https://qa-evidence.horneroos.com"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REMOTE_URL_PREFIXES = ("https://", "s3://", "r2://")


class EvidenceStorageError(ValueError):
    """Invalid artifact_digests manifest or object-storage transfer failure."""


def _dump(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 of a regular file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def artifact_object_key(sha256: str, rel_path: str) -> str:
    """Return content-addressed object-storage key for a bundle artifact."""
    if not _SHA256_RE.fullmatch(sha256):
        raise EvidenceStorageError(f"invalid sha256 digest {sha256!r}")
    name = Path(rel_path).name
    if not name or name in {".", ".."}:
        raise EvidenceStorageError(f"invalid relative artifact path {rel_path!r}")
    return f"blobs/{sha256[:2]}/{sha256}/{name}"


def _iter_offloadable_files(bundle_root: Path) -> list[tuple[str, Path]]:
    """Return sorted (relative_posix_path, path) pairs for binary/log bundle artifacts."""
    found: list[tuple[str, Path]] = []
    for subdir, skip_json in (("screenshots", True), ("recordings", True), ("logs", False)):
        base = bundle_root / subdir
        if base.is_symlink():
            raise EvidenceStorageError(f"{base}: artifact directory must not be a symlink")
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink():
                raise EvidenceStorageError(f"{path}: artifact must not be a symlink")
            if not path.is_file():
                continue
            if skip_json and path.suffix == ".json":
                continue
            found.append((path.relative_to(bundle_root).as_posix(), path))
    report = bundle_root / "report.html"
    if report.is_symlink():
        raise EvidenceStorageError(f"{report}: report.html must not be a symlink")
    if report.is_file():
        found.append(("report.html", report))
    return sorted(found)


def load_artifact_digests(root: Path, *, allow_empty: bool = False) -> dict[str, dict[str, Any]] | None:
    """Load and validate ``artifact_digests.json`` inside a bundle directory."""
    manifest = root / "artifact_digests.json"
    if manifest.is_symlink():
        raise EvidenceStorageError("artifact_digests.json must not be a symlink")
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvidenceStorageError(f"{manifest}: cannot read JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise EvidenceStorageError(f"{manifest}: expected a JSON object")
    if data.get("schema") != ARTIFACT_DIGESTS_SCHEMA:
        raise EvidenceStorageError(f"{manifest}: unsupported artifact_digests schema {data.get('schema')!r}")
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, dict) or (not allow_empty and not artifacts):
        raise EvidenceStorageError(f"{manifest}: artifacts must be a non-empty JSON object")
    validated: dict[str, dict[str, Any]] = {}
    for rel_path, entry in artifacts.items():
        if (
            not isinstance(rel_path, str)
            or not rel_path
            or rel_path.startswith("/")
            or "\\" in rel_path
            or ".." in Path(rel_path).parts
            or not isinstance(entry, dict)
        ):
            raise EvidenceStorageError(f"{manifest}: invalid artifact entry {rel_path!r}")
        sha256 = entry.get("sha256")
        url = entry.get("url")
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise EvidenceStorageError(f"{manifest}: {rel_path!r}: invalid sha256 digest")
        if not isinstance(url, str) or not url.startswith(_REMOTE_URL_PREFIXES):
            raise EvidenceStorageError(f"{manifest}: {rel_path!r}: url must use https://, s3://, or r2://")
        record: dict[str, Any] = {"sha256": sha256, "url": url}
        size = entry.get("bytes")
        if size is not None:
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise EvidenceStorageError(f"{manifest}: {rel_path!r}: bytes must be a non-negative integer")
            record["bytes"] = size
        content_type = entry.get("content_type")
        if content_type is not None:
            if not isinstance(content_type, str) or not content_type:
                raise EvidenceStorageError(f"{manifest}: {rel_path!r}: content_type must be a string")
            record["content_type"] = content_type
        validated[rel_path] = record
    return validated


def build_artifact_digests(
    bundle_root: Path,
    *,
    base_url: str = DEFAULT_R2_PUBLIC_BASE,
    url_builder: Any = None,
) -> dict[str, Any]:
    """Build deterministic ``artifact_digests.json`` metadata for a bundle's artifacts."""
    run_file = bundle_root / "run.json"
    run_id = bundle_root.name
    if run_file.is_file():
        run_meta = json.loads(run_file.read_text(encoding="utf-8"))
        if isinstance(run_meta, dict) and isinstance(run_meta.get("run_id"), str) and run_meta["run_id"]:
            run_id = run_meta["run_id"]
    base = base_url.rstrip("/")
    artifacts: dict[str, dict[str, Any]] = {}
    for rel_path, path in _iter_offloadable_files(bundle_root):
        digest = sha256_file(path)
        key = artifact_object_key(digest, rel_path)
        url = url_builder(key) if url_builder is not None else f"{base}/{key}"
        mime, _ = mimetypes.guess_type(path.name)
        artifacts[rel_path] = {
            "sha256": digest,
            "bytes": path.stat().st_size,
            "content_type": mime or "application/octet-stream",
            "url": url,
        }
    return {
        "schema": ARTIFACT_DIGESTS_SCHEMA,
        "run_id": run_id,
        "artifacts": artifacts,
    }


def write_artifact_digests(bundle_root: Path, manifest: dict[str, Any]) -> Path:
    """Write ``artifact_digests.json`` deterministically into ``bundle_root``."""
    out = bundle_root / "artifact_digests.json"
    _dump(out, manifest)
    return out


class ArtifactStorage(Protocol):
    """Object-storage abstraction for offloading and fetching QA bundle artifacts."""

    def key_url(self, key: str) -> str: ...

    def exists(self, key: str) -> bool: ...

    def upload_file(
        self, local_path: Path, key: str, *, content_type: str = "application/octet-stream"
    ) -> str: ...

    def fetch_file(self, url_or_key: str, dest: Path) -> Path: ...


class LocalMirrorStorage:
    """Deterministic filesystem-backed object mirror for tests and offline caches."""

    def __init__(self, root: Path, *, base_url: str = DEFAULT_R2_PUBLIC_BASE) -> None:
        self.root = root.resolve()
        self.base_url = base_url.rstrip("/")

    def _resolve_key(self, url_or_key: str) -> Path:
        raw = url_or_key
        if raw.startswith(self.base_url + "/"):
            raw = raw[len(self.base_url) + 1 :]
        elif raw.startswith(("r2://", "s3://", "https://")):
            parsed = urllib.parse.urlparse(raw)
            raw = parsed.path.lstrip("/")
        rel = Path(raw)
        if not raw or rel.is_absolute() or ".." in rel.parts:
            raise EvidenceStorageError(f"unsafe object key {url_or_key!r}")
        target = (self.root / rel).resolve()
        if not target.is_relative_to(self.root):
            raise EvidenceStorageError(f"object key escapes mirror root: {url_or_key!r}")
        return target

    def key_url(self, key: str) -> str:
        return f"{self.base_url}/{key.lstrip('/')}"

    def exists(self, key: str) -> bool:
        return self._resolve_key(key).is_file()

    def upload_file(
        self, local_path: Path, key: str, *, content_type: str = "application/octet-stream"
    ) -> str:
        _ = content_type
        dest = self._resolve_key(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local_path, dest)
        return self.key_url(key)

    def fetch_file(self, url_or_key: str, dest: Path) -> Path:
        src = self._resolve_key(url_or_key)
        if not src.is_file():
            raise EvidenceStorageError(f"mirrored artifact missing: {url_or_key}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        return dest


@dataclass(frozen=True)
class R2Config:
    """Configuration for Cloudflare R2 / S3-compatible content-addressed storage."""

    endpoint: str
    bucket: str
    access_key_id: str
    secret_access_key: str
    public_base_url: str = DEFAULT_R2_PUBLIC_BASE
    region: str = "auto"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> R2Config:
        import os

        source = os.environ if env is None else env
        required = {
            "endpoint": "HORNERO_QA_R2_ENDPOINT",
            "bucket": "HORNERO_QA_R2_BUCKET",
            "access_key_id": "HORNERO_QA_R2_ACCESS_KEY_ID",
            "secret_access_key": "HORNERO_QA_R2_SECRET_ACCESS_KEY",
        }
        missing = [var for var in required.values() if not source.get(var, "").strip()]
        if missing:
            raise EvidenceStorageError(f"missing R2 storage environment variables: {', '.join(missing)}")
        return cls(
            endpoint=source[required["endpoint"]].strip().rstrip("/"),
            bucket=source[required["bucket"]].strip(),
            access_key_id=source[required["access_key_id"]].strip(),
            secret_access_key=source[required["secret_access_key"]].strip(),
            public_base_url=source.get("HORNERO_QA_R2_PUBLIC_BASE_URL", DEFAULT_R2_PUBLIC_BASE)
            .strip()
            .rstrip("/"),
            region=source.get("HORNERO_QA_R2_REGION", "auto").strip() or "auto",
        )


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class R2Storage:
    """Stdlib AWS SigV4 S3/Cloudflare R2 storage client (no external SDK required)."""

    def __init__(self, config: R2Config, *, timeout_s: float = 30.0) -> None:
        self.config = config
        self.timeout_s = timeout_s

    def key_url(self, key: str) -> str:
        return f"{self.config.public_base_url.rstrip('/')}/{key.lstrip('/')}"

    def _object_url_and_path(self, key: str) -> tuple[str, str]:
        clean = key.lstrip("/")
        if not clean or ".." in Path(clean).parts:
            raise EvidenceStorageError(f"unsafe R2 object key {key!r}")
        parsed = urllib.parse.urlparse(self.config.endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise EvidenceStorageError(f"invalid R2 endpoint {self.config.endpoint!r}")
        base_path = parsed.path.rstrip("/")
        path = f"{base_path}/{self.config.bucket}/{urllib.parse.quote(clean, safe='/')}"
        url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))
        return url, path

    def _signed_headers(
        self,
        method: str,
        canonical_uri: str,
        payload_sha256: str,
        *,
        content_type: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, str]:
        ts = now or datetime.now(UTC)
        amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
        datestamp = ts.strftime("%Y%m%d")
        host = urllib.parse.urlparse(self.config.endpoint).netloc
        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
        }
        if content_type is not None:
            headers["content-type"] = content_type
        sorted_keys = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_request = "\n".join(
            [method, canonical_uri, "", canonical_headers, signed_headers, payload_sha256]
        )
        scope = f"{datestamp}/{self.config.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        k_date = _hmac_sha256(("AWS4" + self.config.secret_access_key).encode("utf-8"), datestamp)
        k_region = _hmac_sha256(k_date, self.config.region)
        k_service = _hmac_sha256(k_region, "s3")
        k_signing = _hmac_sha256(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        auth = (
            f"AWS4-HMAC-SHA256 Credential={self.config.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        out = {
            "Authorization": auth,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
        }
        if content_type is not None:
            out["Content-Type"] = content_type
        return out

    def exists(self, key: str) -> bool:
        url, path = self._object_url_and_path(key)
        empty_sha = hashlib.sha256(b"").hexdigest()
        req = urllib.request.Request(
            url,
            method="HEAD",
            headers=self._signed_headers("HEAD", path, empty_sha),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s):
                return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise EvidenceStorageError(f"R2 HEAD failed ({exc.code}) for {key}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise EvidenceStorageError(f"R2 HEAD failed for {key}: {exc.reason}") from exc

    def upload_file(
        self, local_path: Path, key: str, *, content_type: str = "application/octet-stream"
    ) -> str:
        payload = local_path.read_bytes()
        payload_sha = hashlib.sha256(payload).hexdigest()
        url, path = self._object_url_and_path(key)
        req = urllib.request.Request(
            url,
            data=payload,
            method="PUT",
            headers=self._signed_headers("PUT", path, payload_sha, content_type=content_type),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s):
                return self.key_url(key)
        except urllib.error.HTTPError as exc:
            raise EvidenceStorageError(f"R2 PUT failed ({exc.code}) for {key}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise EvidenceStorageError(f"R2 PUT failed for {key}: {exc.reason}") from exc

    def fetch_file(self, url_or_key: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url_or_key.startswith("https://"):
            req = urllib.request.Request(url_or_key, method="GET")
        else:
            key = url_or_key
            if key.startswith(("r2://", "s3://")):
                key = urllib.parse.urlparse(key).path.lstrip("/")
            url, path = self._object_url_and_path(key)
            empty_sha = hashlib.sha256(b"").hexdigest()
            req = urllib.request.Request(
                url,
                method="GET",
                headers=self._signed_headers("GET", path, empty_sha),
            )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                dest.write_bytes(resp.read())
        except urllib.error.HTTPError as exc:
            raise EvidenceStorageError(f"R2 GET failed ({exc.code}) for {url_or_key}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise EvidenceStorageError(f"R2 GET failed for {url_or_key}: {exc.reason}") from exc
        return dest


def offload_bundle(
    bundle_root: Path,
    storage: ArtifactStorage,
    *,
    prune_local: bool = False,
) -> dict[str, Any]:
    """Upload bundle binary/log artifacts to content-addressed storage and write ``artifact_digests.json``."""
    manifest = build_artifact_digests(bundle_root, url_builder=storage.key_url)
    artifacts = manifest["artifacts"]
    if not artifacts:
        raise EvidenceStorageError(f"{bundle_root}: no artifacts found to offload")
    for rel_path, entry in artifacts.items():
        local_path = bundle_root / rel_path
        key = artifact_object_key(entry["sha256"], rel_path)
        if not storage.exists(key):
            entry["url"] = storage.upload_file(local_path, key, content_type=entry["content_type"])
        else:
            entry["url"] = storage.key_url(key)
    write_artifact_digests(bundle_root, manifest)
    if prune_local:
        for rel_path in artifacts:
            (bundle_root / rel_path).unlink(missing_ok=True)
    return manifest


def fetch_bundle_artifacts(
    bundle_root: Path,
    storage: ArtifactStorage | None = None,
    *,
    verify_sha256: bool = True,
) -> list[Path]:
    """Ensure every artifact declared in ``artifact_digests.json`` is present locally and matches SHA-256."""
    digests = load_artifact_digests(bundle_root)
    if digests is None:
        return []
    resolved: list[Path] = []
    for rel_path, entry in sorted(digests.items()):
        dest = (bundle_root / rel_path).resolve()
        if not dest.is_relative_to(bundle_root.resolve()):
            raise EvidenceStorageError(f"{bundle_root}: artifact path escapes bundle: {rel_path!r}")
        if not dest.is_file():
            if storage is not None:
                storage.fetch_file(entry["url"], dest)
            elif entry["url"].startswith("https://"):
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with urllib.request.urlopen(entry["url"], timeout=30) as resp:
                        dest.write_bytes(resp.read())
                except urllib.error.URLError as exc:
                    raise EvidenceStorageError(f"failed to fetch {entry['url']}: {exc}") from exc
            else:
                raise EvidenceStorageError(f"no storage backend configured to fetch {entry['url']}")
        if verify_sha256 and sha256_file(dest) != entry["sha256"]:
            raise EvidenceStorageError(
                f"{dest}: SHA-256 mismatch against artifact_digests.json ({entry['sha256']})"
            )
        resolved.append(dest)
    return resolved


@dataclass
class Bundle:
    root: Path
    run: dict[str, Any]
    t0: float = field(default_factory=time.monotonic)
    _seq: int = 0
    _assertions: list[dict[str, Any]] = field(default_factory=list)
    _actions: Any = None

    @classmethod
    def create(cls, runs_dir: Path, run_id: str, run_meta: dict[str, Any], scenario_text: str) -> Bundle:
        root = runs_dir / run_id
        (root / "screenshots").mkdir(parents=True, exist_ok=False)
        (root / "logs").mkdir()
        (root / "scenario.yaml").write_text(scenario_text, encoding="utf-8")
        meta = {"schema": BUNDLE_SCHEMA, "run_id": run_id, "started": _now()} | run_meta
        _dump(root / "run.json", meta)
        bundle = cls(root=root, run=meta)
        bundle._actions = (root / "actions.jsonl").open("w", encoding="utf-8")
        return bundle

    def elapsed(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    def action(self, kind: str, **data: Any) -> None:
        """Append one record to the intent/action log."""
        rec = {"t": self.elapsed(), "kind": kind} | data
        self._actions.write(json.dumps(rec) + "\n")
        self._actions.flush()

    def assertion(self, record: dict[str, Any]) -> None:
        self._assertions.append({"t": self.elapsed()} | record)

    def screenshot(self, src: Path, name: str, extra: dict[str, Any] | None = None) -> Path:
        """Keep a frame with a provenance sidecar (website media pipeline input)."""
        self._seq += 1
        dst = self.root / "screenshots" / f"{self._seq:03d}-{name}.png"
        shutil.copyfile(src, dst)
        with dst.open("rb") as image:
            header = image.read(24)
        if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError(f"screenshot is not a valid PNG: {dst}")
        width, height = int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")
        environment = dict(self.run.get("environment", {}))
        environment["captured_resolution"] = f"{width}x{height}"
        sidecar = {
            "schema": SIDECAR_SCHEMA,
            "file": dst.name,
            "sha256": frame_sha256(dst),
            "run_id": self.run["run_id"],
            "scenario": self.run.get("scenario"),
            "captured": _now(),
            "t": self.elapsed(),
            "product": self.run.get("product", {}),
            "environment": environment,
        } | (extra or {})
        _dump(dst.with_suffix(".json"), sidecar)
        return dst

    @property
    def assertions(self) -> list[dict[str, Any]]:
        return list(self._assertions)

    def finish(self, result: dict[str, Any]) -> dict[str, Any]:
        if self._actions:
            self._actions.close()
        _dump(self.root / "assertions.json", self._assertions)
        final = {"run_id": self.run["run_id"], "finished": _now(), "wall_s": self.elapsed()} | result
        _dump(self.root / "result.json", final)
        return final


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_bundle(root: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"root": str(root)}
    for name in ("run", "result", "assertions"):
        p = root / f"{name}.json"
        out[name] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    digests = root / "artifact_digests.json"
    out["artifact_digests"] = json.loads(digests.read_text(encoding="utf-8")) if digests.exists() else None
    actions = root / "actions.jsonl"
    out["actions"] = (
        [json.loads(line) for line in actions.read_text(encoding="utf-8").splitlines() if line.strip()]
        if actions.exists()
        else []
    )
    shots = sorted((root / "screenshots").glob("*.png")) if (root / "screenshots").exists() else []
    out["screenshots"] = [s.name for s in shots]
    recs = (
        sorted(
            r.name
            for r in (root / "recordings").iterdir()
            if r.is_file() and r.suffix in {".mkv", ".mp4", ".webm"}
        )
        if (root / "recordings").exists()
        else []
    )
    out["recordings"] = recs
    return out
