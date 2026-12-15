import base64
import errno
import io
import json
import os
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import unquote_to_bytes
from urllib.error import URLError
from wsgiref.util import setup_testing_defaults


SCRIPT = Path(__file__).resolve().parents[1] / "tvbox.wsgi"
UPSTREAM = "https://d.kstore.dev/download/9280/wex.json"
SPIDER = "http://example.test/spider.jpg"
EXT = "https://example.test/rules.js?v=2"
EXT_JSON = "https://example.test/settings.json"
EXT_NO_SUFFIX = "https://example.test/settings"


def resource_name(url_without_suffix, suffix):
    encoded = base64.urlsafe_b64encode(url_without_suffix.encode()).decode()
    return encoded.replace("=", "$") + suffix


class TvboxWsgiTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.resource_dir = Path(directory) / "cache" / "res"
        self.subscription_dir = self.resource_dir.parent / "subscription"
        self.application = runpy.run_path(str(SCRIPT))["application"]
        self.downloads = {}
        self.urlopen = Mock(side_effect=lambda url, **kwargs: io.BytesIO(self.downloads[url]))
        self.config_file = Path(directory) / "tvbox.yaml"
        self.config_file.write_text(
            f"subscriptions:\n- wex: {UPSTREAM}\ncache:\n  directory: {self.resource_dir.parent}\n", encoding="utf-8",
        )
        self.enterContext(patch("tvbox.CONFIG_FILE", self.config_file))
        self.enterContext(patch("tvbox.urlopen", self.urlopen))

    def request(self, path, script_name=""):
        environ = {}
        setup_testing_defaults(environ)
        environ["SCRIPT_NAME"] = script_name
        environ["PATH_INFO"] = unquote_to_bytes(path).decode("latin-1")
        environ["wsgi.errors"] = io.StringIO()
        start_response = Mock()
        result = self.application(environ, start_response)
        try:
            body = b"".join(result)
        finally:
            if hasattr(result, "close"):
                result.close()
        start_response.assert_called_once()
        status, headers = start_response.call_args.args
        headers = dict(headers)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        return status, headers, body

    def set_config(self, config):
        self.downloads[UPSTREAM] = json.dumps(config, ensure_ascii=False).encode("utf-8")

    def requested_urls(self):
        return [call.args[0] for call in self.urlopen.call_args_list]

    def test_rewrites_config_and_serves_cached_resources(self):
        untouched_sites = [{"ext": "local.json"}, {"ext": 7}, {"ext": {"json": None}}, {}]
        self.set_config({
            "spider": SPIDER + ";md5;example",
            "spiders": SPIDER,
            "sites": [
                {"ext": EXT, "name": "测试"},
                {"ext": {"json": EXT_JSON, "other": EXT}},
                {"ext": EXT_NO_SUFFIX},
                *untouched_sites,
            ],
        })
        resources = {
            SPIDER: (resource_name("http://example.test/spider", ".jpg"), b"spider"),
            EXT: (resource_name("https://example.test/rules?v=2", ".js"), b"rules"),
            EXT_JSON: (resource_name("https://example.test/settings", ".json"), b"{}"),
            EXT_NO_SUFFIX: (resource_name(EXT_NO_SUFFIX, ""), b"settings"),
        }
        self.downloads.update({url: body for url, (_, body) in resources.items()})

        status, headers, body = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        config = json.loads(body)
        self.assertEqual(config, {
            "spider": "./res/" + resources[SPIDER][0],
            "spiders": "./res/" + resources[SPIDER][0],
            "sites": [
                {"ext": "./res/" + resources[EXT][0], "name": "测试"},
                {"ext": {"json": "./res/" + resources[EXT_JSON][0], "other": EXT}},
                {"ext": "./res/" + resources[EXT_NO_SUFFIX][0]},
                *untouched_sites,
            ],
        })
        self.assertEqual(self.requested_urls(), [UPSTREAM])
        self.assertFalse(self.resource_dir.exists())
        for filename, content in resources.values():
            with self.subTest(filename=filename):
                resource_status, _, resource_body = self.request("/res/" + filename)
                self.assertEqual((resource_status, resource_body), ("200 OK", content))
                self.assertEqual((self.resource_dir / filename).read_bytes(), content)
        self.assertEqual(self.requested_urls(), [UPSTREAM, *resources])

    def test_fetches_config_again_and_reuses_cached_resource(self):
        self.set_config({"spider": SPIDER})
        self.downloads[SPIDER] = b"first download"
        status, _, body = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        resource_path = json.loads(body)["spider"][1:]
        self.assertEqual(self.request(resource_path)[2], b"first download")
        self.assertEqual(self.requested_urls(), [UPSTREAM, SPIDER])

        self.set_config({"spider": SPIDER, "sites": [{"name": "updated"}]})
        del self.downloads[SPIDER]
        self.urlopen.reset_mock()
        status, _, updated = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(updated), {
            **json.loads(body), "sites": [{"name": "updated"}],
        })
        self.assertEqual(self.request(resource_path)[2], b"first download")
        self.assertEqual(self.requested_urls(), [UPSTREAM])

    def test_base64_filename_round_trips_special_characters(self):
        url = "https://example.test/file.bin?v=>>>???"
        filename = "aHR0cHM6Ly9leGFtcGxlLnRlc3QvZmlsZT92PT4-Pj8_Pw$$.bin"
        self.set_config({"sites": [{"ext": url}]})
        self.downloads[url] = b"resource"

        status, _, body = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["sites"][0]["ext"], "./res/" + filename)
        self.assertEqual(self.requested_urls(), [UPSTREAM])
        self.assertEqual(self.request("/res/" + filename)[2], b"resource")
        self.assertEqual((self.resource_dir / filename).read_bytes(), b"resource")
        self.assertEqual(self.requested_urls(), [UPSTREAM, url])

    def test_resolves_dot_relative_resources_against_subscription(self):
        self.set_config({
            "spider": "./libs/app.jar;md5;example",
            "sites": [
                {"ext": "./libs/app.jar"},
                {"ext": {"json": "./settings.json", "url": "./rules.js?v=2"}},
            ],
        })
        base = "https://d.kstore.dev/download/9280/"
        self.downloads.update({
            base + "libs/app.jar": b"app",
            base + "settings.json": b"{}",
            base + "rules.js?v=2": b"rules",
        })

        status, _, body = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        app = "./res/" + resource_name(base + "libs/app", ".jar")
        self.assertEqual(json.loads(body), {
            "spider": app,
            "sites": [
                {"ext": app},
                {"ext": {
                    "json": "./res/" + resource_name(base + "settings", ".json"),
                    "url": "./res/" + resource_name(base + "rules?v=2", ".js"),
                }},
            ],
        })
        self.assertEqual(self.requested_urls(), [UPSTREAM])
        for path in (app, json.loads(body)["sites"][1]["ext"]["json"], json.loads(body)["sites"][1]["ext"]["url"]):
            self.assertEqual(self.request(path[1:])[0], "200 OK")
        self.assertEqual(self.requested_urls(), [
            UPSTREAM, base + "libs/app.jar", base + "settings.json", base + "rules.js?v=2",
        ])
        self.assertEqual(self.request(app[1:])[2], b"app")

    def test_rewrites_and_caches_site_jar_without_ext(self):
        absolute = "https://example.test/libs/plugin.jar"
        relative = "https://d.kstore.dev/download/9280/libs/plugin.jar"
        self.set_config({"sites": [
            {"jar": absolute}, {"jar": "./libs/plugin.jar"}, {"jar": None}, {"jar": "local.jar"},
        ]})
        self.downloads.update({absolute: b"absolute jar", relative: b"relative jar"})

        status, _, body = self.request("/wex.json")
        self.assertEqual(status, "200 OK")
        sites = json.loads(body)["sites"]
        for site, url in zip(sites[:2], (absolute, relative)):
            filename = resource_name(url.removesuffix(".jar"), ".jar")
            self.assertEqual(site["jar"], "./res/" + filename)
            self.assertEqual(self.request(site["jar"][1:])[2], self.downloads[url])
            self.assertEqual((self.resource_dir / filename).read_bytes(), self.downloads[url])
        self.assertEqual(sites[2:], [{"jar": None}, {"jar": "local.jar"}])
        self.assertEqual(self.request("/wex.json")[2], body)
        self.assertEqual(self.requested_urls(), [UPSTREAM, absolute, relative, UPSTREAM])

    def test_incomplete_download_is_removed_and_can_be_retried(self):
        self.set_config({"spider": SPIDER})
        self.downloads[SPIDER] = b"incomplete"
        fetch = self.urlopen.side_effect

        def incomplete_response(url, **kwargs):
            stream = fetch(url, **kwargs)
            if url == SPIDER:
                stream.length = 5  # The HTTP response still expects five bytes at EOF.
            return stream

        self.urlopen.side_effect = incomplete_response
        _, _, config = self.request("/wex.json")
        path = json.loads(config)["spider"][1:]
        status, headers, body = self.request(path)
        self.assertEqual(status, "502 Bad Gateway")
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn(b"OSError: Incomplete resource download", body)
        self.assertEqual(list(self.resource_dir.iterdir()), [])

        self.urlopen.side_effect = fetch
        self.downloads[SPIDER] = b"complete"
        status, _, body = self.request(path)
        self.assertEqual((status, body), ("200 OK", b"complete"))

    def test_invalid_upstream_json_returns_bad_gateway(self):
        for payload in (b"invalid JSON", b"[]"):
            with self.subTest(payload=payload):
                self.downloads[UPSTREAM] = payload
                self.assertEqual(self.request("/wex.json")[0], "502 Bad Gateway")
        self.assertFalse(self.resource_dir.exists())

    def test_subscription_refreshes_cache_and_falls_back_to_latest_valid_response(self):
        with self.config_file.open("a", encoding="utf-8") as settings:
            settings.write("  subscription_timeout: 3600\n")
        destination = self.subscription_dir / resource_name(UPSTREAM.removesuffix(".json"), ".json")
        config = {"spider": "./libs/app.jar", "version": 1}
        self.set_config(config)
        self.assertEqual(json.loads(self.request("/wex.json")[2])["version"], 1)
        self.assertEqual(json.loads(destination.read_bytes()), config)

        config["version"] = 2
        self.set_config(config)
        self.assertEqual(json.loads(self.request("/wex.json")[2])["version"], 1)
        self.assertEqual(self.requested_urls(), [UPSTREAM])

        os.utime(destination, (0, 0))
        latest = self.request("/wex.json")
        self.assertEqual(json.loads(latest[2])["version"], 2)
        self.assertTrue(json.loads(latest[2])["spider"].startswith("./res/"))
        self.assertEqual(json.loads(destination.read_bytes()), config)
        self.assertGreater(destination.stat().st_mtime, 0)

        os.utime(destination, (0, 0))
        self.downloads[UPSTREAM] = b"invalid JSON"
        self.assertEqual(self.request("/wex.json"), latest)
        self.urlopen.side_effect = URLError("upstream unavailable")
        self.assertEqual(self.request("/wex.json"), latest)
        self.assertEqual(json.loads(destination.read_bytes()), config)
        self.assertEqual(destination.stat().st_mtime, 0)
        self.assertEqual(self.requested_urls(), [UPSTREAM] * 4)

    def test_subscription_upstream_failure_without_cache_returns_bad_gateway(self):
        self.urlopen.side_effect = URLError("upstream unavailable")
        status, _, body = self.request("/wex.json")
        self.assertEqual(status, "502 Bad Gateway")
        self.assertIn(b"upstream unavailable", body)
        self.assertFalse(self.subscription_dir.exists())

    def test_read_only_cache_error_includes_path_and_reason(self):
        self.set_config({"spider": SPIDER})
        error = OSError(errno.EROFS, "Read-only file system", str(self.resource_dir))
        _, _, config = self.request("/wex.json")
        path = json.loads(config)["spider"][1:]
        with patch.object(Path, "mkdir", side_effect=error):
            status, _, body = self.request(path)
        self.assertEqual(status, "502 Bad Gateway")
        self.assertIn(b"OSError: [Errno 30] Read-only file system", body)
        self.assertIn(str(self.resource_dir).encode(), body)

    def test_root_returns_success(self):
        for path in ("", "/"):
            with self.subTest(path=path):
                status, headers, body = self.request(path, script_name="/tvbox")
                self.assertEqual((status, body), ("200 OK", b"success"))
                self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.urlopen.assert_not_called()

    def test_selects_subscription_by_name_from_current_yaml(self):
        alternate = "https://example.test/feed.json"
        self.config_file.write_text(
            f"subscriptions:\n- wex: {UPSTREAM}\n- alternate: {alternate}\ncache:\n  directory: cache\n",
            encoding="utf-8",
        )
        self.downloads[alternate] = b'{"sites": []}'
        for path in ("/alternate.json", "/alternate"):
            with self.subTest(path=path):
                status, _, body = self.request(path)
                self.assertEqual(status, "200 OK")
                self.assertEqual(json.loads(body), {"sites": []})
        self.assertEqual(self.requested_urls(), [alternate, alternate])

    def test_cached_resources_use_current_yaml_directory(self):
        self.config_file.write_text("cache:\n  directory: alternate-res\n", encoding="utf-8")
        alternate = self.config_file.parent / "alternate-res" / "res"
        alternate.mkdir(parents=True)
        filename = resource_name("https://example.test/settings", ".json")
        (alternate / filename).write_bytes(b"{}")
        self.assertEqual(self.request("/wex.json")[0], "500 Internal Server Error")
        self.assertEqual(self.request("/")[2], b"success")
        self.assertEqual(self.request("/res/" + filename)[2], b"{}")
        self.urlopen.assert_not_called()

    def test_invalid_cache_configuration_returns_server_error(self):
        self.config_file.write_text(f"subscriptions:\n- wex: {UPSTREAM}\ncache: {{directory: ''}}\n", encoding="utf-8")
        filename = resource_name(SPIDER.removesuffix(".jpg"), ".jpg")
        for path in ("/wex.json", "/res/" + filename):
            with self.subTest(path=path):
                status, _, error = self.request(path)
                self.assertEqual(status, "500 Internal Server Error")
                self.assertIn(b"cache.directory must be a non-empty path", error)
        self.urlopen.assert_not_called()

    def test_unknown_routes_and_missing_resources_return_not_found(self):
        for path in ("/other.json", "/res/" + "0" * 32 + ".jpg", "/res/../tvbox.wsgi"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], "404 Not Found")
        self.urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
