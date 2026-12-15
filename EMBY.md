# 基于 TMDB 的只读 Emby 媒体库设计

本文记录接口设计。当前实现与初始方案的差异见下方说明。服务支持登录、浏览、筛选、搜索和查看影视详情，不提供流媒体、下载或播放进度服务。影视元数据按需从 TMDB 获取并在本地缓存，无需预先抓取整个媒体库或维护本地影视数据库。

### 当前实现说明

- `tvbox.wsgi` 是统一入口。服务器地址使用 `/emby` 前缀，默认用户名为 `emby`。未配置密码时允许匿名浏览，公网部署前请设置 `emby.password`。
- `tmdb.api_key` 同时支持传统 API Key 和 JWT 格式的读取令牌。后者通过 Authorization Bearer 请求头发送。
- 以第 3 节的分组规则为准。地区通过 Tags 或 TagIds 查询，国家列表在首次使用“其他”或生成地区元数据时获取并缓存 30 天。地区与题材均使用竖线合并同维度的多个值。
- 标准 Years 数组只能放整数。每组用末年编码，2020 表示 2016–2020，1950 表示“其他”。原生客户端可能只显示末年。`/Years` 的 Name 和虚拟目录显示完整区间。也可直接传 `Years=2016-2020`。分组由当前年份和规则生成，不逐年探测；某些组合可能没有结果。
- 虚拟目录通过非递归的 `/Users/{userId}/Items?ParentId=100` 或 `ParentId=200` 进入。传入 `Recursive=true`、媒体类型或筛选条件时直接查询媒体。目录 ID 是带分隔符的字符串。
- 关键词搜索与 Discover 筛选分开，SearchTerm 优先。跨库搜索分别请求电影和电视剧，再合并结果。搜索不叠加地区、年份或题材条件。
- 运行离线测试使用 `python -m unittest discover -s test -p '*test.py'`。

## 1. 整体架构

```text
Emby 客户端 / TVBox 客户端
            │
      tvbox.wsgi application
            ├── /emby 或 /emby/* → emby.py application → 本地缓存 → TMDB API
            └── 其他路径          → tvbox.py application → 原有业务逻辑
```

| 媒体库 | ParentId 示例 | CollectionType | 媒体类型 | TMDB 数据来源 |
|---|---|---|---|---|
| 电影 | 100 | movies | Movie | /discover/movie |
| 电视剧 | 200 | tvshows | Series | /discover/tv |

两个库分别支持地区、年份、题材组合筛选。建议同时提供标准 Emby 筛选接口和虚拟分类目录，两者共用查询和缓存逻辑。

## 2. Emby 接口清单

下表省略 Emby 前缀 `/emby` 和 TMDB 前缀 `https://api.themoviedb.org/3`。未标明方法时使用 GET。TMDB API 请求由服务端附加 `api_key`，支持本地化的接口默认传入 `language=zh-CN`。路径中的 Emby ID 先解码为相应的 TMDB ID、季号和集号。

### 2.1 服务器信息与认证

登录后使用 User.Id 构造用户路径。用户 ID 根据服务器 ID 和用户名稳定生成，旧的 /Users/1 路径保留兼容。新令牌为 32 位十六进制字符串，已有 64 位令牌在注销前仍可用。请求可通过 X-Emby-Token 传递令牌。客户端及设备信息取自 Emby 认证请求头。

在嵌入式 mod_wsgi 中，更新 emby.py 后可执行 `touch tvbox.wsgi` 触发入口脚本重新加载。入口在每次加载时读取一次 emby.py。

采用本地单用户模式，不依赖 TMDB 用户系统。

| Emby 接口 | 功能 | 数据来源 | 返回数据组装 |
|---|---|---|---|
| /System/Info/Public | 公开信息 | 本地配置 | ServerName、Version、Id、ProductName、LocalAddress |
| /System/Info | 服务器详情 | 本地配置及运行环境 | 补充服务器状态、操作系统等字段 |
| /Users/Public | 可登录用户 | 本地用户 | 默认用户列表 |
| POST /Users/AuthenticateByName | 登录 | 本地校验用户名、密码 | User、AccessToken、ServerId、SessionInfo |
| /Users/Me | 当前用户 | Token 对应用户 | 用户信息 |
| /Users/{userId} | 指定用户 | 本地用户 | 名称、ID、权限、偏好设置 |
| /Users/{userId}/Views | 媒体库列表 | 本地定义 | 电影、电视剧两个 CollectionFolder |
| /Library/MediaFolders | 媒体库目录 | 本地定义 | 与 Views 对应的目录 |
| POST /Sessions/Capabilities/Full | 客户端上报能力 | 无上游请求 | 204 No Content |
| POST /Sessions/Logout | 退出登录 | 本地会话 | 注销 Token，返回 204 |

