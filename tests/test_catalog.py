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
        self.manifest = {"name": "空间工具", "id": "demo.tool", "version": "1.0.0"}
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
            data = {api + "/repos/sample/GPPlugins-Demo/releases/latest": encoded(release),
                    assets + "release.json": encoded(self.release), raw + "plugin.json": encoded(self.manifest),
                    raw + "marketplace.json": encoded(self.market), raw + "README.md": self.readme.encode(),
                    assets + self.pkg.name: self.pkg.read_bytes()}
            with patch.object(c, "request", side_effect=lambda url: io.BytesIO(data[url])):
                item = c.remote({**self.entry, "repository": repo})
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
                    self.assertEqual(c.parse(index.read_bytes())["plugins"], [item])
                    self.assertEqual(item["author"], "sample")
                    with self.assertRaisesRegex(ValueError, "reserved"):
                        c.remote({"repository": repo, "official": False}, {"demo.tool"})
                    with patch.object(c, "search", side_effect=TimeoutError), patch("sys.stderr", io.StringIO()):
                        c.sync(entries, set())
                    self.assertEqual(c.parse(index.read_bytes())["plugins"], [item])

    def test_asset_redirect_allows_gitee_cdn_hosts(self):
        from urllib.request import Request
        req = Request("https://gitee.com/sample/GPPlugins-Demo/releases/download/v1.0.0/release.json")
        handler = c.AssetRedirect()
        for url in ("https://raw.giteeusercontent.com/sample/GPPlugins-Demo/raw/v1.0.0/plugin.json",
                    "https://foruda.gitee.com/attach_file/1/release.json"):
            self.assertIsNotNone(handler.redirect_request(req, None, 302, "Found", {}, url))
        with self.assertRaisesRegex(ValueError, "unexpected redirect"):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/release.json")

    def test_invalid_candidates_do_not_prevent_listing(self):
        c.write_index(self.base, [])
        urls = ["https://github.com/sample/GPPlugins-" + x for x in
                ("official-Fake", "Blocked", "Bad", "Demo")]
        entries = {}
        with patch.object(c, "remote", side_effect=[AttributeError(), self.build()]) as remote:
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
        with patch.object(c, "remote", side_effect=TimeoutError("offline")), patch("sys.stderr", io.StringIO()):
            c.refresh(self.entries, set(), self.base)
            self.assertEqual(items(), [item])
        with patch.object(c, "remote", return_value={**item, "sha256": "0"*64}), patch("sys.stderr", io.StringIO()):
            c.refresh(self.entries, set(), self.base)
            self.assertEqual(items(), [item])
        with patch.object(c, "remote") as remote:
            c.refresh(self.entries, {"demo.tool"}, self.base)
            remote.assert_not_called()
            self.assertEqual(items(), [])
