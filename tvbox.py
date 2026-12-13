import base64
import binascii
import json
import mimetypes
import os
import posixpath
import re
import shutil
import time
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import urlopen
from wsgiref.util import FileWrapper

import yaml


CONFIG_FILE = Path(__file__).resolve().with_name("tvbox.yaml")
HTTP_PREFIXES = ("http://", "https://")
TIMEOUT = 30
ENCODE_FILENAME = str.maketrans("+/=", "-_$")
DECODE_FILENAME = str.maketrans("-_$", "+/=")
RESOURCE_FILENAME_PATTERN = re.compile(r"(?:aHR0cDovL|aHR0cHM6Ly)[A-Za-z0-9_-]*\${0,2}(?:\.[^/\\\x00-\x20\x7f]*)?")


def resource_filename(url):
    suffix = posixpath.splitext(urlsplit(url).path)[1]
    base_url = re.split(r"[?#]", url, maxsplit=1)[0]
    stem = base_url.removesuffix(suffix) + url[len(base_url):]
    return base64.b64encode(stem.encode("utf-8")).decode("ascii").translate(ENCODE_FILENAME) + suffix


def resource_url(filename):
    encoded, dot, extension = filename.partition(".")
    suffix = dot + extension
    try:
        stem = base64.b64decode(encoded.translate(DECODE_FILENAME), validate=True).decode("utf-8")
        base_url = re.split(r"[?#]", stem, maxsplit=1)[0]
        url = base_url + suffix + stem[len(base_url):]
        parsed = urlsplit(url)
        if (url.startswith(HTTP_PREFIXES) and parsed.hostname
                and not re.search(r"[\x00-\x20\x7f]", url)
                and resource_filename(url) == filename):
            return url
    except (binascii.Error, ValueError):
        return None
    return None


def localize_url(value, upstream_url, *, spider=False):
    if not isinstance(value, str) or not value.startswith((*HTTP_PREFIXES, "./")):
        return value

    url = value.partition(";")[0] if spider else value
    if url.startswith("./"):
        url = urljoin(upstream_url, url)
    return "./res/" + quote(resource_filename(url), safe="$")


@contextmanager
def atomic_cache_write(destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=destination.parent, delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            yield temporary
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def download_resource(url, destination):
    with atomic_cache_write(destination) as temporary:
        with urlopen(url, timeout=TIMEOUT) as source:
            shutil.copyfileobj(source, temporary)
            if getattr(source, "length", None):
                raise OSError("Incomplete resource download")


def read_settings():
    with CONFIG_FILE.open(encoding="utf-8") as source:
        return yaml.safe_load(source)


def cache_directory():
    directory = read_settings()["cache"]["directory"]
    if not isinstance(directory, str) or not directory.strip():
        raise ValueError("cache.directory must be a non-empty path")
    return CONFIG_FILE.parent / directory


def resource_cache_directory():
    return cache_directory() / "res"


def subscription_cache_directory():
    return cache_directory() / "subscription"


def subscription_cache_timeout():
    timeout = read_settings()["cache"].get("subscription_timeout", 0)
    if type(timeout) is not int or timeout < 0:
        raise ValueError("cache.subscription_timeout must be a non-negative integer in seconds")
    return timeout


def find_subscription(path):
    name = path[1:].removesuffix(".json")
    for entry in read_settings()["subscriptions"]:
        if name in entry:
            url = entry[name]
            if not isinstance(url, str) or not url.startswith(HTTP_PREFIXES):
                raise ValueError(f"Invalid URL for subscription {name!r}")
            return url
    return None


def load_config(upstream_url, destination, timeout):
    if timeout:
        try:
            with destination.open("rb") as cached:
                modified = os.fstat(cached.fileno()).st_mtime
                if time.time() - modified < timeout:
                    return rewrite_config(cached.read(), upstream_url)
        except (OSError, ValueError):
            pass

    try:
        with urlopen(upstream_url, timeout=TIMEOUT) as source:
            data = source.read()
        config = rewrite_config(data, upstream_url)
    except (OSError, HTTPException, ValueError) as upstream_error:
        try:
            return rewrite_config(destination.read_bytes(), upstream_url)
        except (OSError, ValueError) as cache_error:
            raise upstream_error from cache_error

    with atomic_cache_write(destination) as temporary:
        temporary.write(data)
    return config


def rewrite_config(data, upstream_url):
    config = json.loads(data)
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON object")

    for key in ("spider", "spiders"):
        if key in config:
            config[key] = localize_url(config[key], upstream_url, spider=True)

    sites = config.get("sites")
    if isinstance(sites, list):
        for site in sites:
            if not isinstance(site, dict):
                continue
            if "jar" in site:
                site["jar"] = localize_url(site["jar"], upstream_url)
            if "ext" not in site:
                continue
            ext = site["ext"]
            if isinstance(ext, dict):
                for key in ("json", "url"):
                    if key in ext:
                        ext[key] = localize_url(ext[key], upstream_url)
            else:
                site["ext"] = localize_url(ext, upstream_url)
    return config


def response(start_response, status, body, content_type="text/plain; charset=utf-8"):
    start_response(status, [("Content-Type", content_type), ("Content-Length", str(len(body)))])
    return [body]


def error_response(environ, start_response, status, error):
    path = environ["PATH_INFO"].lstrip("/")
    detail = f"{path}: {type(error).__name__}: {error}"
    print(detail, file=environ["wsgi.errors"])
    return response(start_response, status, (detail + "\n").encode("utf-8", errors="backslashreplace"))


def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if path in ("", "/"):
        return response(start_response, "200 OK", b"success")

    if path != "/res" and not path.startswith("/res/"):
        try:
            upstream_url = find_subscription(path)
            if upstream_url is None:
                return response(start_response, "404 Not Found", b"Not found.\n")
            destination = subscription_cache_directory() / resource_filename(upstream_url)
            timeout = subscription_cache_timeout()
        except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as error:
            return error_response(environ, start_response, "500 Internal Server Error", error)
        try:
            config = load_config(upstream_url, destination, timeout)
            body = json.dumps(config, ensure_ascii=False).encode("utf-8")
        except (OSError, HTTPException, ValueError) as error:
            return error_response(environ, start_response, "502 Bad Gateway", error)
        return response(start_response, "200 OK", body, "application/json; charset=utf-8")

    if path.startswith("/res/"):
        filename = os.fsdecode(path[5:].encode("latin-1"))
        if RESOURCE_FILENAME_PATTERN.fullmatch(filename):
            try:
                destination = resource_cache_directory() / filename
            except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as error:
                return error_response(environ, start_response, "500 Internal Server Error", error)
            try:
                try:
                    resource = destination.open("rb")
                except FileNotFoundError:
                    url = resource_url(filename)
                    if url is None:
                        return response(start_response, "404 Not Found", b"Not found.\n")
                    download_resource(url, destination)
                    resource = destination.open("rb")
            except (OSError, HTTPException, ValueError) as error:
                return error_response(environ, start_response, "502 Bad Gateway", error)
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            start_response("200 OK", [
                ("Content-Type", content_type),
                ("Content-Length", str(os.fstat(resource.fileno()).st_size)),
                ("Content-Disposition", "attachment"),
                ("X-Content-Type-Options", "nosniff"),
            ])
            return environ.get("wsgi.file_wrapper", FileWrapper)(resource)

    return response(start_response, "404 Not Found", b"Not found.\n")