参考 [Emby 用户认证](https://dev.emby.media/doc/restapi/User-Authentication.html)和[媒体库视图](https://dev.emby.media/reference/RestAPI/UserViewsService/getUsersByUseridViews.html)。

### 2.2 筛选条件

根据 `ParentId` 或 `IncludeItemTypes` 选择电影或电视剧题材和年份缓存。

| Emby 接口 | 功能 | TMDB 数据来源及传参 | 返回数据组装 |
|---|---|---|---|
| /Items/Filters | 获取筛选项 | /configuration/countries、/genre/movie/list 或 /genre/tv/list、年份分组规则 | Genres、Tags 为名称数组，Years 为整数数组，OfficialRatings 为空数组 |
| /Items/Filters2 | 对象形式的筛选项 | 同上 | 题材和地区返回 Name、Id 对象，年份返回整数数组 |
| /Genres | 题材列表 | /genre/movie/list 或 /genre/tv/list | genres 转为 Genre 类型的 Items |
| /Genres/{name} | 题材详情 | 缓存的题材列表 | 按名称查找并返回题材对象 |
| /Tags | 地区列表 | /configuration/countries?language=zh-CN | 国家和地区转为 Tag 类型的 Items |
| /Years | 年份列表 | 第 3 节的年份分组规则 | 年份组选项转为 Year 类型的 Items |

[Emby 标准筛选接口](https://dev.emby.media/doc/restapi/Filtering.html)没有独立的地区字段。使用 Tags 承载地区，客户端可能显示为“标签”或隐藏该项。Filters2、Tags、Years 是拟提供的兼容入口，具体响应结构需结合目标客户端验证。

### 2.3 列表与搜索

| Emby 接口 | 功能 | TMDB 数据来源及传参 | 返回数据组装 |
|---|---|---|---|
| /Users/{userId}/Items | 浏览、筛选、分页 | /discover/movie 或 /discover/tv，按第 4 节转换参数 | results 转 Items，total_results 转 TotalRecordCount，保留 StartIndex |
| /Items | 通用查询 | 与用户列表共用查询 | 同上 |
| /Users/{userId}/Items/Latest | 最新作品 | Discover 按上映或首播日期倒序，primary_release_date.lte 或 first_air_date.lte 设为今天 | 返回媒体对象数组 |
| /Users/{userId}/Items/Resume | 继续观看 | 无 | 空分页结果 |
| /Search/Hints | 搜索建议 | /search/movie 和 /search/tv，传 query={keyword} | 仅保留电影和电视剧，转为 SearchHints |
| /Users/{userId}/Items?SearchTerm=... | 关键词搜索 | 按库调用 /search/movie、/search/tv 或两者，传 query 和 page | 过滤非影视结果，组装分页结果 |
| /Items/{id}/Similar | 相似作品 | /movie/{id}/similar 或 /tv/{id}/similar | 相似媒体分页列表 |
| /Movies/{id}/Similar | 相似电影 | /movie/{id}/similar | 电影分页列表 |
| /Shows/{id}/Similar | 相似电视剧 | /tv/{id}/similar | 电视剧分页列表 |
| /Movies/Recommendations | 推荐电影 | /movie/popular、/movie/top_rated | 热门、高分两个非个性化分组 |

参考 [Emby Items](https://dev.emby.media/reference/RestAPI/ItemsService/getItems.html) 和 [User Items](https://dev.emby.media/reference/RestAPI/ItemsService/getUsersByUseridItems.html)。

### 2.4 媒体详情与电视剧层级

| Emby 接口 | 功能 | TMDB 数据来源及传参 | 返回数据组装 |
|---|---|---|---|
| /Users/{userId}/Items/{id} | 电影或剧集详情 | /movie/{id} 或 /tv/{id}，传 append_to_response=credits,external_ids,images | 标题、简介、评分、年份、题材、地区、演职员、图片 |
| /Items/{id} | 通用详情 | 同上，按 ID 类型分发 | 共用用户详情逻辑 |
| /Shows/{id}/Seasons | 季列表 | /tv/{id} | seasons 转为 Season 类型的 Items |
| /Shows/{id}/Episodes | 指定季的分集列表 | /tv/{id}/season/{season_number} | episodes 转为 Episode 类型的 Items |
| /Users/{userId}/Items/{seasonId} | 季详情 | /tv/{id}/season/{season_number} | 季名称、简介、海报、集数、首播时间 |
| /Users/{userId}/Items/{episodeId} | 单集详情 | /tv/{id}/season/{season_number}/episode/{episode_number} | 集名称、简介、评分、截图、集号 |
| /Persons/{name} | 人物详情 | /search/person?query={name} 查找 ID，再请求 /person/{id} | 简介、头像、出生日期 |

浏览层级为电视剧库 → 剧名 → 季 → 集。季和单集详情与常规详情使用同一路由，按 ID 解码结果分发。

### 2.5 图片

部分客户端的图片加载器不发送登录令牌。启用密码时，未携带令牌的 GET/HEAD 图片请求必须提供与目标图片匹配的 `tag`（取自 ImageTags 或 BackdropImageTags）。该值是图片路径的摘要，并非会话密钥。持有完整图片链接的人在注销后仍能访问该图片。无效令牌不会回退到 tag 校验，其他受保护接口仍要求登录。

根据 TMDB `/configuration` 返回的图片地址及可用尺寸构造 URL，由 emby.py 代理并缓存图片，向客户端返回图片二进制数据及对应的 Content-Type。

| Emby 接口 | TMDB 数据来源 | 组装规则 |
|---|---|---|
| /Items/{id}/Images/Primary | poster_path | 海报 |
| /Items/{id}/Images/Backdrop | backdrop_path | 默认背景图 |
| /Items/{id}/Images/Backdrop/{index} | images.backdrops | 按索引取图 |
| /Items/{id}/Images/Thumb | still_path 或 backdrop_path | 单集优先使用剧照 |
| /Items/{id}/Images/Logo | images.logos | 优先中文，其次英文和无语言标记的图片 |
| /Persons/{name}/Images/Primary | profile_path | 演员或导演头像 |

### 2.6 播放及下载

这些请求均不访问 TMDB。详情不虚构文件路径、视频编码、播放地址或媒体源。

| Emby 接口 | 处理方式 |
|---|---|
| /Items/{id}/PlaybackInfo | 返回空 MediaSources 和无兼容播放源的错误信息 |
| /Videos/{id}/stream、/Videos/{id}/stream.{ext} | 404 |
| /Videos/{id}/master.m3u8 | 404 |
| /Items/{id}/Download | 404 |
| /Sessions/Playing、/Sessions/Playing/Progress、/Sessions/Playing/Stopped | 不提供播放会话，不记录进度和状态 |

## 3. 筛选项的数据来源

### 3.1 地区

请求 [TMDB Countries](https://developer.themoviedb.org/reference/configuration-countries) 的 `/configuration/countries?language=zh-CN`，读取 iso_3166_1、native_name、english_name，维护显示名与 ISO 代码的双向映射。实际显示名称以 TMDB 返回的本地化数据为准。

| 显示名示例 | 中国 | 中国香港 | 中国台湾 | 美国 | 日本 | 韩国 | 英国 | 法国 |
|---|---|---|---|---|---|---|---|---|
| ISO 代码 | CN | HK | TW | US | JP | KR | GB | FR |

电影和电视剧均使用 `with_origin_country=US` 这样的参数筛选作品来源地区。发行地区 region 和原始语言 with_original_language 不能准确表达作品来源。

地区映射：
1. 内地：CN
2. 港台：TW、HK、MO
3. 日本：JP
4. 韩国：KR
5. 北美：US、CA
6. 欧洲：全部44个欧洲国家的iso_3166_1码（硬编码）
7. 其他：从TMDB拉取的其他所有country中不属于上面任何一类的，TMDB拉取的country list 可以做本地缓存，有效期一个月。

### 3.2 年份

电影单年使用 primary_release_year，电视剧使用 first_air_date_year。区间使用 primary_release_date 或 first_air_date 的 .gte 和 .lte 日期边界，包含首尾年份。“其他”只传上界 1950-12-31。

年份映射规则：
- 2021年及以后：每年为一个筛选条件
- 2001-2020年：每5年为一个筛选条件，共4个
- 1951-2000年以前：每10年为一个筛选条件，共5个
- 1950年及以前：统一为一个条件“其他”

### 3.3 题材

分别请求 [电影题材](https://developer.themoviedb.org/reference/genre-movie-list) `/genre/movie/list?language=zh-CN` 和[电视剧题材](https://developer.themoviedb.org/reference/genre-tv-list) `/genre/tv/list?language=zh-CN`，从 genres 数组动态建立名称与 ID 的映射。

| 电影题材示例 | 动作 | 冒险 | 动画 | 喜剧 | 犯罪 | 剧情 | 恐怖 | 爱情 | 科幻 |
|---|---|---|---|---|---|---|---|---|---|
| TMDB ID | 28 | 12 | 16 | 35 | 80 | 18 | 27 | 10749 | 878 |

电影科幻的 ID 为 878，电视剧科幻与奇幻的 ID 为 10765。示例数据不硬编码到模块中。

## 4. Emby 查询参数与 TMDB 参数映射

参考 [Movie Discover](https://developer.themoviedb.org/reference/discover-movie) 和 [TV Discover](https://developer.themoviedb.org/reference/discover-tv)。

| Emby 参数 | 电影 | 电视剧 |
|---|---|---|
| ParentId、IncludeItemTypes | Movie → /discover/movie | Series → /discover/tv |
| Genres、GenreIds | 名称或编码 ID 转 with_genres | 按电视剧题材表转换 |
| Tags、TagIds | 地区名称或编码 ID 转 with_origin_country | 同左 |
| Years | primary_release_year | first_air_date_year |
| MinCommunityRating | vote_average.gte | 同左 |
| SearchTerm | /search/movie?query=... | /search/tv?query=... |
| StartIndex、Limit | 计算 page、页数和页内截取范围 | 同左 |
| SortBy、SortOrder | sort_by，方向为 asc 或 desc | 同左 |

### 4.1 排序

| SortBy | 电影 sort_by | 电视剧 sort_by |
|---|---|---|
| 默认 | popularity.desc | popularity.desc |
| CommunityRating | vote_average.desc | vote_average.desc |
| PremiereDate | primary_release_date.desc | first_air_date.desc |
| ProductionYear | primary_release_date.desc | first_air_date.desc |
| DateCreated | primary_release_date.desc | first_air_date.desc |

表中以降序为例。服务没有本地入库时间，DateCreated 使用上映或首播日期近似。

### 4.2 组合筛选示例

用户在电影库选择北美、2024 年、科幻，按评分降序排列。以下请求为方便阅读省略 URL 编码。

```http
GET /emby/Users/{userId}/Items?ParentId=100&IncludeItemTypes=Movie&Tags=北美&Years=2024&Genres=科幻&SortBy=CommunityRating&SortOrder=Descending&StartIndex=0&Limit=20
```

电影库对应的 TMDB 请求为

```http
GET /3/discover/movie?api_key={api_key}&language=zh-CN&with_origin_country=US%7CCA&primary_release_year=2024&with_genres=878&sort_by=vote_average.desc&include_adult=false&page=1
```

电视剧库选择对应题材时请求为

```http
GET /3/discover/tv?api_key={api_key}&language=zh-CN&with_origin_country=US%7CCA&first_air_date_year=2024&with_genres=10765&sort_by=vote_average.desc&include_adult=false&page=1
```

### 4.3 多选语义

不同维度取交集，同一维度取并集。Emby 的 Genres 和 Tags 名称用竖线分隔，Years 用逗号分隔。

| 选择 | 处理方式 |
|---|---|
| 北美、科幻、2024 年 | 三个条件放在同一次 Discover 查询中 |
| 科幻或动作 | with_genres=878&#124;28 |
| 2023 或 2024 年 | 使用上映或首播日期的 gte、lte 参数指定连续年份范围 |
| 2020 或 2024 年 | 分别查询，按指定排序合并 |
| 北美或日本 | 同一次请求传 with_origin_country=US&#124;CA&#124;JP |

非连续年份段互不重叠，分段查询后按排序字段合并，再执行分页。

## 5. 返回数据组装

| Emby 字段 | TMDB 电影 | TMDB 电视剧 |
|---|---|---|
| Id | 电影类型编码及 id | 电视剧类型编码及 id |
| Name | title | name |
| OriginalTitle | original_title | original_name |
| Type | Movie | Series |
| MediaType | Video | 按剧集容器处理 |
| IsFolder | false | true |
| Overview | overview | overview |
| ProductionYear | release_date 的年份 | first_air_date 的年份 |
| PremiereDate | release_date | first_air_date |
| CommunityRating | vote_average | vote_average |
| Genres、GenreItems | genre_ids 或 genres 转名称及编码 ID | 同左 |
| ProductionLocations、Tags | 来源地区，缺失时可用制作地区补充展示 | origin_country 转地区名 |
| RunTimeTicks | runtime 分钟数 × 600000000 | 单集时长换算 |
| People | credits.cast、credits.crew | 同左 |
| Studios | production_companies | 同左 |
| ProviderIds.Tmdb | id | id |
| ProviderIds.Imdb | imdb_id | external_ids.imdb_id |
| ImageTags.Primary | 根据 poster_path 生成 | 同左 |
| BackdropImageTags | 根据 backdrop_path 生成 | 同左 |
| MediaSources | 空数组 | 空数组 |

列表只组装已有数据。缺少的地区、演职员、片长等字段在进入详情页时补全，避免逐条请求详情。

### 5.1 筛选结果示例

```json
{
  "Genres": ["动作", "冒险", "动画", "喜剧", "犯罪", "剧情", "科幻"],
  "Tags": ["内地", "港台", "日本", "韩国", "北美", "欧洲", "其他"],
  "Years": [2026, 2025, 2024, 2023, 2022, 2021, 2020, 2015, 2010, 2005, 2000, 1990, 1980, 1970, 1960, 1950],
  "OfficialRatings": []
}
```

### 5.2 媒体列表结构示例

```json
{
  "Items": [
    {
      "Id": "100000069466",
      "Name": "示例电影",
      "OriginalTitle": "Example Movie",
      "Type": "Movie",
      "MediaType": "Video",
      "IsFolder": false,
      "ProductionYear": 2024,
      "PremiereDate": "2024-05-01T00:00:00Z",
      "CommunityRating": 8.2,
      "Overview": "影片简介",
      "Genres": ["科幻", "冒险"],
      "ProviderIds": {"Tmdb": "69466"},
      "ImageTags": {"Primary": "a8f703d1"},
      "BackdropImageTags": ["b8e30123"],
      "MediaSources": []
    }
  ],
  "TotalRecordCount": 128,
  "StartIndex": 0
}
```

## 6. 媒体 ID

使用可逆数字字符串，避免不同类型的 TMDB ID 冲突，便于直接还原上游请求参数。

| 对象 | 编码方案 |
|---|---|
| 电影库、电视剧库 | 100、200 |
| 电影 | 1 + 固定宽度 TMDB ID |
| 电视剧 | 2 + 固定宽度 TMDB ID |
| 季 | 3 + 电视剧 TMDB ID + 季号 |
| 集 | 4 + 电视剧 TMDB ID + 季号 + 集号 |
| 人物 | 5 + TMDB 人物 ID |
| 电影题材 | 6 + TMDB 题材 ID |
| 电视剧题材 | 7 + TMDB 题材 ID |
| 地区 | 8 + 地区组序号（1–7） |

季号、集号采用固定宽度。实现时需核对各段宽度、特殊季和客户端整数精度，确保 ID 可往返解码。

## 7. 分页

以 TMDB 每页 20 条、Limit 为正整数为例。

```python
first_page = start_index // 20 + 1
last_page = (start_index + limit - 1) // 20 + 1
offset = start_index % 20
items = merged_results[offset:offset + limit]
```

| StartIndex | Limit | TMDB 页码 | 合并后截取 |
|---:|---:|---|---|
| 0 | 20 | 1 | 全部 |
| 20 | 20 | 2 | 全部 |
| 0 | 30 | 1、2 | 前 30 条 |
| 30 | 30 | 2、3 | 跳过 10 条，取 30 条 |
| 40 | 50 | 3、4、5 | 前 50 条 |

单次 Discover 查询使用 total_results，并考虑上游可访问页数上限，避免客户端持续请求不可访问的页面。

## 8. 本地缓存

沿用 Python 标准库、文件缓存和 YAML 配置。建议在 `cache/emby/` 下按用途建立子目录。

| 子目录 | 内容 | 建议有效期 |
|---|---|---|
| configuration/ | 国家及地区列表 | 30 天 |
| configuration/ | 图片配置 | 7 天 |
| genres/ | 电影、电视剧题材列表 | 7 天 |
| discover/ | 筛选结果、热门列表 | 1 小时 |
| search/ | 搜索结果 | 30 分钟 |
| details/ | 电影详情 | 24 小时 |
| details/ | 电视剧、季、集详情 | 6 小时 |
| images/ | 图片 | 30 天 |

使用排除 API Key 后的请求路径和参数生成缓存文件名摘要。先写临时文件再原子替换，避免 WSGI 多进程读到未写完的数据。

## 9. 配置

复用 tvbox.yaml 已有的 tmdb.api_key。以下为建议配置，密钥仅作占位，其余新增项可选。

```yaml
tmdb:
  api_key: "已有的API_KEY"
  language: zh-CN
  timeout: 30

emby:
  server_name: TMDB
  username: emby
  password: ""
  cache_directory: cache/emby
  include_adult: false
```

公网部署应设置非空密码。TMDB API Key 仅供服务端使用，不返回客户端，也不写入日志。

## 10. WSGI 分发

tvbox.wsgi 保留路径初始化逻辑，新增统一入口。无需改动 tvbox.py。

```python
import sys
from pathlib import Path


script_directory = str(Path(__file__).resolve().parent)
if script_directory not in sys.path:
    sys.path.insert(0, script_directory)

from emby import application as emby_application
from tvbox import application as tvbox_application


def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if path == "/emby" or path.startswith("/emby/"):
        return emby_application(environ, start_response)
    return tvbox_application(environ, start_response)
```

emby.py 独立校验前缀。下例只展示入口校验，response 和具体路由留待实现。

```python
def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if path != "/emby" and not path.startswith("/emby/"):
        return response(start_response, "404 Not Found", b"Not found.\n")

    path = path[len("/emby"):] or "/"
    # Emby 接口路由
```

| 请求路径 | 处理模块 |
|---|---|
| /emby、/emby/ | emby.py |
| /emby/System/Info/Public、/emby/Users/{userId}/Items、/emby/Items/Filters | emby.py |
| /embytest、/res/xxx、其他原有路径 | tvbox.py |

## 11. 兼容性与虚拟分类目录

| 问题 | 建议处理方案 |
|---|---|
| 客户端未展示标签筛选 | 使用虚拟目录补充地区入口 |
| TMDB 没有有效年份列表 | 按年份分组规则生成选项 |
| Search 不支持完整 Discover 条件 | 分开实现搜索与分类筛选，组合搜索另行处理过滤、计数和分页 |
| 客户端依赖可播放媒体源 | 如实返回无播放源状态，验证登录、浏览、详情是否可用 |

建议在两个库中提供以下虚拟目录，方便只支持目录浏览的客户端使用。

```text
电影
├── 全部电影
├── 按地区
│   ├── 内地
│   ├── 北美
│   └── 日本
├── 按年份
│   ├── 2026
│   ├── 2025
│   └── 2024
└── 按题材
    ├── 动作
    ├── 喜剧
    └── 科幻
```

虚拟目录通过 `/Users/{userId}/Items?ParentId=...` 浏览，目录 ID 需能还原媒体库及已选条件。逐层选择时保留之前的条件，例如“电影 → 按地区 → 北美 → 按年份 → 2024 → 按题材 → 科幻”。最终与标准筛选入口共用同一套 Discover 查询及缓存。
