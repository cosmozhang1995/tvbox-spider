"""Read-only Emby catalog backed by TMDB v3."""
import hashlib
import heapq
import hmac
import json
import mimetypes
import platform
import re
import secrets
import time
import urllib.request
import uuid
from datetime import date, datetime, timezone
from functools import cached_property
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode
from wsgiref.util import application_uri

import yaml

import tvbox


DAY = 86400
REGIONS = {
    "内地": ["CN"],
    "港台": ["TW", "HK", "MO"],
    "日本": ["JP"],
    "韩国": ["KR"],
    "北美": ["US", "CA"],
    "欧洲": "AL AD AT BY BE BA BG HR CZ DK EE FI FR DE GR VA HU IS IE IT LV LI LT LU MT MD MC ME NL MK NO PL PT RO RU SM RS SK SI ES SE CH UA GB".split(),
}
LIBRARIES = {"100": ("movie", "电影", "movies"), "200": ("tv", "电视剧", "tvshows")}
TYPES = {"movie": "Movie", "tv": "Series", "season": "Season", "episode": "Episode", "person": "Person"}
PREFIXES = list(TYPES)
DIMENSIONS = {"tags": "地区", "years": "年份", "genres": "题材"}


class Missing(Exception):
    pass


class Unauthorized(Exception):
    pass


def years():
    result = {str(y): (y, y) for y in range(date.today().year, 2020, -1)}
    for start, stop, step in [(2020, 2000, 5), (2000, 1950, 10)]:
        for end in range(start, stop, -step):
            result[f"{end-step+1}-{end}"] = (end-step+1, end)
    result["其他"] = (None, 1950)
    return result


def year_ranges(value):
    # Native Emby Years accepts integers only. Use the inclusive upper bound.
    options = years()
    selected = set()
    for key in split(value):
        if key in options:
            selected.add(options[key])
        else:
            year = int(key)
            if not 1 <= year <= date.today().year:
                raise ValueError
            selected.add(next(bounds for bounds in options.values()
                              if (bounds[0] or 0) <= year <= bounds[1]))
    ranges = []
    for lo, hi in sorted(selected, key=lambda pair: pair[1]):
        if ranges and ranges[-1][1] + 1 == lo:
            ranges[-1] = (ranges[-1][0], hi)
        else:
            ranges.append((lo, hi))
    return ranges or [(None, None)]


def split(value):
    return [v.strip() for v in re.split(r"[,|]", value) if v.strip()]


def page(items, query):
    start, limit = pagination(query)
    return dict(Items=items[start:start+limit], TotalRecordCount=len(items), StartIndex=start)


def pagination(query):
    return max(0, int(query.get("startindex", 0))), min(500, max(0, int(query.get("limit", 100))))


def media_id(kind, number, season=None, episode=None):
    suffix = ""
    for value in (season, episode):
        if value is not None:
            if not 0 <= int(value) <= 99999:
                raise ValueError
            suffix += f"{int(value):05}"
    return f"{PREFIXES.index(kind)+1}{int(number):011}{suffix}"


def decode(value):
    if not re.fullmatch(r"[1-5]\d{11}(?:\d{5}){0,2}", value):
        raise Missing
    kind = PREFIXES[int(value[0])-1]
    if len(value) != {"season": 17, "episode": 22}.get(kind, 12):
        raise Missing
    return kind, int(value[1:12]), int(value[12:17] or 0), int(value[17:] or 0)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def utc_time(timestamp=None):
    value = datetime.now(timezone.utc) if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f0Z")


def authorization(env):
    fields = {}
    for key in ("HTTP_AUTHORIZATION", "HTTP_X_MEDIABROWSER_AUTHORIZATION", "HTTP_X_EMBY_AUTHORIZATION"):
        header = env.get(key, "")
        for name, quoted, plain in re.findall(r'\b(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', header):
            fields[name.lower()] = quoted or plain
    return fields


