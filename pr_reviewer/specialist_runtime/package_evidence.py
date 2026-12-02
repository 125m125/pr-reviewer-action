"""On-demand package inspection. Adapters acquire bytes; archives are never executed."""

from __future__ import annotations

import base64
from collections import OrderedDict
import fnmatch
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
import threading
import time


PACKAGE_SCHEMA = {
    "name": "inspect_dependency",
    "description": (
        "Inspect an exact published dependency version without installing it. Request only "
        "the data needed for an unanswered question. metadata selects fields (e.g. name, "
        "homepage, repository, types, exports); find lists paths by basename or glob; "
        "grep returns literal text matches in a glob; read returns a line slice of one file."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "ecosystem": {"type": "string", "enum": ["npm"]},
            "package": {"type": "string", "description": "Registry package name, e.g. @angular/core."},
            "version": {"type": "string", "description": "Exact version, not a range or tag."},
            "operation": {"type": "string", "enum": ["metadata", "find", "grep", "read"]},
            "fields": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
            "pattern": {"type": "string", "description": "Basename or package-relative glob."},
            "query": {"type": "string", "description": "Literal, case-sensitive text to find."},
            "path": {"type": "string", "description": "Exact package-relative file (including package.json)."},
            "start_line": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "required": ["ecosystem", "package", "version", "operation"],
        "additionalProperties": False,
    },
}

_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
_ARCHIVE_MAX = 8 * 1024 * 1024
_EXPANDED_MAX = 24 * 1024 * 1024
_METADATA_MAX = 512 * 1024
_FILE_MAX = 512 * 1024


def _remaining(timeout, deadline):
    remaining = min(timeout, deadline - time.monotonic()) if deadline is not None else timeout
    if remaining <= 0:
        raise TimeoutError("dependency lookup deadline exceeded")
    return remaining


def _safe_path(value):
    return (
        isinstance(value, str) and 0 < len(value) <= 300 and "\\" not in value and ":" not in value
        and not any(part in {"", ".", ".."} for part in value.split("/"))
        and all(ord(ch) >= 32 for ch in value)
    )


class NpmPackageAdapter:
    """Use the operator's npm config and cache, never the reviewed repository's."""

    def __init__(self, executable="npm"):
        self.executable = executable

    @staticmethod
    def valid_coordinate(package, version):
        return bool(_NAME.fullmatch(package) and _VERSION.fullmatch(version))

    @staticmethod
    def provenance(manifest):
        dist = manifest.get("dist")
        integrity = dist.get("integrity") if isinstance(dist, dict) else None
        if isinstance(integrity, str) and re.fullmatch(r"sha(?:256|384|512)-[A-Za-z0-9+/=]{40,90}", integrity):
            return {"integrity": integrity}
        return {}

    @staticmethod
    def verify_archive(contents, provenance):
        algorithm, _, digest = provenance.get("integrity", "").partition("-")
        if not algorithm or len(contents) > _ARCHIVE_MAX or base64.b64encode(hashlib.new(algorithm, contents).digest()).decode() != digest:
            raise ValueError("package archive failed integrity or size verification")

    @staticmethod
    def files(contents):
        with gzip.GzipFile(fileobj=io.BytesIO(contents)) as stream:
            expanded = stream.read(_EXPANDED_MAX + 1)
        if len(expanded) > _EXPANDED_MAX:
            raise ValueError("expanded package exceeds the inspection size limit")
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
            for member in archive:
                if member.isfile() and member.name.startswith("package/"):
                    yield member.name.removeprefix("package/"), member.size, (
                        lambda member=member: archive.extractfile(member).read()
                    )

    def _invoke(self, args, directory, timeout):
        # A separate cwd prevents checkout-local .npmrc and workspace discovery.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                [self.executable, *args], cwd=directory, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
                env={**os.environ, "npm_config_ignore_scripts": "true"},
            )
            if result.returncode or output.tell() > _METADATA_MAX:
                raise ValueError("npm did not return a bounded result for this exact version")
            output.seek(0)
            return json.load(output)

    def metadata(self, package, version, timeout):
        with tempfile.TemporaryDirectory(prefix="review-npm-") as directory:
            return self._invoke(["view", f"{package}@{version}", "--json", "--ignore-scripts", "--workspaces=false"], directory, timeout)

    def archive(self, package, version, timeout):
        with tempfile.TemporaryDirectory(prefix="review-npm-") as directory:
            rows = self._invoke(
                ["pack", f"{package}@{version}", "--json", "--ignore-scripts", "--workspaces=false"],
                directory, timeout,
            )
            name = rows[0].get("filename") if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else None
            if not _safe_path(name) or "/" in name or not name.endswith(".tgz"):
                raise ValueError("npm did not return a package archive")
            path = Path(directory, name)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > _ARCHIVE_MAX:
                raise ValueError("package archive is unavailable or exceeds the size limit")
            return path.read_bytes()


