import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import catalog as c


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.reference = {"id": "demo.tool", "repository": "https://github.com/sample/GPPlugins-Demo"}
        c.write(self.base / "official.json", [])
        c.write(self.base / "community.json", [self.reference])
        c.write(self.base / "blocked.json", [])
        self.entries, _ = c.registry(self.base)
        self.entry = self.entries["demo.tool"]
        self.manifest = {"name": "空间工具", "id": "demo.tool", "version": "1.0.0", "apiVersion": "1"}
        self.market = {"schemaVersion": 1, "category": "spatial", "tags": ["矢量"]}
        self.readme = "# 示例\n\n[链接](README.md)\n\n空间工具说明"
        self.dist = self.base / "dist" / "1.0.0"
        self.dist.mkdir(parents=True)
        self.pkg = self.dist / "Demo-1.0.0.gpplugin"
        with zipfile.ZipFile(self.pkg, "w") as z:
            z.writestr("plugin.json", encoded(self.manifest))
        self.release = {"id": "demo.tool", "version": "1.0.0", "package": self.pkg.name,
                        "channel": "stable", "sha256": hashlib.sha256(self.pkg.read_bytes()).hexdigest(),
                        "host": {"minVersion": "5.0.0", "maxVersionExclusive": "6.0.0"}}

    def build(self):
        data = {"plugin.json": encoded(self.manifest), "marketplace.json": encoded(self.market),
                "README.md": self.readme.encode()}
        return c.build(self.entry, self.release, data.__getitem__, self.pkg, self.pkg.name)

    def release_files(self, number, minimum="5.0.0", api="1.0", **manifest_fields):
        tag = "v" + number
        assets = self.entry["repository"] + "/releases/download/" + tag + "/"
        raw = "https://raw.githubusercontent.com/sample/GPPlugins-Demo/" + tag + "/"
        pkg = "Demo-" + number + ".gpplugin"
        manifest = dict(self.manifest, version=number, minApiVersion=api, **manifest_fields)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("plugin.json", encoded(manifest))
        release = dict(self.release, version=number, package=pkg,
                       sha256=hashlib.sha256(data.getvalue()).hexdigest(),
                       host=dict(self.release["host"], minVersion=minimum))
        row = {"tag_name": tag, "assets": [{"name": name, "browser_download_url": assets + name}
                                          for name in ("release.json", pkg)]}
        return row, {assets + "release.json": encoded(release), assets + pkg: data.getvalue(),
                     raw + "plugin.json": encoded(manifest), raw + "marketplace.json": encoded(self.market),
                     raw + "README.md": self.readme.encode()}

    def test_parallel_maintenance_releases_and_revocation(self):
        api = "https://api.github.com/repos/sample/GPPlugins-Demo/releases?page={}&per_page=20"
        old, a = self.release_files("1.9")
        modern, b = self.release_files("2.0", "5.1", "1.2")
        patch50, d = self.release_files("1.10", "5.0.3", "1.1", requires=["marketplace.dialog"])
        invalid, e = self.release_files("3.0", "5.0", "1.2")
        data = {**a, **b, api.format(1): encoded([modern, old])}
        c.write_index(self.base, [])

        def refresh(blocked=()):
            with patch.object(c, "request", side_effect=lambda url: io.BytesIO(data[url])):
                c.refresh(self.entries, set(blocked), self.base)
            doc = c.parse((self.base / "index.json").read_bytes())
            self.assertEqual(doc["schemaVersion"], 1)
            return tuple([p["version"] for p in doc[k]] for k in ("plugins", "releases"))

        self.assertEqual(refresh(), (["1.9"], ["1.9", "2.0"]))
        # New 5.0 maintenance patch on page two, unchanged 5.1 on page one.
        data.update(d)
        data.update(e)
        data[api.format(1)] = encoded([modern, invalid] + [dict(old, draft=True)] * 18)
        data[api.format(2)] = encoded([dict(old, prerelease=True), patch50])
        with patch("sys.stderr", io.StringIO()) as warnings:
            self.assertEqual(refresh(), (["1.10"], ["1.9", "1.10", "2.0"]))
            self.assertIn("API 1.2 requires", warnings.getvalue())
        data[api.format(1)] = encoded([modern, patch50])
        url = next(key for key in b if key.endswith("release.json"))
        data[url] = encoded(dict(c.parse(b[url]), sha256="0" * 64))
        with patch("sys.stderr", io.StringIO()) as warnings, patch.object(c, "save_package") as download:
            self.assertEqual(refresh(), (["1.10"], ["1.9", "1.10", "2.0"]))
            self.assertIn("replaced artifact", warnings.getvalue())
            download.assert_not_called()
            self.assertEqual(refresh(["demo.tool@1.10.0"]), (["1.9"], ["1.9", "2.0"]))
        self.assertEqual(refresh([self.entry["repository"].lower()]), ([], []))

    def test_legacy_index_migrates_and_preserves_approved_releases(self):
        old = self.build()
        del old["minApiVersion"]
        old.pop("_changelog")
        c.write(self.base / "index.json", {"schemaVersion": 1, "plugins": [old]})
        modern, data = self.release_files("2.0", "5.1.0", "1.2")
        with patch.object(c, "stable_releases", return_value=[modern]), \
                patch.object(c, "request", side_effect=lambda url: io.BytesIO(data[url])):
            c.refresh(self.entries, set(), self.base)
        doc = c.parse((self.base / "index.json").read_bytes())
        self.assertEqual(doc["plugins"], [old])
        self.assertEqual(doc["releases"][1]["minApiVersion"], "1.2")
        with patch.object(c, "stable_releases", return_value=[]):
            c.refresh(self.entries, set(), self.base)
            self.assertEqual(c.parse((self.base / "index.json").read_bytes()), doc)
            reassigned = dict(self.entry, repository="https://github.com/other/GPPlugins-Another")
            c.refresh({"demo.tool": reassigned}, set(), self.base)
            self.assertEqual(c.parse((self.base / "index.json").read_bytes())["releases"], [])

    def test_new_id_only_available_in_51_binds_and_accepts_later_50_backport(self):
        row51, assets51 = self.release_files("2.0", "5.1", "1.2")
        row50, assets50 = self.release_files("1.0.1", "5.0.3", "1.1")
        c.write_index(self.base, [])
        entries = {}
        with patch.object(c, "stable_releases", return_value=[row51]), \
                patch.object(c, "request", side_effect=lambda url: io.BytesIO(assets51[url])):
            c.refresh(entries, set(), self.base, [self.entry["repository"]])
        doc = c.parse((self.base / "index.json").read_bytes())
        self.assertEqual(entries, self.entries)
        self.assertEqual(doc["plugins"], [])
        self.assertEqual([p["version"] for p in doc["releases"]], ["2.0"])
        with patch.object(c, "stable_releases", return_value=[row50]), \
                patch.object(c, "request", side_effect=lambda url: io.BytesIO(assets50[url])):
            c.refresh(entries, set(), self.base)
        doc = c.parse((self.base / "index.json").read_bytes())
        self.assertEqual([p["version"] for p in doc["plugins"]], ["1.0.1"])
        self.assertEqual([p["version"] for p in doc["releases"]], ["1.0.1", "2.0"])

    def test_legacy_pin_cannot_survive_verified_api_mismatch(self):
        row, assets = self.release_files("1.0.0", "5.0.0", "1.2")
        legacy = self.build()
        del legacy["minApiVersion"]
        legacy.pop("_changelog")
        legacy["download"] = next(url for url in assets if url.endswith(".gpplugin"))
        legacy["sha256"] = hashlib.sha256(assets[legacy["download"]]).hexdigest()
        c.write(self.base / "index.json", {"schemaVersion": 1, "plugins": [legacy]})
        with patch.object(c, "stable_releases", return_value=[row]), patch("sys.stderr", io.StringIO()), \
                patch.object(c, "request", side_effect=lambda url: io.BytesIO(assets[url])):
            c.refresh(self.entries, set(), self.base)
        doc = c.parse((self.base / "index.json").read_bytes())
        self.assertEqual(doc["plugins"], [])
        self.assertEqual(doc["releases"], [])

    def test_manifest_rejects_hidden_or_unsupported_requirements(self):
        for overrides in ({"apiVersion": "2"}, {"minApiVersion": "1.20"}, {"requires": ["unknown.capability"]},
                          {"requires": ["worker.panel"]}, {"requires": ["map.draw"], "optional": ["map.draw"]},
                          {"worker": {"protocol": None}, "permissions": ["worker.run"]},
                          {"worker": {"protocol": "jsonl/1"}, "permissions": ["worker.run"]}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                c.minimum_api({**self.manifest, **overrides}, self.release["host"])
        self.assertEqual(c.minimum_api(dict(self.manifest, optional=["worker.panel", "future.feature"]),
                                      self.release["host"]), "1.0")
        # The repository advertises 1.0, the package has a higher floor.
        with zipfile.ZipFile(self.pkg, "w") as archive:
            archive.writestr("plugin.json", encoded(dict(self.manifest, minApiVersion="1.2")))
        self.release["sha256"] = hashlib.sha256(self.pkg.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, "requires host"):
            self.build()

    def test_legacy_projection_boundaries(self):
        item = self.build()
        modern = dict(item, version="2.0", minVersion="5.1")
        expired = dict(item, version="1.1", maxVersionExclusive="5.0.3")
        future = dict(item, version="1.2", minVersion="5.0.3.1")
        c.write_index(self.base, [modern, expired, future])
        self.assertEqual(c.parse((self.base / "index.json").read_bytes())["plugins"], [])
        c.write_index(self.base, [modern, item, expired, future])
        self.assertEqual(c.parse((self.base / "index.json").read_bytes())["plugins"], [c.store_detail(self.base, item)])

    def test_offline_two_versions_of_same_repository(self):
        sources = []
        for number, host, api in (("1.0", "5.0", "1.1"), ("2.0", "5.1", "1.2")):
            src = self.base / number
            dist = src / "dist" / number
            dist.mkdir(parents=True)
            sources.append(src)
            _, files = self.release_files(number, host, api)
            for url, data in files.items():
                name = url.rsplit("/", 1)[1]
                folder = dist if "/download/" in url else src
                (folder / name).write_bytes(data)
        with patch.object(c.subprocess, "check_output", return_value=self.entry["repository"]):
            c.offline(sources, self.base / "output", self.entries, set())
            with self.assertRaisesRegex(ValueError, "duplicate"):
                c.offline(sources * 2, self.base / "output", self.entries, set())
        doc = c.parse((self.base / "output/index.json").read_bytes())
        self.assertEqual([p["version"] for p in doc["plugins"]], ["1.0"])
        self.assertEqual([p["version"] for p in doc["releases"]], ["1.0", "2.0"])

    def test_registration_list(self):
        entries, _ = c.registry(c.ROOT / "registry")
        for pid in ("geo.spatial", "geo.network", "geo.market"):
            self.assertTrue(entries[pid]["official"])
            self.assertTrue(entries[pid]["repository"].startswith("https://github.com/SpDDoggy/GPPlugins-official-"))

    def test_community_cannot_claim_official_status(self):
        c.write(self.base / "community.json", [{**self.reference, "official": True}])
        self.assertFalse(c.registry(self.base)[0]["demo.tool"]["official"])
        c.write(self.base / "community.json", [{**self.reference,
                "repository": "https://github.com/owner/GPPlugins-official-GeoMarket"}])
        with self.assertRaisesRegex(ValueError, "reserved"):
            c.registry(self.base)

    def test_incremental_publication_preserves_star_rollup_and_skips_unchanged_assets(self):
        from datetime import datetime, timezone, timedelta
        row, files = self.release_files("1.3.2", requires=["map.pick"])
        row.update(published_at="2026-10-01T10:00:00Z", body="Notes")
        for asset in row["assets"]:
            data = files[asset["browser_download_url"]]
            asset["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
        repo = c.APIS["github.com"]+"/repos/sample/GPPlugins-Demo"
        files[repo] = encoded({"stargazers_count": 81})
        files["https://raw.githubusercontent.com/sample/GPPlugins-Demo/v1.3.2/CHANGELOG.md"] = b"Changes"
        c.write_index(self.base, [])
        now = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)
        hits = []
        def read(url):
            hits.append(url)
            return io.BytesIO(files[url])
        def run(hours):
            hits.clear()
            with patch.object(c, "stable_releases", return_value=[row]), patch.object(c, "request", side_effect=read), \
                    patch.object(c, "utcnow", return_value=now+timedelta(hours=hours)):
                c.refresh(self.entries, set(), self.base)
            return c.parse((self.base/"index.json").read_bytes())

        first = run(0)
        self.assertEqual(first["repositories"]["demo.tool"]["stars"], 81)
        entry, = first["releases"]
        self.assertEqual(entry["readme"], "")
        self.assertEqual(first["plugins"][0]["readme"], self.readme)
        self.assertEqual(entry["requires"], ["map.pick"])
        self.assertEqual(entry["published"], row["published_at"])
        self.assertGreater(entry["packageBytes"], 0)
        expanded = c.expand_prior(self.base, entry)
        self.assertEqual((expanded["_body"], expanded["_changelog"], expanded["readme"]),
                         ("Notes", "Changes", self.readme))
        self.assertEqual(run(6), first)
        self.assertEqual(hits, [])
        files[repo] = encoded({"stargazers_count": 88})
        newer = run(24)
        self.assertEqual(hits, [repo])
        self.assertEqual(newer["repositories"]["demo.tool"]["stars"], 88)
        self.assertEqual(newer["releases"], first["releases"])
        self.assertEqual(len(list((self.base/"details").glob("*.json"))), 1)
        del files[repo]
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(run(48), newer)

    def test_detail_corruption_does_not_replace_or_misbind_index(self):
        c.write_index(self.base, [self.build()])
        original = (self.base/"index.json").read_bytes()
        row = c.parse(original)["releases"][0]
        with self.assertRaisesRegex(ValueError, "wrong detail"):
            c.expand_prior(self.base, dict(row, version="8.0"))
        (self.base/"details"/(row["detailSha256"]+".json")).write_text("broken", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "corrupt detail"):
            c.refresh(self.entries, set(), self.base)
        self.assertEqual(original, (self.base/"index.json").read_bytes())

    def test_conditional_github_api_requests_only(self):
        from urllib.error import HTTPError
        import os
        repo = "https://api.github.com/repos/sample/GPPlugins-Demo"
        requests = []
        def send(req, timeout):
            requests.append(req)
            if req.has_header("If-none-match"):
                raise HTTPError(repo, 304, "unchanged", {}, None)
            resp = io.BytesIO(b'{"stargazers_count":3}')
            resp.headers = {"ETag": '"demo"'}
            return resp
        with patch.dict(os.environ, CATALOG_GITHUB_TOKEN="unit-test", CATALOG_API_CACHE=str(self.base)), \
                patch.object(c, "build_opener") as opener:
            opener.return_value.open.side_effect = send
            self.assertEqual(c.fetch(repo), c.fetch(repo))
            self.assertEqual(requests[0].get_header("Authorization"), "Bearer unit-test")
            self.assertNotIn("Authorization", requests[0].headers)
            self.assertEqual(requests[1].get_header("If-none-match"), '"demo"')
            self.assertFalse(any(b"unit-test" in p.read_bytes() for p in self.base.glob("*.*") if p.is_file()))
            for url in ("https://github.com/sample/GPPlugins-Demo/releases/download/v1.0/release.json",
                        "https://raw.githubusercontent.com/sample/GPPlugins-Demo/v1.0/plugin.json",
                        "https://api.github.com.invalid/foo", "https://gitee.com/api/v5/repos/sample/GPPlugins-Demo"):
                c.fetch(url)
                self.assertFalse(requests[-1].has_header("Authorization"))


    def test_quota_stops_api_but_allows_static_content(self):
        from urllib.error import HTTPError
        url = "https://api.github.com/repos/sample/GPPlugins-Demo"
        denied = HTTPError(url, 403, "limited", {"X-RateLimit-Remaining": "0"}, None)
        with patch.object(c, "_api_limited", False), patch.object(c, "request", side_effect=[denied, io.BytesIO(b"ok")]) as request:
            with self.assertRaises(HTTPError):
                c.fetch(url)
            with self.assertRaisesRegex(OSError, "paused"):
                c.fetch(url+"/releases")
            self.assertEqual(c.fetch("https://raw.githubusercontent.com/sample/GPPlugins-Demo/main/README.md"), b"ok")
            self.assertEqual(request.call_count, 2)

    def test_mirror_redirects(self):
        handler = c.AssetRedirect()
        def jump(source, dest):
            return handler.redirect_request(c.Request(source), None, 302, "", {}, dest).full_url
        repo = "https://gitee.com/sample/GPPlugins-Demo"
        source = repo+"/raw/v1.0.0/README.md"
        target = source.replace("gitee.com", "raw.giteeusercontent.com")
        self.assertEqual(jump(source, target), target)
        with self.assertRaises(ValueError):
            jump(source, target+"x")
        mid = repo+"/attach_files/123/download/Test.gpplugin"
        cdn = "https://foruda.gitee.com/attach_file/123/test.gpplugin"
        self.assertEqual(jump(repo+"/releases/download/v1.0/Test.gpplugin", mid), mid)
        self.assertEqual(jump(mid, cdn), cdn)
        with self.assertRaises(ValueError):
            jump(mid, cdn.replace("gitee.com", "gitee.com.fake"))

    def test_duplicate_id(self):
        c.write(self.base / "community.json", [self.reference, self.reference])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            c.registry(self.base)

    def test_discovery_filters_forks_false_positives_and_reserved_names(self):
        candidates = [{"full_name": "owner/GPPlugins-Example"}, {"full_name": "owner/NotAPlugin"},
                      {"full_name": "owner/GPPlugins-Fork", "fork": True},
                      {"full_name": "owner/GPPlugins-official-Fake"}]
        for domain in c.APIS:
            rows = {"items": candidates} if domain == "github.com" else candidates
            found = set(c.search(domain, lambda _: encoded(rows)))
            self.assertEqual(found, {"https://" + domain + "/owner/GPPlugins-Example"})

    def test_description_and_readme(self):
        item = self.build()
        self.assertEqual(item["readme"], self.readme)
        self.assertEqual(item["description"], "空间工具说明")
        self.assertFalse(item["official"])

    def test_embedded_manifest(self):
        self.manifest["name"] = "假冒"
        with self.assertRaisesRegex(ValueError, "embedded"):
            self.build()

    def test_package_integrity(self):
        self.release["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            self.build()

    def test_bad_path(self):
        self.market["readme"] = "../private.md"
        with self.assertRaisesRegex(ValueError, "path"):
            self.build()
        self.release["package"] = "../bad.gpplugin"
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.build()

    def test_host_range(self):
        self.release["host"]["maxVersionExclusive"] = "5.0"
        with self.assertRaisesRegex(ValueError, "range"):
            self.build()

    def test_offline_requires_registered_origin_and_preserves_package(self):
        c.write(self.base / "plugin.json", self.manifest)
        c.write(self.base / "marketplace.json", self.market)
        c.write(self.dist / "release.json", self.release)
        (self.base / "README.md").write_text(self.readme, encoding="utf-8")
        output = self.base / "offline"
        with patch.object(c.subprocess, "check_output", return_value="https://github.com/other/GPPlugins-Demo"):
            with self.assertRaisesRegex(ValueError, "mismatched"):
                c.offline([self.base], output, self.entries, set())
        with patch.object(c.subprocess, "check_output", return_value=self.entry["repository"] + ".git\n"):
            c.offline([self.base], output, self.entries, set())
        item = c.parse((output / "index.json").read_bytes())["plugins"][0]
        self.assertEqual(item["download"], self.pkg.name)
        self.assertEqual((output / self.pkg.name).read_bytes(), self.pkg.read_bytes())

    def test_remote_both_hosts_use_tagged_docs_and_release_assets(self):
        for host, api in c.APIS.items():
            repo = "https://" + host + "/sample/GPPlugins-Demo"
            raw = ("https://raw.githubusercontent.com/sample/GPPlugins-Demo/v1.0.0/"
                   if host == "github.com" else repo + "/raw/v1.0.0/")
            assets = repo + "/releases/download/v1.0.0/"
            release = {"tag_name": "v1.0.0",
                       "assets": [{"name": f, "browser_download_url": assets + f}
                                  for f in ("release.json", self.pkg.name)]}
            data = {api + "/repos/sample/GPPlugins-Demo/releases?page=1&per_page=20": encoded([release]),
                    assets + "release.json": encoded(self.release), raw + "plugin.json": encoded(self.manifest),
                    raw + "marketplace.json": encoded(self.market), raw + "README.md": self.readme.encode(),
                    assets + self.pkg.name: self.pkg.read_bytes()}
            with patch.object(c, "request", side_effect=lambda url: io.BytesIO(data[url])):
                item, = c.scan({**self.entry, "repository": repo}, set())
                self.assertEqual(item["download"], assets + self.pkg.name)
                self.assertEqual(item["readme"], self.readme)

                with patch.object(c, "ROOT", self.base), patch.object(c, "search", return_value=[repo]):
                    c.write_index(self.base / "catalog", [])
                    for name in ("community", "official", "blocked"):
                        c.write(self.base / "registry" / (name + ".json"), [])
                    c.sync({}, set())
                    entries, _ = c.registry(self.base / "registry")
                    self.assertEqual(entries, {"demo.tool": {**self.entry, "repository": repo}})
                    index = self.base / "catalog/index.json"
                    item = c.store_detail(index.parent, item)
                    self.assertEqual(c.parse(index.read_bytes())["plugins"], [item])
                    self.assertEqual(item["author"], "sample")
                    with self.assertRaisesRegex(ValueError, "reserved"):
                        c.remote({"repository": repo, "official": False}, release, {"demo.tool"}, set(), {})
                    with patch.object(c, "search", side_effect=TimeoutError), patch("sys.stderr", io.StringIO()):
                        c.sync(entries, set())
                    self.assertEqual(c.parse(index.read_bytes())["plugins"], [item])

    def test_invalid_candidates_do_not_prevent_listing(self):
        c.write_index(self.base, [])
        urls = ["https://github.com/sample/GPPlugins-" + x for x in
                ("official-Fake", "Blocked", "Bad", "Demo")]
        entries = {}
        with patch.object(c, "scan", side_effect=[AttributeError(), [self.build()]]) as remote:
            c.refresh(entries, {urls[1].lower()}, self.base, urls)
            self.assertEqual(remote.call_count, 2)
            self.assertEqual(entries, self.entries)

    def test_reserved_windows_asset(self):
        self.release["package"] = "CON.gpplugin"
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.build()

    def test_refresh_keeps_prior_on_error_and_withdraws_blocked(self):
        item = self.build()
        c.write_index(self.base, [item])
        def items():
            return c.parse((self.base / "index.json").read_bytes())["plugins"]
        with patch.object(c, "stable_releases", side_effect=TimeoutError("offline")), patch("sys.stderr", io.StringIO()):
            c.refresh(self.entries, set(), self.base)
            self.assertEqual(items(), [c.store_detail(self.base, item)])
        with patch.object(c, "scan") as remote:
            c.refresh(self.entries, {"demo.tool"}, self.base)
            remote.assert_not_called()
            self.assertEqual(items(), [])
            self.assertEqual(c.parse((self.base / "index.json").read_bytes())["releases"], [])