class Catalog:
    def __init__(self):
        settings = tvbox.read_settings()
        self.config = settings.get("emby", {})
        self.tmdb = settings["tmdb"]
        self.key = self.tmdb["api_key"]
        self.language = self.tmdb.get("language", "zh-CN")
        root = Path(settings.get("cache", {}).get("directory", "cache")) / "emby"
        self.root = tvbox.CONFIG_FILE.parent / self.config.get("cache_directory", root)
        self.server_id = digest(str(tvbox.CONFIG_FILE))[:32]
        self.genre_cache = {}
        self.username = self.config.get("username", "emby")
        self.user_id = uuid.uuid5(uuid.NAMESPACE_URL, self.server_id + "/" + self.username).hex
        self.password = str(self.config.get("password") or "")

    def fetch(self, group, path, ttl, params=None):
        image = group == "images"
        query = urlencode(sorted((params or {}).items()))
        target = self.root / group / digest(path + "?" + query)
        try:
            if time.time() - target.stat().st_mtime < ttl:
                data = target.read_bytes()
                return data if image else json.loads(data)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        url = path
        if not image:
            url = "https://api.themoviedb.org/3/" + path + "?" + query
            if self.key.count(".") == 2:
                url = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.key})
            else:
                url += "&" + urlencode({"api_key": self.key})
        try:
            with urllib.request.urlopen(url, timeout=self.tmdb.get("timeout", 30)) as source:
                data = source.read()
        except HTTPError as error:
            if error.code == 404:
                raise Missing from None
            raise
        try:
            result = data if image else json.loads(data)
        except ValueError:
            raise OSError("Invalid TMDB response") from None
        with tvbox.atomic_cache_write(target) as stream:
            stream.write(data)
        return result

    def api(self, path, **params):
        group = path.split("/")[0]
        if group not in ("configuration", "genre", "discover", "search"):
            group = "details"
        ttl = {"configuration": 30*DAY if path.endswith("countries") else 7*DAY,
               "genre": 7*DAY, "discover": 3600, "search": 1800,
               "details": DAY if path.startswith("movie/") else 21600}[group]
        return self.fetch(group, path, ttl, dict(language=self.language, **params))

    @cached_property
    def countries(self):
        return {row["iso_3166_1"]: row.get("native_name") or row["english_name"]
                for row in self.api("configuration/countries")}

    @cached_property
    def regions(self):
        known = {code for group in REGIONS.values() for code in group}
        return {**REGIONS, "其他": sorted(self.countries.keys() - known)}

    def genres(self, kind):
        if kind not in self.genre_cache:
            rows = self.api(f"genre/{kind}/list")["genres"]
            self.genre_cache[kind] = {g["name"]: g["id"] for g in rows}
        return self.genre_cache[kind]

    def options(self, kind, dimension):
        if dimension == "tags":
            return [dict(Name=name, Id=f"8{i}", Type="Tag")
                    for i, name in enumerate([*REGIONS, "其他"], 1)]
        if dimension == "years":
            return [dict(Name=name, Id=str(end), Type="Year") for name, (_, end) in years().items()]
        prefix = "6" if kind == "movie" else "7"
        return [dict(Name=name, Id=prefix+str(number), Type="Genre")
                for name, number in self.genres(kind).items()]

    def filters(self, kind, objects):
        def values(key):
            items = self.options(kind, key)
            return items if objects else [item["Name"] for item in items]
        return dict(Genres=values("genres"), Tags=values("tags"), OfficialRatings=[],
                    Years=[end for _, end in years().values()])

    def selection(self, kind, query, dimension):
        names = split(query.get(dimension, ""))
        ids = split(query.get(dimension[:-1]+"ids", ""))
        if ids:
            lookup = {v["Id"]: v["Name"] for v in self.options(kind, dimension)}
            for key in ids:
                if key not in lookup:
                    raise ValueError
                names.append(lookup[key])
        return names

    def discover(self, kind, query, latest=False):
        start, limit = pagination(query)
        movie = kind == "movie"
        field = "primary_release_date" if movie else "first_air_date"
        order = query.get("sortby", "").split(",")[0].lower()
        sort = {"communityrating": "vote_average", "premieredate": field,
                "productionyear": field, "datecreated": field}.get(order, "popularity")
        ascending = query.get("sortorder", "").lower().startswith("asc")
        if latest:
            sort, ascending = field, False
        params = dict(sort_by=sort + (".asc" if ascending else ".desc"), include_adult=str(self.config.get("include_adult", False)).lower())
        tags = self.selection(kind, query, "tags")
        if tags:
            groups = self.regions if "其他" in tags else REGIONS
            codes = []
            for tag in tags:
                if tag not in groups:
                    raise ValueError
                codes.extend(groups[tag])
            if not codes:
                return page([], query)
            params["with_origin_country"] = "|".join(dict.fromkeys(codes))
        genres = self.selection(kind, query, "genres")
        if genres:
            lookup = self.genres(kind)
            if any(g not in lookup for g in genres):
                raise ValueError
            params["with_genres"] = "|".join(str(lookup[g]) for g in genres)
        if query.get("mincommunityrating"):
            params["vote_average.gte"] = float(query["mincommunityrating"])

        ranges = year_ranges(query.get("years", ""))
        streams = []
        total = 0
        for lo, hi in ranges:
            args = params.copy()
            if hi and lo == hi:
                args["primary_release_year" if movie else "first_air_date_year"] = hi
            elif hi:
                if lo:
                    args[field+".gte"] = f"{lo}-01-01"
                args[field+".lte"] = f"{hi}-12-31"
            if latest:
                today = date.today().isoformat()
                args[field+".lte"] = min(today, args.get(field+".lte", today))
            rows, count = self.results("discover/"+kind, args, start if len(ranges)==1 else 0,
                                       limit if len(ranges)==1 else start+limit)
            streams.append(rows)
            total += count
        # Non-adjacent year ranges are disjoint. Merge before slicing.
        rows = streams[0]
        if len(streams) > 1:
            key = "release_date" if sort == "primary_release_date" else sort
            default = "" if sort == field else 0
            rows = list(heapq.merge(*streams, key=lambda r: r.get(key) or default, reverse=not ascending))
            rows = rows[start:start+limit]
        return dict(Items=[self.item(kind, r) for r in rows], StartIndex=start, TotalRecordCount=total)

    def results(self, path, params, start, limit):
        first = min(start//20+1, 500)
        rows = []
        for number in range(first, min(500, max(first, (start+limit+19)//20))+1):
            data = self.api(path, page=number, **params)
            total = min(data["total_results"], 10000)
            rows.extend(data["results"])
            if number * 20 >= total:
                break
        offset = start - (first-1)*20
        return rows[offset:offset+limit], total

    def search(self, kind, query):
        start, limit = pagination(query)
        keyword = query.get("searchterm", "")
        if not keyword:
            return page([], query)
        args = dict(query=keyword, include_adult=str(self.config.get("include_adult", False)).lower())
        if kind:
            rows, count = self.results("search/"+kind, args, start, limit)
            items = [self.item(kind, row) for row in rows]
        else:
            # Multi-search includes people. Count only the movies and shows we return.
            items = []
            count = 0
            for media in ("movie", "tv"):
                rows, subtotal = self.results("search/"+media, args, 0, start+limit)
                items.extend((r.get("popularity", 0), self.item(media, r)) for r in rows)
                count += subtotal
            items.sort(key=lambda pair: pair[0], reverse=True)
            items = [item for _, item in items[start:start+limit]]
        return dict(Items=items, StartIndex=start, TotalRecordCount=count)

    def item(self, kind, row, series=None):
        number = series if series is not None else row["id"]
        season = row.get("season_number") if kind in ("season", "episode") else None
        episode = row.get("episode_number") if kind == "episode" else None
        item = dict(Id=media_id(kind, number, season, episode), ServerId=self.server_id,
                    Type=TYPES[kind], Name=row.get("title") or row.get("name", ""),
                    OriginalTitle=row.get("original_title") or row.get("original_name", ""),
                    Overview=row.get("overview") or row.get("biography", ""),
                    IsFolder=kind in ("tv", "season"), MediaSources=[],
                    CommunityRating=row.get("vote_average", 0), ImageTags={}, BackdropImageTags=[],
                    ProviderIds={"Tmdb": str(row["id"])})
        if kind in ("movie", "episode"):
            item["MediaType"] = "Video"
        if kind in ("movie", "tv"):
            item["ParentId"] = "100" if kind == "movie" else "200"
        if series is not None:
            item.update(SeriesId=media_id("tv", series), IndexNumber=season,
                        ParentId=media_id("tv", series))
            if episode is not None:
                item.update(ParentIndexNumber=season, IndexNumber=episode,
                            SeasonId=media_id("season", series, season))
                item["ParentId"] = item["SeasonId"]
            else:
                item["ChildCount"] = row.get("episode_count", len(row.get("episodes", [])))
        released = row.get("release_date") or row.get("first_air_date") or row.get("air_date") or row.get("birthday")
        if released:
            item.update(ProductionYear=int(released[:4]), PremiereDate=released+"T00:00:00Z")
        runtime = row.get("runtime") or next(iter(row.get("episode_run_time") or []), None)
        if runtime:
            item["RunTimeTicks"] = runtime * 600000000
        imdb = row.get("imdb_id") or row.get("external_ids", {}).get("imdb_id")
        if imdb:
            item["ProviderIds"]["Imdb"] = imdb
        if row.get("genre_ids") or row.get("genres"):
            ids = row.get("genre_ids") or [g["id"] for g in row["genres"]]
            item["GenreItems"] = [g for g in self.options(kind, "genres") if int(g["Id"][1:]) in ids]
            item["Genres"] = [g["Name"] for g in item["GenreItems"]]
        codes = row.get("origin_country") or [c["iso_3166_1"] for c in row.get("production_countries", [])]
        if codes:
            names = self.countries
            item["ProductionLocations"] = [names.get(c, c) for c in codes]
            item["Tags"] = [name for name, group in self.regions.items() if set(group).intersection(codes)]
        if "credits" in row:
            credits = row["credits"]
            item["People"] = [dict(Name=p["name"], Id=media_id("person", p["id"]),
                                   Type=p.get("job", "Actor"), Role=p.get("character", ""))
                              for p in credits.get("cast", [])+credits.get("crew", [])
                              if p.get("job") in (None, "Director", "Writer", "Producer")]
        item["Studios"] = [dict(Name=s["name"]) for s in row.get("production_companies", [])]
        for name, path in self.art(row).items():
            if name == "Backdrop":
                item["BackdropImageTags"] = [digest(p)[:16] for p in path]
            elif path:
                item["ImageTags"][name] = digest(path)[:16]
        return item

    @staticmethod
    def art(row, primary_tag=None):
        images = row.get("images", {})
        # TMDB can return a poster in Discover and images.posters while
        # leaving the localized detail's poster_path empty.
        primary = row.get("poster_path") or row.get("profile_path") or row.get("still_path")
        posters = [p["file_path"] for p in images.get("posters", []) if p.get("file_path")]
        if posters:
            primary = primary or posters[0]
            if primary_tag:
                primary = next((p for p in posters if digest(p)[:16] == primary_tag), primary)
        backdrops = [row.get("backdrop_path")] + [b["file_path"] for b in images.get("backdrops", [])]
        logo = next((l["file_path"] for lang in ("zh", "en", None)
                     for l in images.get("logos", []) if l.get("iso_639_1") == lang), None)
        return dict(Primary=primary,
                    Thumb=row.get("still_path") or row.get("backdrop_path"), Logo=logo,
                    Backdrop=list(dict.fromkeys(filter(None, backdrops))))

    def detail(self, value):
        kind, number, season, episode = decode(value)
        if kind in ("season", "episode"):
            path = f"tv/{number}/season/{season}"
            if kind == "episode":
                path += f"/episode/{episode}"
            return self.api(path)
        if kind == "person":
            return self.api(f"person/{number}")
        return self.api(f"{kind}/{number}", append_to_response="credits,external_ids,images",
                        include_image_language="zh,en,null")

    def image(self, row, name, index, expected_tag=None, requested_tag=None):
        paths = self.art(row, expected_tag or requested_tag)
        key = next((k for k in paths if k.lower() == name.lower()), None)
        path = paths.get(key)
        if isinstance(path, list):
            path = path[index] if index < len(path) else None
        if not path:
            raise Missing
        if expected_tag is not None and not hmac.compare_digest(expected_tag, digest(path)[:16]):
            raise Unauthorized
        config = self.api("configuration")["images"]
        url = config["secure_base_url"] + "original" + path
        return self.fetch("images", url, 30*DAY), mimetypes.guess_type(path)[0] or "image/jpeg"

    def shows(self, value, action, query):
        kind, number, season, _ = decode(value)
        if kind not in ("tv", "season"):
            raise Missing
        if action == "seasons":
            rows = self.api(f"tv/{number}")["seasons"]
            return page([self.item("season", row, number) for row in rows], query)
        if query.get("seasonid"):
            skind, sid, season, _ = decode(query["seasonid"])
            if skind != "season" or sid != number:
                raise Missing
        elif "season" in query:
            season = int(query["season"])
        elif kind == "tv":
            season = 1
        rows = self.api(f"tv/{number}/season/{season}")["episodes"]
        return page([self.item("episode", row, number) for row in rows], query)

    def folders(self):
        return [dict(Name=name, Id=key, CollectionType=collection, Type="CollectionFolder",
                     ServerId=self.server_id, IsFolder=True)
                for key, (_, name, collection) in LIBRARIES.items()]

    def browse(self, query, latest=False):
        parent = query.get("parentid", "")
        if parent.isdigit() and len(parent) >= 12:
            kind = decode(parent)[0]
            return self.shows(parent, "seasons" if kind == "tv" else "episodes", query)
        root, *parts = parent.split(".")
        kind = library(query)
        if query.get("searchterm"):
            return self.search(kind if parent or query.get("includeitemtypes") else None, query)
        if parts:
            if not root or len(parts) > 4:
                raise Missing
            # A virtual path contains one option ID per selected dimension.
            for segment in parts[:-1]:
                key, sep, value = segment.partition("-")
                if not sep or key not in DIMENSIONS or not value.isdigit():
                    raise Missing
                query[key if key == "years" else key[:-1]+"ids"] = value
            action = parts[-1]
            if action in DIMENSIONS:
                return page([folder(option["Name"], parent+"-"+option["Id"]+".menu")
                             for option in self.options(kind, action)], query)
            if action not in ("menu", "all"):
                raise Missing
        elif not latest and not any(query.get(k) for k in (
                "includeitemtypes", "tags", "genres", "years", "genreids", "tagids", "mincommunityrating"
        )) and query.get("recursive", "").lower() != "true":
            if not root:
                return page(self.folders(), query)
            action = "menu"
        else:
            action = "all"
        if action == "menu":
            base = parent.removesuffix(".menu")
            options = [folder("全部"+LIBRARIES[root][1], base+".all")]
            for key, label in DIMENSIONS.items():
                if key not in query and key[:-1]+"ids" not in query:
                    options.append(folder("按"+label, base+"."+key))
            return page(options, query)
        return self.discover(kind, query, latest)

    def route(self, path, query, *, image_tag=None):
        if path.startswith("users/"):
            user_id, _, path = path[6:].partition("/")
            # Keep the previous single-user URL working for existing clients.
            if user_id not in (self.user_id, "me", "1"):
                raise Missing
            if not path:
                return self.user()
            if path == "views":
                return page(self.folders(), query)
        if path == "library/mediafolders":
            return page(self.folders(), query)
        if path == "sessions/capabilities/full":
            return None
        if path in ("items/filters", "items/filters2"):
            return self.filters(library(query), path.endswith("2"))
        if path in DIMENSIONS:
            return page(self.options(library(query), path), query)
        if path.startswith("genres/"):
            for genre in self.options(library(query), "genres"):
                if genre["Name"].lower() == path[7:]:
                    return genre
            raise Missing
        if path == "items/resume":
            return page([], query)
        if path == "items/latest":
            return self.browse(query, True)["Items"]
        if path == "items":
            return self.browse(query)
        if path == "search/hints":
            data = self.search(None, query)
            return dict(SearchHints=[dict(item, ItemId=item["Id"]) for item in data["Items"]],
                        TotalRecordCount=data["TotalRecordCount"])
        if path == "movies/recommendations":
            return [dict(RecommendationType=key, BaselineItemName=label,
                         Items=[self.item("movie", row) for row in self.api("movie/"+key)["results"]])
                    for key, label in (("popular", "热门电影"), ("top_rated", "高分电影"))]
        match = re.fullmatch(r"shows/(\d+)/(seasons|episodes)", path)
        if match:
            return self.shows(*match.groups(), query)
        match = re.fullmatch(r"(?:items|movies|shows)/(\d+)/similar", path)
        if match:
            kind, number, *_ = decode(match[1])
            if kind not in ("movie", "tv"):
                raise Missing
            start, limit = pagination(query)
            rows, total = self.results(f"{kind}/{number}/similar", {}, start, limit)
            return dict(Items=[self.item(kind, r) for r in rows], TotalRecordCount=total, StartIndex=start)
        if re.fullmatch(r"items/\d+/playbackinfo", path):
            return dict(MediaSources=[], ErrorCode="NoCompatibleStream")
        match = re.fullmatch(r"(persons|items)/([^/]+)(?:/images/(\w+)(?:/(\d+))?)?", path)
        if match:
            entity, value, image, index = match.groups()
            if entity == "persons":
                people = self.api("search/person", query=value)["results"]
                if not people:
                    raise Missing
                value = media_id("person", people[0]["id"])
            if value in LIBRARIES and not image:
                return next(i for i in self.folders() if i["Id"] == value)
            kind, number, *_ = decode(value)
            row = self.detail(value)
            if image:
                return self.image(row, image, int(index or 0), image_tag, query.get("tag"))
            return self.item(kind, row, number if kind in ("season", "episode") else None)
        raise Missing

    def user(self, now=None, login=False):
        now = now or utc_time()
        record = self.root / "users" / self.user_id
        try:
            created, last_login = record.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            created = utc_time(tvbox.CONFIG_FILE.stat().st_mtime)
            last_login = created
        if login:
            last_login = now
            with tvbox.atomic_cache_write(record) as stream:
                stream.write(f"{created}\n{last_login}".encode("ascii"))
        return dict(
            Id=self.user_id, Name=self.username, Prefix=self.username[:1].upper(),
            ServerId=self.server_id, HasPassword=bool(self.password),
            HasConfiguredPassword=bool(self.password), DateCreated=created,
            LastLoginDate=last_login, LastActivityDate=now,
            Configuration=dict(
                DisplayMissingEpisodes=False, HidePlayedInSuggestions=False,
                OrderedViews=[], IntroSkipMode="ShowButton", SubtitleMode="Smart",
                PlayDefaultAudioTrack=True, LatestItemsExcludes=[],
                EnableNextEpisodeAutoPlay=True, ResumeRewindSeconds=0,
                RememberAudioSelections=True, MyMediaExcludes=[], EnableLocalPassword=False,
                HidePlayedInLatest=True, RememberSubtitleSelections=True,
                HidePlayedInMoreLikeThis=False,
            ),
            Policy=dict(
                EnableSubtitleManagement=False, IsHiddenFromUnusedDevices=False,
                BlockedTags=[], EnableSyncTranscoding=False, EnableAllDevices=True,
                AccessSchedules=[], IsTagBlockingModeInclusive=False,
                EnableAudioPlaybackTranscoding=False, EnableContentDownloading=False,
                InvalidLoginAttemptCount=0, IncludeTags=[], EnableContentDeletion=False,
                AutoRemoteQuality=0, AllowTagOrRating=False, EnabledChannels=[],
                EnableLiveTvManagement=False, EnableAllChannels=True,
                EnableMediaPlayback=False, EnableRemoteControlOfOtherUsers=False,
                EnableMediaConversion=False, EnablePublicSharing=False,
                RemoteClientBitrateLimit=0, IsAdministrator=False, EnableLiveTvAccess=False,
                IsHiddenRemotely=False, EnableTranscodingQuality=False,
                EnableSharedDeviceControl=False, EnabledFolders=[], EnableSubtitleDownloading=False,
                RestrictedFeatures=[], BlockUnratedItems=[],
                AuthenticationProviderId="Emby.Server.Implementations.Library.DefaultAuthenticationProvider",
                AllowCameraUpload=False, AllowSharingPersonalItems=False, EnabledDevices=[],
                SimultaneousStreamLimit=0, IsHidden=False, EnableUserPreferenceAccess=True,
                EnableContentDeletionFromFolders=[], EnableAllFolders=True, IsDisabled=False,
                LockedOutDate=0, EnablePlaybackRemuxing=False, EnableVideoPlaybackTranscoding=False,
                ExcludedSubFolders=[], EnableRemoteAccess=True,
            ),
        )

    def session_info(self, env, auth, token, now):
        client = auth.get("client") or "Unknown"
        device = auth.get("device") or "Unknown"
        device_id = auth.get("deviceid") or digest(client + "/" + device)[:32]
        return dict(
            Id=digest(token)[:32], UserId=self.user_id, UserName=self.username,
            ServerId=self.server_id, Client=client, DeviceName=device, DeviceId=device_id,
            InternalDeviceId=int(digest(device_id)[:7], 16),
            ApplicationVersion=auth.get("version", ""), LastActivityDate=now,
            RemoteEndPoint=env.get("REMOTE_ADDR", ""), Protocol=env.get("SERVER_PROTOCOL", "HTTP/1.1"),
            PlayableMediaTypes=[], PlaylistLength=0, PlaylistIndex=-1, SupportsRemoteControl=False,
            SupportedCommands=[], AdditionalUsers=[],
            PlayState=dict(SleepTimerMode="None", PlaybackRate=1, IsPaused=False,
                           IsMuted=False, SubtitleOffset=0, RepeatMode="RepeatNone",
                           Shuffle=False, CanSeek=False),
        )

    def session(self, token):
        if not re.fullmatch(r"(?:[0-9a-f]{32}){1,2}", token):
            raise Unauthorized
        return self.root / "sessions" / digest(token)

    def handle(self, path, query, env):
        if path in ("", "system/info/public"):
            return self.info(env)
        if path == "users/public":
            return [self.user()]
        auth = authorization(env)
        method = env.get("REQUEST_METHOD", "GET")
        if path == "users/authenticatebyname" and method == "POST":
            size = int(env.get("CONTENT_LENGTH") or 0)
            if not 0 < size <= 65536:
                raise ValueError
            body = env["wsgi.input"].read(size).decode()
            fields = json.loads(body) if body.lstrip().startswith("{") else dict(parse_qsl(body))
            fields = {key.lower(): str(v) for key,v in fields.items()}
            pw = fields.get("pw", fields.get("password", ""))
            if fields.get("username") != self.username or not hmac.compare_digest(pw.encode(), self.password.encode()):
                raise Unauthorized
            token = secrets.token_hex(16)
            now = utc_time()
            user = self.user(now, login=True)
            with tvbox.atomic_cache_write(self.session(token)) as stream:
                stream.write(self.signature(token))
            return dict(User=user, AccessToken=token, ServerId=self.server_id,
                        SessionInfo=self.session_info(env, auth, token, now))
        token = (env.get("HTTP_X_EMBY_TOKEN") or env.get("HTTP_X_MEDIABROWSER_TOKEN")
                 or query.get("api_key") or auth.get("token", ""))
        if self.password:
            # Some image loaders omit session headers. Only serve the exact
            # artwork referenced by a tag previously returned in the catalog.
            if not token and method in ("GET", "HEAD") and re.fullmatch(
                r"(?:items/\d+|persons/[^/]+)/images/(?:primary|backdrop|thumb|logo)(?:/\d+)?", path
            ):
                tag = query.get("tag", "")
                if not re.fullmatch(r"[0-9a-f]{16}", tag):
                    raise Unauthorized
                return self.route(path, query, image_tag=tag)
            session = self.session(token)
            try:
                if not hmac.compare_digest(session.read_bytes(), self.signature(token)):
                    raise Unauthorized
            except FileNotFoundError:
                raise Unauthorized from None
        if path == "sessions/logout" and method == "POST":
            if token:
                self.session(token).unlink(missing_ok=True)
            return None
        if path == "system/info":
            return self.info(env, public=False)
        return self.route(path, query)

    def signature(self, token):
        return hmac.digest(token.encode(), (self.username+"\0"+self.password).encode(), "sha256")

    def info(self, env, public=True):
        address = application_uri(env).rstrip("/") + "/emby"
        info = dict(ServerName=self.config.get("server_name", "TMDB"), Version="4.8.0.0",
                    Id=self.server_id, ProductName="Emby Server", LocalAddress=address,
                    LocalAddresses=[address], RemoteAddresses=[], OperatingSystem=platform.system(),
                    StartupWizardCompleted=True, IsShuttingDown=False)
        if not public:
            info.update(OperatingSystemDisplayName=platform.system(), HasPendingRestart=False,
                        HasUpdateAvailable=False, CanSelfRestart=False, CanSelfUpdate=False,
                        SupportsLibraryMonitor=False, SupportsLocalPortConfiguration=False,
                        SupportsHttps=address.startswith("https://"), SupportsAutoRunAtStartup=False,
                        SupportsWakeServer=False, CompletedInstallations=[], InProgressInstallations=[],
                        FailedInstallations=[], PackageName="emby", IsRemoteIPFilterBlacklist=False)
        return info


def library(query):
    root = query.get("parentid", "").split(".")[0]
    if root:
        if root not in LIBRARIES:
            raise Missing
        return LIBRARIES[root][0]
    return "tv" if query.get("includeitemtypes", "").lower()=="series" else "movie"


def folder(name, value):
    return dict(Name=name, Id=value, Type="Folder", IsFolder=True)


def application(environ, start_response):
    prefix = environ.get("PATH_INFO", "")
    if prefix != "/emby" and not prefix.startswith("/emby/"):
        return tvbox.response(start_response, "404 Not Found", b"Not found.\n")
    try:
        raw = prefix[5:].strip("/")
        try:
            path = raw.encode("latin1").decode().lower()
        except UnicodeEncodeError:
            path = raw.lower()
        query = {k.lower(): v for k,v in parse_qsl(environ.get("QUERY_STRING", ""))}
        result = Catalog().handle(path, query, environ)
        if result is None:
            start_response("204 No Content", [])
            return []
        if isinstance(result, tuple):
            return tvbox.response(start_response, "200 OK", *result)
        body = json.dumps(result, ensure_ascii=False).encode()
        return tvbox.response(start_response, "200 OK", body, "application/json; charset=utf-8")
    except Missing:
        status = "404 Not Found"
    except Unauthorized:
        status = "401 Unauthorized"
    except ValueError:
        status = "400 Bad Request"
    except (OSError, HTTPException):
        status = "502 Bad Gateway"
    except (KeyError, TypeError, yaml.YAMLError):
        status = "500 Internal Server Error"
    return tvbox.response(start_response, status, (status+"\n").encode())