class PackageEvidence:
    def __init__(self, adapters=None):
        self.adapters = {"npm": NpmPackageAdapter()} if adapters is None else adapters
        self._metadata = OrderedDict()
        self._archives = OrderedDict()
        self._lock = threading.Lock()

    def schema(self):
        properties = dict(PACKAGE_SCHEMA["parameters"]["properties"])
        properties["ecosystem"] = {"type": "string", "enum": sorted(self.adapters)}
        return {**PACKAGE_SCHEMA, "parameters": {**PACKAGE_SCHEMA["parameters"], "properties": properties}}

    def _cached(self, cache, key, get, maximum):
        with self._lock:
            if key in cache:
                cache.move_to_end(key)
                return cache[key]
        value = get()
        with self._lock:
            cache[key] = value
            cache.move_to_end(key)
            if len(cache) > maximum:
                cache.popitem(last=False)
        return value

    def lookup(self, args, max_bytes, timeout, deadline):
        ecosystem, package, version = (args.get(key) for key in ("ecosystem", "package", "version"))
        if not (
            isinstance(ecosystem, str) and ecosystem in self.adapters
            and isinstance(package, str) and len(package) <= 214
            and isinstance(version, str) and len(version) <= 100
            and self.adapters[ecosystem].valid_coordinate(package, version)
        ):
            raise ValueError("provide a supported ecosystem, registry package name and exact version")
        operation = args.get("operation")
        if operation not in ("metadata", "find", "grep", "read"):
            raise ValueError("choose metadata, find, grep, or read")
        fields, pattern, query, path = (args.get(key) for key in ("fields", "pattern", "query", "path"))
        if operation == "metadata" and not (
            isinstance(fields, list) and 0 < len(fields) <= 12
            and all(isinstance(field, str) and 0 < len(field) <= 80 for field in fields)
        ):
            raise ValueError("request 1–12 metadata fields explicitly")
        if operation in ("find", "grep") and not _safe_path(pattern):
            raise ValueError("provide a basename or package-relative glob")
        if operation == "grep" and not (isinstance(query, str) and 0 < len(query) <= 200 and "\n" not in query):
            raise ValueError("provide a short literal text query")
        if operation == "read" and not _safe_path(path):
            raise ValueError("provide an exact package-relative file path")
        limit, start = args.get("limit", 20), args.get("start_line", 1)
        if type(limit) is not int or not 1 <= limit <= 50 or type(start) is not int or start < 1:
            raise ValueError("provide positive line/limit values (limit at most 50)")
        key = (ecosystem, package, version)
        adapter = self.adapters[ecosystem]
        deadline = min(deadline, time.monotonic() + timeout) if deadline is not None else time.monotonic() + timeout
        manifest = self._cached(
            self._metadata, key, lambda: adapter.metadata(package, version, _remaining(timeout, deadline)), 12,
        )
        if not isinstance(manifest, dict) or (manifest.get("name"), manifest.get("version")) != (package, version):
            raise ValueError("registry metadata did not confirm the requested package and exact version")
        provenance = adapter.provenance(manifest)
        result = {"ecosystem": ecosystem, "package": package, "version": version,
                  "operation": operation, "truncated": False, **provenance}
        def append(target, item):
            target.append(item)
            if len(json.dumps(result, ensure_ascii=False).encode()) > max_bytes:
                target.pop()
                result["truncated"] = True
                return False
            return True

        if operation == "metadata":
            result["metadata"] = selected = {}
            for field in dict.fromkeys(fields):
                if field in manifest:
                    selected[field] = manifest[field]
                    if len(json.dumps(result, ensure_ascii=False).encode()) > max_bytes:
                        del selected[field]
                        result["truncated"] = True
            return result
        if not provenance:
            raise ValueError("registry did not provide supported package provenance")
        def acquire():
            contents = adapter.archive(package, version, _remaining(timeout, deadline))
            adapter.verify_archive(contents, provenance)
            return contents
        contents = self._cached(self._archives, (*key, json.dumps(provenance, sort_keys=True)), acquire, 3)
        result_key = {"find": "paths", "read": "lines", "grep": "matches"}[operation]
        result[result_key] = rows = []
        found_path = False
        for relative, size, read_file in adapter.files(contents):
            _remaining(timeout, deadline)
            if not _safe_path(relative):
                continue
            if operation == "read":
                if relative != path:
                    continue
                found_path = True
            elif not (
                fnmatch.fnmatchcase(relative, pattern)
                or ("/" not in pattern and fnmatch.fnmatchcase(PurePosixPath(relative).name, pattern))
                or (pattern.startswith("**/") and fnmatch.fnmatchcase(relative, pattern[3:]))
            ):
                continue
            if operation == "find":
                if len(rows) >= limit or not append(rows, relative):
                    result["truncated"] = True
                    break
                continue
            if size > _FILE_MAX:
                if operation == "read":
                    raise ValueError("file exceeds the text inspection size limit")
                result["truncated"] = True
                continue
            text = read_file().decode("utf-8", errors="replace")
            if "\x00" in text or "\ufffd" in text:
                if operation == "read":
                    raise ValueError("file is not UTF-8 text")
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if operation == "read" and number < start or operation == "grep" and query not in line:
                    continue
                column = line.find(query) if operation == "grep" else 0
                offset = max(0, column - 200)
                row = {"path": relative, "line": number, "text": line[offset:offset + 1000]}
                if operation == "grep":
                    row["column"] = column + 1
                if len(rows) >= limit or not append(rows, row):
                    result["truncated"] = True
                    break
                if len(line) > 1000:
                    result["truncated"] = True
            if operation == "read" or len(rows) >= limit:
                break
        if operation == "read" and not found_path:
            raise ValueError("file not found in this published package")
        return result
