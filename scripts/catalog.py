"""Generate the GeoPreviewer catalog. No plugin code is imported or executed."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
MB = 1024 ** 2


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
    author = "春花的旺财" if entry["official"] else (embedded.get("author") or repo_parts(entry["repository"])[1])
    check(isinstance(author, str) and 0 < len(author.strip()) <= 100, "invalid author")
    return {**entry, "name": manifest["name"], "author": author.strip(), "version": manifest["version"],
            "description": summary[:180], "category": meta["category"], "download": download,
            "sha256": release["sha256"], "minVersion": release["host"]["minVersion"],
            "maxVersionExclusive": release["host"]["maxVersionExclusive"],
            "readme": readme, "tags": meta.get("tags", [])}


def write_index(output, items):
    write(output / "index.json", {"schemaVersion": 1, "plugins": sorted(items, key=lambda i: i["id"])})


def offline(sources, output, entries, blocked):
    items, packages = {}, {}
    for src in sources:
        origin = subprocess.check_output(["git", "-C", str(src), "remote", "get-url", "origin"],
                                         text=True).strip().removesuffix(".git")
        manifest = parse((src / "plugin.json").read_bytes())
        pid, number = manifest["id"], manifest["version"]
        version(number)
        entry = entries[pid]
        check(entry["repository"] == origin and origin.lower() not in blocked
              and pid not in blocked and pid not in items, "blocked, duplicate or mismatched source")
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
        items[pid] = build(entry, release, read, package, name)
        packages[name.casefold()] = package
    output.mkdir(parents=True, exist_ok=True)
    for package in packages.values():
        shutil.copyfile(package, output / package.name)
    write_index(output, items.values())


APIS = {"github.com": "https://api.github.com", "gitee.com": "https://gitee.com/api/v5"}


class AssetRedirect(HTTPRedirectHandler):
    """Only permit HTTPS asset CDN redirects; repository renames require review."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        allowed = {"release-assets.githubusercontent.com", "objects.githubusercontent.com", "gitee.com", "gitee.com.cn",
                   "raw.giteeusercontent.com", "foruda.gitee.com"}
        check(parsed.scheme == "https" and parsed.netloc in allowed, "unexpected redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url):
    req = Request(url, headers={"User-Agent": "GeoPreviewer-PluginRegistry/1"})
    return build_opener(AssetRedirect()).open(req, timeout=25)


def fetch(url):
    with request(url) as response:
        data = response.read(4 * MB + 1)
        check(len(data) <= 4 * MB, "oversized response")
        return data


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


def remote(entry, reserved=()):
    repo = entry["repository"]
    domain, owner, project = repo_parts(repo)
    api = f"{APIS[domain]}/repos/{owner}/{project}"
    try:
        latest = parse(fetch(api + "/releases/latest"))
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    check(not latest.get("draft") and not latest.get("prerelease"), "stable release required")
    tag = latest["tag_name"]
    check(tag.startswith("v"), "release tag must be v<version>")
    version(tag[1:])

    def asset(name):
        matches = [a for a in latest["assets"] if a["name"] == name]
        check(len(matches) == 1, "missing or duplicate release asset: " + name)
        url = matches[0]["browser_download_url"]
        check(url == f"{repo}/releases/download/{tag}/{name}", "unexpected release URL")
        return url

    release = parse(fetch(asset("release.json")))
    if "id" not in entry:
        validate_id(release["id"])
        check(release["id"] not in reserved, "reserved or blocked id")
        entry = {**entry, "id": release["id"]}
    validate(release, entry)
    check("v" + release["version"] == tag, "release tag mismatch")
    base = (f"https://raw.githubusercontent.com/{owner}/{project}/{tag}/"
            if domain == "github.com" else f"{repo}/raw/{tag}/")
    download = asset(release["package"])
    with tempfile.TemporaryDirectory() as tmp:
        package = Path(tmp) / release["package"]
        save_package(download, package)
        return build(entry, release, lambda path: fetch(base + path), package, download)


def refresh(entries, blocked, output, candidates=()):
    prior = parse((output / "index.json").read_bytes())["plugins"]
    by_id = {p["id"]: p for p in prior}
    items = []
    for pid, entry in entries.items():
        if pid in blocked or entry["repository"].lower() in blocked:
            continue
        previous = by_id.get(pid)
        if previous and any(previous[k] != v for k, v in entry.items()):
            previous = None
        try:
            item = remote(entry)
            if not item:
                print(f"::warning::{pid}: no public release")
                item = previous
            elif previous:
                check(version(item["version"]) >= version(previous["version"]), "downgrade")
                if item["version"] == previous["version"]:
                    check(item["sha256"] == previous["sha256"], "replaced artifact")
        except Exception as error:  # A corrupt package must not interrupt other repositories.
            print(f"::warning::{pid} rejected: {error}", file=sys.stderr)
            item = previous
        if item:
            items.append(item)
    known = {e["repository"].lower() for e in entries.values()} | blocked
    for url in candidates:
        if url.lower() in known:
            continue
        try:
            _, _, name = repo_parts(url)
            if name.lower().startswith("gpplugins-official-"):
                continue
            entry = {"repository": url, "official": False}
            item = remote(entry, entries.keys() | blocked)
            if not item:
                continue
            entries[item["id"]] = {**entry, "id": item["id"]}
            known.add(url.lower())
            items.append(item)
        except Exception as error:
            print(f"::warning::{url} rejected: {type(error).__name__}", file=sys.stderr)
    write_index(output, items)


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
