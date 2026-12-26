"""Generate the GeoPreviewer catalog. No plugin code is imported or executed."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
MB = 1024 ** 2
LEGACY_HOST = (5, 0, 3, 0)
PANEL_HOST = (5, 1, 0, 0)
# Snapshot of 5.0.3 --plugin capabilities. The only addition in 5.1 is worker.panel.
API_11 = frozenset(json.loads((ROOT / "schemas/api-1.1-capabilities.json").read_bytes()))


class UnsupportedContract(ValueError):
    """The package bytes, after identity and hash checks, exclude this host."""


def check(ok, message):
    if not ok:
        raise ValueError(message)


def parse(data):
    def unique(pairs):
        check(len(dict(pairs)) == len(pairs), "duplicate JSON key")
        return dict(pairs)
    value = json.loads(data, object_pairs_hook=unique)
    json.dumps(value, ensure_ascii=False).encode("utf-8")
    return value


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    content = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if path.name == "index.json":
        check(len(content) <= 16 * MB, "index exceeds GeoMarket limit")
    tmp.write_bytes(content)
    tmp.replace(path)


def version(value):
    check(re.fullmatch(r"\d{1,9}(?:\.\d{1,9}){1,3}", value, re.ASCII), "invalid version")
    fields = tuple(map(int, value.split(".")))
    return fields + (0,) * (4 - len(fields))


def repo_parts(url):
    match = re.fullmatch(r"https://(github\.com|gitee\.com)/([A-Za-z0-9_-]+)/(GPPlugins-[A-Za-z0-9_.-]+)", url)
    check(match, "invalid repository")
    return match.groups()


def validate_id(pid):
    check(re.fullmatch(r"[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)*", pid) and len(pid) <= 80, "invalid id")


def revoked(blocked, pid, number):
    prefix = pid + "@"
    return any(version(rule[len(prefix):]) == version(number) for rule in blocked if rule.startswith(prefix))


def registry(folder):
    entries, urls = {}, set()
    for group in ("official", "community"):
        for item in parse((folder / (group + ".json")).read_bytes()):
            pid, url = item["id"], item["repository"]
            _, _, name = repo_parts(url)
            official = group == "official"
            validate_id(pid)
            check(pid not in entries and url.lower() not in urls, "duplicate registration")
            check(official == name.lower().startswith("gpplugins-official-"), "reserved prefix")
            entries[pid] = {"id": pid, "repository": url, "official": official}
            urls.add(url.lower())
    blocked = parse((folder / "blocked.json").read_bytes())
    check(isinstance(blocked, list) and all(isinstance(x, str) for x in blocked), "invalid blocklist")
    for rule in blocked:
        if "@" in rule:
            pid, number = rule.split("@", 1)
            validate_id(pid)
            version(number)
    return entries, {x.lower() for x in blocked}


def clean(path):
    check(path and not re.search(r"[:\\?#%\x00-\x1f]", path)
          and all(p not in ("", ".", "..") for p in path.split("/")), "invalid asset path")
    return path


def validate(release, entry):
    check(release["id"] == entry["id"] and release["channel"] == "stable", "release identity/channel")
    version(release["version"])
    host = release["host"]
    check(version(host["minVersion"]) < version(host["maxVersionExclusive"]), "invalid host range")
    check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\.gpplugin", release["package"]), "unsafe package name")
    check(not re.match(r"(CON|NUL|AUX|PRN|COM[1-9]|LPT[1-9])\.", release["package"], re.I), "reserved filename")
    check(re.fullmatch("[0-9a-f]{64}", release["sha256"]), "invalid sha256")


def minimum_api(manifest, host):
    """Check the embedded contract before exposing a package to either host."""
    check(manifest.get("apiVersion") == "1", "unsupported plugin API")
    check(manifest.keys() <= {"id", "name", "version", "apiVersion", "contributes", "permissions",
          "dependencies", "script", "managed", "extensions", "mcpTools", "author", "worker",
          "minApiVersion", "requires", "optional", "presentation", "dependencyVersions", "agent"},
          "unknown plugin field")
    minimum = manifest.get("minApiVersion", "1.0")
    check(minimum in ("1.0", "1.1", "1.2"), "unsupported minApiVersion")
    if minimum == "1.2":
        check(version(host["minVersion"]) >= PANEL_HOST, "API 1.2 requires host >= 5.1")

    def capabilities(key):
        names = manifest.get(key, [])
        check(isinstance(names, list) and len(names) <= 256 and
              all(isinstance(n, str) and len(n) <= 96 and
                  re.fullmatch(r"[a-z][a-zA-Z0-9_-]*(?:\.[a-zA-Z0-9_-]+)*", n) for n in names)
              and len(names) == len(set(names)), "invalid " + key)
        return set(names)

    required = capabilities("requires")
    check(not required.intersection(capabilities("optional")), "required and optional overlap")
    check(required <= API_11 | {"worker.panel"}, "unsupported required capability")
    worker = manifest.get("worker")
    check(worker is None or isinstance(worker, dict), "invalid worker")
    permissions = manifest.get("permissions", [])
    check(isinstance(permissions, list) and ("worker.run" in permissions) == (worker is not None),
          "worker permission mismatch")
    check(("managed.run" in permissions) == (manifest.get("managed") is not None), "managed permission mismatch")
    if "worker.panel" in required:
        check(minimum == "1.2" and worker and worker.get("protocol") in ("jsonl/1", "frame/1") and
              (worker["protocol"] == "jsonl/1" or manifest.get("managed") is not None) and
              manifest.get("script") is None and manifest.get("mcpTools") is None and
              manifest.get("contributes", {}).get("panels") and worker.get("inventory"),
              "invalid worker.panel contract")
    elif worker is not None:
        # API 1.1 rejects unknown fields even if their JSON value is null.
        check(worker.keys() <= {"entries", "files", "lifetime"} and manifest.get("managed") is None,
              "panel worker must declare worker.panel")
    return minimum


def build(entry, release, read, package, download):
    validate(release, entry)
    manifest = parse(read("plugin.json"))
    meta = parse(read("marketplace.json"))
    check(manifest["id"] == entry["id"] and manifest["version"] == release["version"], "wrong manifest")
    check(isinstance(manifest["name"], str) and 0 < len(manifest["name"].strip()) <= 128, "invalid name")
    check(type(meta["schemaVersion"]) is int and meta["schemaVersion"] == 1, "marketplace schema")
    check(re.fullmatch("[a-z][a-z0-9-]{0,63}", meta["category"]), "invalid category")
    for key in ("tags", "languages", "screenshots"):
        values = meta.get(key, [])
        check(isinstance(values, list) and len(values) <= 32 and
              all(isinstance(v, str) and 0 < len(v.strip()) <= 256 for v in values), "invalid " + key)
    for key in ("icon", "banner", "changelog"):
        if key in meta:
            clean(meta[key])
    for path in meta.get("screenshots", []):
        clean(path)
    doc = clean(meta.get("readme", "README.md"))
    check(doc.lower().endswith(".md"), "expected Markdown")
    readme = read(doc).decode("utf-8-sig").strip()
    check(readme and len(readme.encode("utf-8")) <= 256 * 1024, "README empty or over 256 KiB")
    summary = next((line.strip() for line in readme.splitlines() if line.strip()
                    and not line.lstrip().startswith(("#", "[", "!", "<", "|", "---"))), manifest["name"])
    check(0 < package.stat().st_size <= 1024 * MB, "invalid file size")
    with package.open("rb") as stream:
        check(hashlib.file_digest(stream, "sha256").hexdigest() == release["sha256"], "package hash mismatch")
    with zipfile.ZipFile(package) as archive:
        check(archive.namelist().count("plugin.json") == 1, "missing/duplicate plugin.json")
        check(archive.getinfo("plugin.json").file_size <= MB, "oversized plugin.json")
        embedded = parse(archive.read("plugin.json"))
        check(all(embedded[k] == manifest[k] for k in ("id", "version", "name")), "different embedded manifest")
        try:
            minimum = minimum_api(embedded, release["host"])
        except ValueError as error:
            raise UnsupportedContract(str(error)) from error
        check(all(embedded.get(k) == manifest.get(k) for k in ("apiVersion", "minApiVersion", "requires")),
              "different embedded API")
    author = "春花的旺财" if entry["official"] else (embedded.get("author") or repo_parts(entry["repository"])[1])
    check(isinstance(author, str) and 0 < len(author.strip()) <= 100, "invalid author")
    try:
        changelog = read(clean(meta.get("changelog", "CHANGELOG.md"))).decode("utf-8-sig").strip()
        check(len(changelog.encode()) <= 512 * 1024, "oversized changelog")
    except HTTPError as ex:
        if ex.code != 404:
            raise
        changelog = ""
    except (FileNotFoundError, KeyError):
        changelog = ""
    permissions = embedded.get("permissions", [])
    check(len(permissions) <= 256 and all(isinstance(p, str) and 0 < len(p) <= 96 for p in permissions),
          "invalid permissions")
    runtime = (".NET + Worker" if embedded.get("worker") else ".NET") if embedded.get("managed") else (
        "Python Worker" if embedded.get("script") or "script.run" in permissions else
        "Worker" if embedded.get("worker") else "JSON")
    return {**entry, "name": manifest["name"], "author": author.strip(), "version": manifest["version"],
            "description": summary[:180], "category": meta["category"], "download": download,
            "sha256": release["sha256"], "minVersion": release["host"]["minVersion"],
            "maxVersionExclusive": release["host"]["maxVersionExclusive"],
            "minApiVersion": minimum, "requires": embedded.get("requires", []),
            "packageBytes": package.stat().st_size, "runtime": runtime, "permissions": permissions,
            "readme": readme, "tags": meta.get("tags", []), "_changelog": changelog}


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0)


def store_detail(output, item):
    # The digest is the filename. A stale mirror can never substitute a
    # description from another version or repository.
    if "_changelog" not in item:
        return dict(item)
    row = dict(item)
    detail = {k: row[k] for k in ("id", "version", "repository", "sha256", "readme")}
    detail["changelog"] = row.pop("_changelog")
    detail["body"] = row.pop("_body", "")
    payload = (json.dumps(detail, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    check(len(payload) <= 2 * MB, "oversized detail")
    digest = hashlib.sha256(payload).hexdigest()
    dest = output / "details" / (digest + ".json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists() or dest.read_bytes() != payload:
        tmp = dest.with_suffix(".tmp")
        tmp.write_bytes(payload)
        tmp.replace(dest)
    row["detailSha256"] = digest
    return row


def expand_prior(output, row):
    digest = row.get("detailSha256")
    if not digest:
        return row
    check(re.fullmatch("[0-9a-f]{64}", digest), "invalid detail hash")
    raw = (output / "details" / (digest + ".json")).read_bytes()
    check(hashlib.sha256(raw).hexdigest() == digest, "corrupt detail")
    doc = parse(raw)
    check(all(doc[k] == row[k] for k in ("id", "version", "repository", "sha256")), "wrong detail")
    return {**row, "readme": doc["readme"], "_body": doc["body"], "_changelog": doc["changelog"]}


def write_index(output, items, metadata=None):
    # Older GeoMarket rejects duplicate IDs and ignores unknown top-level fields.
    releases = sorted((store_detail(output, x) for x in items), key=lambda i: (i["id"], version(i["version"])))
    legacy = {}
    for item in releases:
        if (item.get("minApiVersion", "1.0") in ("1.0", "1.1") and
                version(item["minVersion"]) <= LEGACY_HOST < version(item["maxVersionExclusive"])):
            legacy[item["id"]] = item
    # Keep inline Markdown for installed old readers. Only one copy per ID.
    compact = [{**row, "readme": ""} if row.get("detailSha256") else row for row in releases]
    data = {"schemaVersion": 1, "plugins": list(legacy.values()), "releases": compact,
            "repositories": metadata or {}}
    path = output / "index.json"
    if path.exists():
        prior = parse(path.read_bytes())
        prior.pop("generatedAt", None)
        if prior == data:
            return
    write(path, {**data, "generatedAt": utcnow().isoformat()})


def offline(sources, output, entries, blocked):
    items, packages = {}, {}
    for src in sources:
        origin = subprocess.check_output(["git", "-C", str(src), "remote", "get-url", "origin"],
                                         text=True).strip().removesuffix(".git")
        manifest = parse((src / "plugin.json").read_bytes())
        pid, number = manifest["id"], manifest["version"]
        key = pid, version(number)
        entry = entries[pid]
        check(entry["repository"] == origin and origin.lower() not in blocked
              and pid not in blocked and not revoked(blocked, pid, number) and key not in items,
              "blocked, duplicate or mismatched source")
        dist = src / "dist" / number
        release = parse((dist / "release.json").read_bytes())
        validate(release, entry)
        name = release["package"]
        check(name.casefold() not in packages, "duplicate package filename")
        package = dist / name
        def read(relative):
            path = (src / relative).resolve()
            check(path.is_relative_to(src.resolve()) and path.stat().st_size <= MB, "unsafe file")
            return path.read_bytes()
        items[key] = build(entry, release, read, package, name)
        packages[name.casefold()] = package
    output.mkdir(parents=True, exist_ok=True)
    for package in packages.values():
        shutil.copyfile(package, output / package.name)
    write_index(output, items.values())


APIS = {"github.com": "https://api.github.com", "gitee.com": "https://gitee.com/api/v5"}
_api_limited = False


class AssetRedirect(HTTPRedirectHandler):
    """Only permit HTTPS asset CDN redirects; repository renames require review."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        src = urlsplit(req.full_url)
        check(parsed.scheme == "https" and not parsed.fragment, "unexpected redirect")
        if src.netloc == "gitee.com":
            release = re.fullmatch(r"(/[\w-]+/GPPlugins-[\w.-]+)/releases/download/[^/]+/([^/]+)", src.path)
            attachment = re.fullmatch(r"/[\w-]+/GPPlugins-[\w.-]+/attach_files/\d+/download/([^/]+)", src.path)
            raw = parsed.netloc == "raw.giteeusercontent.com" and parsed.path == src.path and \
                re.match(r"/[\w-]+/GPPlugins-[\w.-]+/raw/v[0-9.]+/", src.path)
            asset = release and parsed.netloc == "gitee.com" and re.fullmatch(
                re.escape(release[1])+r"/attach_files/\d+/download/"+re.escape(release[2]), parsed.path)
            cdn = attachment and parsed.netloc == "foruda.gitee.com" and re.fullmatch(
                r"/attach_file/\d+/"+re.escape(attachment[1]), parsed.path, re.I)
            check(raw or asset or cdn, "unexpected Gitee redirect")
        else:
            check(src.netloc == "github.com" and "/releases/download/" in src.path and
                  parsed.netloc in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"},
                  "unexpected redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url):
    req = Request(url, headers={"User-Agent": "GeoPreviewer-PluginRegistry/1"})
    # No token on raw, download, CDN or mirror requests (including redirects).
    token = os.environ.get("CATALOG_GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        req.add_unredirected_header("Authorization", "Bearer " + token)
        req.add_header("Accept", "application/vnd.github+json")
        cached = api_cache(url)
        if cached and cached.is_file() and cached.with_suffix(".etag").is_file():
            req.add_unredirected_header("If-None-Match", cached.with_suffix(".etag").read_text("ascii").strip())
    return build_opener(AssetRedirect()).open(req, timeout=25)


def api_cache(url):
    folder = os.environ.get("CATALOG_API_CACHE")
    if folder and os.environ.get("CATALOG_GITHUB_TOKEN") and url.startswith("https://api.github.com/"):
        return Path(folder) / (hashlib.sha256(url.encode()).hexdigest() + ".json")


def fetch(url):
    global _api_limited
    if _api_limited and url.startswith("https://api.github.com/"):
        raise OSError("GitHub API paused until next sync")
    cached = api_cache(url)
    try:
        with request(url) as response:
            data = response.read(4 * MB + 1)
            check(len(data) <= 4 * MB, "oversized response")
            if cached and response.headers.get("ETag"):
                parse(data)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(data)
                cached.with_suffix(".etag").write_text(response.headers["ETag"], encoding="ascii")
            return data
    except HTTPError as ex:
        if ex.code == 304 and cached and cached.is_file():
            return cached.read_bytes()
        if url.startswith("https://api.github.com/") and (ex.code == 429 or
                ex.code == 403 and ex.headers and
                (ex.headers.get("X-RateLimit-Remaining") == "0" or ex.headers.get("Retry-After"))):
            _api_limited = True
        raise


def save_package(url, package):
    with request(url) as src, package.open("xb") as out:
        size = 0
        while data := src.read(MB):
            size += len(data)
            check(size <= 1024 * MB, "oversized package")
            out.write(data)


def search(domain, fetch_page=fetch):
    github = domain == "github.com"
    for query in (["GPPlugins- in:name", "topic:geopreviewer-plugin"] if github else ["GPPlugins-"]):
        for page in range(1, 11):
            params = urlencode({"q": query, "page": page, "per_page": 50})
            result = parse(fetch_page(f"{APIS[domain]}/search/repositories?{params}"))
            rows = result["items"] if github else result
            check(isinstance(rows, list), "invalid search result")
            for row in rows:
                url = "https://" + domain + "/" + row["full_name"]
                if row.get("fork") or row.get("archived") or row.get("private"):
                    continue
                try:
                    _, _, name = repo_parts(url)
                except ValueError:
                    continue
                if not name.lower().startswith("gpplugins-official-"):
                    yield url
            if len(rows) < 50:
                break


def discover(entries, blocked):
    known = {entry["repository"].lower() for entry in entries.values()} | blocked
    candidates, failed = set(), []
    for domain in APIS:
        try:
            for url in search(domain):
                if url.lower() not in known:
                    candidates.add(url)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"::warning::{domain}: {error}", file=sys.stderr)
            failed.append(domain)
    write(ROOT / "candidates.json", {"repositories": sorted(candidates), "unavailable": failed})
    return sorted(candidates)


def stable_releases(repo):
    domain, owner, project = repo_parts(repo)
    api = f"{APIS[domain]}/repos/{owner}/{project}"
    # A maintenance release can be newer by date but lower by version, and may
    # never be marked "latest". Walk stable tags independently of that label.
    for page in range(1, 11):
        rows = parse(fetch(f"{api}/releases?page={page}&per_page=20"))
        check(isinstance(rows, list), "invalid releases response")
        for row in rows:
            if (isinstance(row, dict) and not row.get("draft") and not row.get("prerelease")
                    and isinstance(row.get("tag_name"), str) and row["tag_name"].startswith("v")):
                yield row
        if len(rows) < 20:
            return


def remote(entry, row, reserved, blocked, known):
    repo = entry["repository"]
    domain, owner, project = repo_parts(repo)
    tag = row["tag_name"]
    key = version(tag[1:])

    def asset(name):
        matches = [a for a in row["assets"] if a["name"] == name]
        check(len(matches) == 1, "missing or duplicate release asset: " + name)
        url = matches[0]["browser_download_url"]
        check(url == f"{repo}/releases/download/{tag}/{name}", "unexpected release URL")
        return url

    descriptor = asset("release.json")
    descriptor_digest = next(a.get("digest") for a in row["assets"] if a["name"] == "release.json")
    prior = known.get(key)
    if (prior and prior.get("detailSha256") and descriptor_digest and
            prior.get("descriptorDigest") == descriptor_digest and prior["version"] == tag[1:]):
        name = prior["download"].split("/")[-1]
        check(asset(name) == prior["download"], "replaced artifact")
        content_digest = next(a.get("digest") for a in row["assets"] if a["name"] == name)
        if content_digest == "sha256:" + prior["sha256"]:
            return prior
    raw_descriptor = fetch(descriptor)
    if descriptor_digest:
        check(descriptor_digest == "sha256:" + hashlib.sha256(raw_descriptor).hexdigest(), "wrong release.json digest")
    release = parse(raw_descriptor)
    if "id" not in entry:
        validate_id(release["id"])
        check(release["id"] not in reserved, "reserved or blocked id")
        entry = {**entry, "id": release["id"]}
    validate(release, entry)
    check("v" + release["version"] == tag, "release tag mismatch")
    check(not revoked(blocked, entry["id"], release["version"]), "withdrawn release")
    base = (f"https://raw.githubusercontent.com/{owner}/{project}/{tag}/"
            if domain == "github.com" else f"{repo}/raw/{tag}/")
    download = asset(release["package"])
    if key in known:
        prior = known[key]
        check(prior["version"] == release["version"] and prior["sha256"] == release["sha256"]
              and prior["download"] == download, "replaced artifact")
        check(all(prior[k] == release["host"][k] for k in ("minVersion", "maxVersionExclusive")),
              "changed host range")
        # Retain the verified package pin. Never transfer a large model again
        # just to read the same API declaration every six hours.
        if "detailSha256" in prior and "minApiVersion" in prior:
            return prior
    with tempfile.TemporaryDirectory() as tmp:
        package = Path(tmp) / release["package"]
        save_package(download, package)
        try:
            item = build(entry, release, lambda path: fetch(base + path), package, download)
            if descriptor_digest:
                item["descriptorDigest"] = descriptor_digest
            return item
        except UnsupportedContract:
            # During migration, don't keep a legacy pin after verifying its
            # actual bytes and finding a contradictory API declaration.
            known.pop(key, None)
            raise


def scan(entry, blocked, previous=(), reserved=(), history=None):
    known = {version(p["version"]): p for p in previous
             if all(p[k] == v for k, v in entry.items()) and not revoked(blocked, p["id"], p["version"])}
    repo = entry["repository"]
    observed = {}
    try:
        for row in stable_releases(repo):
            try:
                number = row["tag_name"][1:]
                published = row.get("published_at")
                key = version(number)
                if published and isinstance(published, str):
                    datetime.fromisoformat(published)
                    observed[number] = published
                item = remote(entry, row, reserved, blocked, known)
                if "id" not in entry:
                    entry = {**entry, "id": item["id"]}
                if number in observed:
                    item["published"] = observed[number]
                if isinstance(row.get("body"), str) and "_changelog" in item:
                    item["_body"] = row["body"][:65536]
                known[key] = item
            except Exception as error:  # One bad asset must not hide valid siblings.
                print(f"::warning::{repo} release rejected: {error}", file=sys.stderr)
    except Exception as error:
        print(f"::warning::{repo} unavailable: {error}", file=sys.stderr)
    else:
        if history is not None:
            history[repo] = observed
    return list(known.values())


def repository_metadata(items, history, previous):
    metadata = {}
    by_id = {}
    for item in items:
        by_id.setdefault(item["id"], []).append(item)
    for pid, group in by_id.items():
        repo = group[0]["repository"]
        prior = previous.get(pid, {})
        meta = dict(prior) if prior.get("repository") == repo else {"repository": repo}
        if repo in history:
            tags = history[repo]
            meta["other"] = [{"version": k, "published": v} for k, v in tags.items()
                             if not any(version(it["version"]) == version(k) for it in group)][:100]
        if repo.startswith("https://github.com/") and repo in history and history[repo]:
            now = utcnow()
            if "starsCheckedAt" not in meta or (now-datetime.fromisoformat(meta["starsCheckedAt"])).total_seconds() >= 86400:
                try:
                    info = parse(fetch(APIS["github.com"] + "/repos/" + repo[19:]))
                    count = info["stargazers_count"]
                    check(type(count) is int and 0 <= count <= 2147483647, "invalid star count")
                    meta.update(stars=count, starsCheckedAt=now.isoformat())
                except (OSError, ValueError, TypeError, KeyError) as error:
                    print(f"::warning::{pid}: star count unavailable: {error}", file=sys.stderr)
        metadata[pid] = meta
    return metadata


def refresh(entries, blocked, output, candidates=()):
    prior = parse((output / "index.json").read_bytes())
    by_id, history = {}, {}
    for item in prior.get("releases", prior["plugins"]):
        if item["id"] in entries and not revoked(blocked, item["id"], item["version"]):
            by_id.setdefault(item["id"], []).append(expand_prior(output, item))
    items = []
    for pid, entry in entries.items():
        if pid in blocked or entry["repository"].lower() in blocked:
            continue
        items.extend(scan(entry, blocked, by_id.get(pid, ()), history=history))
    known = {e["repository"].lower() for e in entries.values()} | blocked
    for url in candidates:
        if url.lower() in known:
            continue
        try:
            _, _, name = repo_parts(url)
            if name.lower().startswith("gpplugins-official-"):
                continue
            entry = {"repository": url, "official": False}
            found = scan(entry, blocked, reserved=entries.keys() | blocked, history=history)
            if not found:
                continue
            pid = found[0]["id"]
            entries[pid] = {**entry, "id": pid}
            known.add(url.lower())
            items.extend(found)
        except Exception as error:
            print(f"::warning::{url} rejected: {type(error).__name__}", file=sys.stderr)
    meta = repository_metadata(items, history, prior.get("repositories", {}))
    for pid, info in meta.items():
        info["other"] = [v for v in info.get("other", []) if not revoked(blocked, pid, v["version"])]
    write_index(output, items, meta)


def sync(entries, blocked):
    refresh(entries, blocked, ROOT / "catalog", discover(entries, blocked))
    write(ROOT / "registry/community.json",
          [{"id": pid, "repository": entry["repository"]}
           for pid, entry in sorted(entries.items()) if not entry["official"]])


def main():
    cli = argparse.ArgumentParser()
    modes = cli.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("offline")
    local.add_argument("--source", type=Path, action="append", required=True)
    local.add_argument("--output", type=Path, required=True)
    modes.add_parser("discover")
    modes.add_parser("refresh")
    args = cli.parse_args()
    entries, blocked = registry(ROOT / "registry")
    if args.mode == "offline":
        offline(args.source, args.output, entries, blocked)
    elif args.mode == "discover":
        discover(entries, blocked)
    else:
        sync(entries, blocked)


if __name__ == "__main__":
    main()
