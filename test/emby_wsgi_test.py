import io
import json
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit, parse_qs
from wsgiref.util import setup_testing_defaults

import emby


class EmbyTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.settings = {"tmdb": {"api_key": "fake.key.token"}, "emby": {"cache_directory": tmp}}
        self.enterContext(patch("tvbox.read_settings", return_value=self.settings))
        self.app_urlopen = self.enterContext(patch("urllib.request.urlopen", side_effect=self.fetch))
        self.app = runpy.run_path(str(Path(emby.__file__).with_name("tvbox.wsgi")))["application"]
        self.calls = []

    def fetch(self, req, timeout):
        if isinstance(req, str) and req.startswith("https://image.test/"):
            return io.BytesIO(b"jpeg")
        self.assertEqual(req.get_header("Authorization"), "Bearer fake.key.token")
        url = urlsplit(req.full_url)
        path = url.path[3:]
        params = dict((k, v[0]) for k, v in parse_qs(url.query).items())
        self.calls.append((path, params))
        if path == "configuration/countries":
            result = [dict(iso_3166_1=k, native_name=k) for k in "CN HK GB CA JP KR BR IN".split()]
        elif path.startswith("genre/"):
            result = {"genres": [dict(name="科幻", id=878 if "movie" in path else 10765), dict(name="剧情", id=18)]}
        elif path.startswith(("discover/", "search/")):
            start = (int(params["page"])-1)*20
            rows = [dict(id=i, title=str(i), release_date="2024-01-01") for i in range(start, start+20)]
            result = dict(results=rows, total_results=120)
        elif path == "movie/43":
            posters = [{"file_path": "/first.jpg"}, {"file_path": "/alternate.jpg"}]
            result = dict(id=43, poster_path=None, images=dict(posters=posters))
        elif path == "movie/42":
            result = dict(id=42, title="电影", origin_country=["HK", "IN"], poster_path="/poster.jpg",
                          runtime=100, genres=[dict(id=878)], credits={"cast": [dict(id=7, name="演员")]})
        elif path == "configuration":
            result = dict(images=dict(secure_base_url="https://image.test/"))
        elif path == "tv/42":
            result = dict(seasons=[dict(id=51, season_number=2, episode_count=1)])
        elif path == "tv/42/season/2":
            result = dict(episodes=[dict(id=33, season_number=2, episode_number=1)])
        else:
            self.fail(path)
        return io.BytesIO(json.dumps(result).encode())

    def request(self, path, status=200, body=None, token="", headers=None, **params):
        env = {}
        setup_testing_defaults(env)
        env.update(PATH_INFO="/emby/"+path, QUERY_STRING=urlencode(params), HTTP_X_EMBY_TOKEN=token)
        env.update(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            env.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)))
            env["wsgi.input"] = io.BytesIO(data)
        response = []
        data = b"".join(self.app(env, lambda s, h: response.append(int(s[:3]))))
        self.assertEqual(response, [status], data)
        if status==200:
            return data if data==b"jpeg" else json.loads(data)

    def test_routes_and_auth(self):
        self.assertEqual(self.request("System/Info/Public")["ServerName"], "TMDB")
        self.settings["emby"]["password"] = "secret"
        self.request("Users/1/Views", 401)
        self.request("Users/AuthenticateByName", 401, dict(Username="emby"))
        token = self.request("Users/AuthenticateByName", body=dict(Username="emby", Pw="secret"))["AccessToken"]
        self.assertEqual(len(self.request("Users/1/Views", token=token)["Items"]), 2)
        self.request("Sessions/Logout", 204, {}, token)
        self.request("Users/Me", 401, token=token)
        for path in ("/embytest", "/items"):
            response = []
            emby.application({"PATH_INFO":path}, lambda s,h: response.append(s))
            self.assertEqual(response, ["404 Not Found"])

    def test_filters(self):
        f = self.request("Items/Filters", ParentId=100)
        self.assertEqual(f["Tags"], ["内地", "港台", "日本", "韩国", "北美", "欧洲", "其他"])
        self.assertEqual(f["Years"][-10:], [2020,2015,2010,2005,2000,1990,1980,1970,1960,1950])
        self.assertEqual(f["Years"][0], emby.date.today().year)
        names = [i["Name"] for i in self.request("Years")["Items"]]
        self.assertEqual(names[-10:], ["2016-2020","2011-2015","2006-2010","2001-2005","1991-2000",
                                       "1981-1990","1971-1980","1961-1970","1951-1960","其他"])
        f = self.request("Items/Filters2", ParentId=200)
        self.request("Users/1/Items", ParentId=200, TagIds=f["Tags"][1]["Id"],
                     GenreIds=f["Genres"][0]["Id"], Years=2021)
        path, p = self.calls[-1]
        self.assertEqual(path, "discover/tv")
        self.assertEqual(p["with_origin_country"], "TW|HK|MO")
        self.assertEqual(p["with_genres"], "10765")
        self.assertEqual(p["first_air_date_year"], "2021")

    def test_combined(self):
        data = self.request("Items", Tags="北美|日本", Genres="剧情|科幻", Years="2016-2020",
                            StartIndex=30, Limit=30, SortBy="CommunityRating")
        p = self.calls[-1][1]
        self.assertEqual(p["with_origin_country"], "US|CA|JP")
        self.assertEqual(p["with_genres"], "18|878")
        self.assertEqual(p["primary_release_date.gte"], "2016-01-01")
        self.assertEqual(p["primary_release_date.lte"], "2020-12-31")
        self.assertEqual(p["sort_by"], "vote_average.desc")
        self.assertEqual([int(i["Name"]) for i in data["Items"]], list(range(30,60)))
        self.assertEqual(data["TotalRecordCount"], 120)
        self.request("Items", Tags="欧洲", Years="1950", Limit=1)
        p = self.calls[-1][1]
        self.assertEqual(len(set(p["with_origin_country"].split("|"))), 44)
        self.assertEqual(p["primary_release_date.lte"], "1950-12-31")
        self.assertNotIn("primary_release_date.gte", p)
        self.request("Items", Tags="其他", Years="其他", Limit=1)
        self.assertEqual(self.calls[-1][1]["with_origin_country"], "BR|IN")
        self.request("Items", Tags="其他", Years=1960, Limit=1)
        self.assertEqual(self.calls[-1][1]["primary_release_date.gte"], "1951-01-01")
        self.assertEqual(sum(p=="configuration/countries" for p,_ in self.calls), 1)
        self.request("Items", 400, Tags="无效")

    def test_virtual(self):
        parent = "200"
        for name in ["按地区", "内地", "按年份", "2001-2005", "按题材", "科幻", "全部电视剧"]:
            rows = self.request("Items", ParentId=parent)["Items"]
            parent = next(i["Id"] for i in rows if i["Name"]==name)
        self.request("Items", ParentId=parent, Limit=1)
        p = self.calls[-1][1]
        self.assertEqual(p["with_origin_country"], "CN")
        self.assertEqual(p["first_air_date.gte"], "2001-01-01")
        self.assertEqual(p["first_air_date.lte"], "2005-12-31")
        self.assertEqual(p["with_genres"], "10765")

    def test_details(self):
        movie = emby.media_id("movie",42)
        item = self.request("Items/"+movie)
        self.assertEqual(item["Tags"], ["港台","其他"])
        self.assertEqual(item["Genres"], ["科幻"])
        self.assertEqual(item["People"][0]["Name"], "演员")
        self.assertEqual(self.request("Items/"+movie+"/Images/Primary"), b"jpeg")
        self.assertEqual(self.request("Items/"+movie+"/PlaybackInfo", body={})["MediaSources"], [])
        self.request("Videos/"+movie+"/stream", 404)
        show = "Shows/"+emby.media_id("tv",42)
        season = self.request(show+"/Seasons")["Items"][0]
        episode = self.request(show+"/Episodes", SeasonId=season["Id"])["Items"][0]
        self.assertEqual(emby.decode(episode["Id"]), ("episode",42,2,1))

    def test_year_unions(self):
        self.request("Items", Years="2005,2010,2015", Limit=1)
        self.assertEqual(len(self.calls), 1)
        params = self.calls[0][1]
        self.assertEqual(params["primary_release_date.gte"], "2001-01-01")
        self.assertEqual(params["primary_release_date.lte"], "2015-12-31")
        data = self.request("Items", Years="1950,2021", Limit=1)
        self.assertEqual(len(data["Items"]), 1)
        self.assertEqual(self.calls[-1][1]["primary_release_year"], "2021")
        self.assertEqual(self.calls[-2][1]["primary_release_date.lte"], "1950-12-31")
        self.request("Items", 400, Years="invalid")

    def test_api_key_and_errors(self):
        self.settings["tmdb"]["api_key"] = "fake-api-key"
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"genres": []}')) as fetch:
            self.request("Genres")
            self.assertEqual(parse_qs(urlsplit(fetch.call_args.args[0]).query)["api_key"], ["fake-api-key"])
        with patch("urllib.request.urlopen", side_effect=OSError("upstream unavailable")):
            self.request("Items", 502, ParentId="200", Recursive="true")

    def test_search_and_latest(self):
        data = self.request("Search/Hints", SearchTerm="测试", Limit=3)
        self.assertEqual(len(data["SearchHints"]), 3)
        self.assertEqual([p for p, _ in self.calls], ["search/movie", "search/tv"])
        self.assertEqual(self.calls[0][1]["query"], "测试")
        self.request("Users/1/Items/Latest", ParentId=200, Limit=1)
        self.assertEqual(self.calls[-1][1]["first_air_date.lte"], emby.date.today().isoformat())

    def test_lenna_session(self):
        self.settings["emby"]["password"] = "secret"
        header = 'Emby Client="Lenna", Device="iPhone, Pro", DeviceId="test-id", Version="1.0.17"'
        public = self.request("System/Info/Public")
        user = self.request("Users/Public")[0]
        auth = self.request("Users/AuthenticateByName", body=dict(Username="emby", Pw="secret"),
                            headers={"HTTP_X_EMBY_AUTHORIZATION": header})
        uid = user["Id"]
        self.assertRegex(uid, "^[0-9a-f]{32}$")
        self.assertRegex(auth["AccessToken"], "^[0-9a-f]{32}$")
        session = auth["SessionInfo"]
        self.assertEqual(session["UserId"], uid)
        self.assertEqual(session["ServerId"], public["Id"])
        self.assertEqual(session["DeviceName"], "iPhone, Pro")
        self.assertEqual(session["DeviceId"], "test-id")
        self.assertEqual(session["ApplicationVersion"], "1.0.17")
        self.assertEqual(session["Client"], "Lenna")
        self.assertFalse(session["PlayState"]["CanSeek"])
        self.assertEqual(session["SupportedCommands"], [])
        self.assertEqual(session["LastActivityDate"], auth["User"]["LastLoginDate"])
        self.assertRegex(session["LastActivityDate"], r"\.\d{7}Z$")
        headers = {"HTTP_AUTHORIZATION": header + ', Token="' + auth["AccessToken"] + '"'}
        profile = self.request("Users/"+uid, headers=headers)
        self.assertEqual(profile["LastLoginDate"], auth["User"]["LastLoginDate"])
        self.assertEqual(profile["Id"], auth["User"]["Id"])
        self.assertTrue(profile["HasConfiguredPassword"])
        self.assertEqual(profile["Configuration"]["OrderedViews"], [])
        self.assertTrue(profile["Policy"]["EnableAllFolders"])
        self.assertFalse(profile["Policy"]["EnableMediaPlayback"])
        self.assertEqual(len(self.request("Users/"+uid+"/Views", headers=headers)["Items"]), 2)
        self.request("Users/"+uid+"/Items/Resume", headers=headers)
        self.request("Users/invalid/Views", 404, headers=headers)
        self.request("Sessions/Logout", 204, {}, headers=headers)
        self.request("Users/Me", 401, headers=headers)

    def test_legacy_token(self):
        self.settings["emby"]["password"] = "secret"
        catalog = emby.Catalog()
        token = "a"*64
        with emby.tvbox.atomic_cache_write(catalog.session(token)) as stream:
            stream.write(catalog.signature(token))
        self.request("Users/1/Views", token=token)
        self.request("Sessions/Logout", 204, {}, token)
        self.request("Users/Me", 401, token=token)

    def test_tagged_image_without_session_header(self):
        self.settings["emby"]["password"] = "secret"
        item = "Items/" + emby.media_id("movie", 42)
        image = item + "/Images/Primary"
        token = self.request("Users/AuthenticateByName", body=dict(Username="emby", Pw="secret"))["AccessToken"]
        tag = self.request(item, token=token)["ImageTags"]["Primary"]
        self.request(image, 401)
        self.request(image, 401, tag="0"*16)
        self.request(image, 401, tag=tag, token="a"*32)
        self.request(image, 401, tag=tag, body={})
        self.request(item, 401, tag=tag)
        self.request("Users/Me", 401, tag=tag)
        self.assertEqual(self.request(image, tag=tag, maxWidth=500, quality=80), b"jpeg")
        self.assertEqual(self.request(image, token=token), b"jpeg")

    def test_primary_from_alternate_posters(self):
        item = "Items/" + emby.media_id("movie", 43)
        image = item + "/Images/Primary"
        self.assertEqual(self.request(item)["ImageTags"]["Primary"], emby.digest("/first.jpg")[:16])
        self.settings["emby"]["password"] = "secret"
        self.request(image, 401, tag="0"*16)
        tag = emby.digest("/alternate.jpg")[:16]
        self.assertEqual(self.request(image, tag=tag), b"jpeg")
        self.assertEqual(self.app_urlopen.call_args.args[0], "https://image.test/original/alternate.jpg")
