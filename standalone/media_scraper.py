#!/usr/bin/env python3
"""
独立媒体刮削工具 (Standalone Media Scraper)

识别影视剧，按照命名规范重命名文件，并生成 NFO 元数据文件和下载封面图片。
参考 NAS-Tools 项目的刮削逻辑实现，可独立运行。

用法:
    python media_scraper.py <文件夹路径> --type movie
    python media_scraper.py <文件夹路径> --type tv [--season 1]

环境变量:
    TMDB_API_KEY - TMDB API 密钥 (也可使用 --api-key 参数)

依赖:
    pip install requests
"""

import argparse
import os
import re
import sys
import time
from xml.dom import minidom

try:
    import requests
except ImportError:
    print("错误: 请先安装 requests 库:  pip install requests")
    sys.exit(1)

# ============================================================
# 常量
# ============================================================

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/original"

VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".ts", ".rmvb", ".wmv", ".flv",
    ".mov", ".m4v", ".mpg", ".mpeg", ".webm", ".iso", ".m2ts",
}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt"}

# ============================================================
# 文件名解析
# ============================================================

# 用于截断标题的正则列表 (遇到这些标记就认为标题结束)
_CUT_PATTERNS = [
    r"[\s.\[(](?:19|20)\d{2}[\s.\])]",                          # 年份
    r"[Ss]\d{1,2}",                                              # S01
    r"[Ee][Pp]?\d{1,3}",                                         # E01 EP01
    r"(?:1080|2160|720|480)[pPiI]",                               # 分辨率
    r"4[Kk]",
    r"(?:BluRay|WEB[-.]?DL|WEB[-.]?Rip|HDTV|BDRip|DVDRip|REMUX)",
    r"(?:x264|x265|H\.?264|H\.?265|HEVC|AVC)",
    r"(?:AAC|DTS|FLAC|AC3|TrueHD|Atmos)",
    r"(?:10bit|HDR|DV|Dolby\.?Vision)",
]
_CUT_RE = re.compile("|".join(_CUT_PATTERNS), re.IGNORECASE)


def clean_title(name: str) -> str:
    """从文件名 / 文件夹名中提取干净的标题"""
    name = os.path.splitext(name)[0]
    m = _CUT_RE.search(name)
    if m:
        name = name[: m.start()]
    name = re.sub(r"[._\[\]()]", " ", name)
    name = re.sub(r"\s+", " ", name).strip().rstrip(" -")
    return name


def extract_year(name: str):
    """从名称中提取四位年份，返回字符串或 None"""
    m = re.search(r"[\s.\[(-]?((?:19|20)\d{2})[\s.\])-]?", name)
    return m.group(1) if m else None


def parse_episode(filename: str):
    """
    从文件名解析 (季, 集) 号。
    返回 (season: int|None, episode: int|None)
    """
    name = os.path.splitext(filename)[0]

    # S01E01
    m = re.search(r"[Ss](\d{1,2})\s*[Ee](\d{1,3})", name)
    if m:
        return int(m.group(1)), int(m.group(2))

    # EP01
    m = re.search(r"[Ee][Pp]\s*(\d{1,3})", name)
    if m:
        return None, int(m.group(1))

    # E01 (前面不是字母)
    m = re.search(r"(?<![a-zA-Z])[Ee](\d{1,3})(?!\d)", name)
    if m:
        return None, int(m.group(1))

    # 第X集 / 第X话
    m = re.search(r"第\s*(\d{1,3})\s*[集话話]", name)
    if m:
        return None, int(m.group(1))

    # 独立数字 (如 "Name - 01")
    m = re.search(r"[\s.\-_]+(\d{1,3})(?:[\s.\-_v]|$)", name)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 999:
            return None, num

    return None, None


# ============================================================
# TMDB API 客户端
# ============================================================


class TMDBClient:
    """轻量 TMDB v3 API 封装"""

    def __init__(self, api_key: str, language: str = "zh-CN"):
        self.api_key = api_key
        self.language = language
        self.session = requests.Session()

    def _get(self, path: str, extra=None):
        params = {"api_key": self.api_key, "language": self.language}
        if extra:
            params.update(extra)
        r = self.session.get(f"{TMDB_API_BASE}{path}", params=params, timeout=15)
        r.raise_for_status()
        return r.json()

    # -- 搜索 --
    def search_movie(self, query, year=None):
        p = {"query": query}
        if year:
            p["year"] = year
        return self._get("/search/movie", p).get("results", [])

    def search_tv(self, query, year=None):
        p = {"query": query}
        if year:
            p["first_air_date_year"] = year
        return self._get("/search/tv", p).get("results", [])

    # -- 详情 --
    def movie_detail(self, mid):
        return self._get(f"/movie/{mid}", {"append_to_response": "credits,external_ids"})

    def tv_detail(self, tid):
        return self._get(f"/tv/{tid}", {"append_to_response": "credits,external_ids"})

    def tv_season(self, tid, sn):
        return self._get(f"/tv/{tid}/season/{sn}")

    # -- 图片 URL --
    def img(self, path):
        return f"{TMDB_IMAGE_BASE}{path}" if path else None


# ============================================================
# NFO 生成
# ============================================================


def _node(doc, parent, tag, text=""):
    el = doc.createElement(tag)
    if text is not None and str(text):
        el.appendChild(doc.createTextNode(str(text)))
    parent.appendChild(el)
    return el


def _cdata(doc, parent, tag, text=""):
    el = doc.createElement(tag)
    el.appendChild(doc.createCDATASection(text or ""))
    parent.appendChild(el)
    return el


def _write_nfo(doc, path):
    with open(path, "wb") as f:
        f.write(doc.toprettyxml(indent="  ", encoding="utf-8"))
    print(f"  [NFO] {os.path.basename(path)}")


def _add_credits(doc, root, credits_data):
    """向 NFO 添加导演与演员"""
    for crew in credits_data.get("crew") or []:
        if crew.get("job") == "Director":
            d = _node(doc, root, "director", crew.get("name", ""))
            d.setAttribute("tmdbid", str(crew.get("id", "")))
    for cast in (credits_data.get("cast") or [])[:20]:
        actor = _node(doc, root, "actor")
        _node(doc, actor, "name", cast.get("name", ""))
        _node(doc, actor, "type", "Actor")
        _node(doc, actor, "role", cast.get("character", ""))
        _node(doc, actor, "tmdbid", str(cast.get("id", "")))
        if cast.get("profile_path"):
            _node(doc, actor, "thumb", f"{TMDB_IMAGE_BASE}{cast['profile_path']}")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def gen_movie_nfo(info: dict, path: str):
    doc = minidom.Document()
    root = _node(doc, doc, "movie")
    _node(doc, root, "dateadded", _now())
    _node(doc, root, "title", info.get("title", ""))
    _node(doc, root, "originaltitle", info.get("original_title", ""))
    release = info.get("release_date") or ""
    _node(doc, root, "premiered", release)
    _node(doc, root, "year", release[:4] if len(release) >= 4 else "")
    _node(doc, root, "rating", str(info.get("vote_average", 0)))
    _node(doc, root, "tmdbid", str(info.get("id", "")))

    uid = _node(doc, root, "uniqueid", str(info.get("id", "")))
    uid.setAttribute("type", "tmdb")
    uid.setAttribute("default", "true")

    ext = info.get("external_ids") or {}
    if ext.get("imdb_id"):
        imdb = _node(doc, root, "uniqueid", ext["imdb_id"])
        imdb.setAttribute("type", "imdb")
    if ext.get("tvdb_id"):
        tvdb = _node(doc, root, "uniqueid", str(ext["tvdb_id"]))
        tvdb.setAttribute("type", "tvdb")

    _cdata(doc, root, "plot", info.get("overview", ""))
    _cdata(doc, root, "outline", info.get("overview", ""))

    for g in info.get("genres") or []:
        _node(doc, root, "genre", g.get("name", ""))

    _add_credits(doc, root, info.get("credits") or {})
    _write_nfo(doc, path)


def gen_tvshow_nfo(info: dict, path: str):
    doc = minidom.Document()
    root = _node(doc, doc, "tvshow")
    _node(doc, root, "dateadded", _now())
    _node(doc, root, "title", info.get("name", ""))
    _node(doc, root, "originaltitle", info.get("original_name", ""))
    first_air = info.get("first_air_date") or ""
    _node(doc, root, "premiered", first_air)
    _node(doc, root, "year", first_air[:4] if len(first_air) >= 4 else "")
    _node(doc, root, "rating", str(info.get("vote_average", 0)))
    _node(doc, root, "tmdbid", str(info.get("id", "")))
    _node(doc, root, "season", "-1")
    _node(doc, root, "episode", "-1")

    uid = _node(doc, root, "uniqueid", str(info.get("id", "")))
    uid.setAttribute("type", "tmdb")
    uid.setAttribute("default", "true")

    ext = info.get("external_ids") or {}
    if ext.get("imdb_id"):
        imdb = _node(doc, root, "uniqueid", ext["imdb_id"])
        imdb.setAttribute("type", "imdb")
    if ext.get("tvdb_id"):
        tvdb = _node(doc, root, "uniqueid", str(ext["tvdb_id"]))
        tvdb.setAttribute("type", "tvdb")

    _cdata(doc, root, "plot", info.get("overview", ""))
    _cdata(doc, root, "outline", info.get("overview", ""))

    for g in info.get("genres") or []:
        _node(doc, root, "genre", g.get("name", ""))

    _add_credits(doc, root, info.get("credits") or {})
    _write_nfo(doc, path)


def gen_season_nfo(season_info: dict, season_num: int, path: str):
    doc = minidom.Document()
    root = _node(doc, doc, "season")
    _node(doc, root, "dateadded", _now())
    _cdata(doc, root, "plot", season_info.get("overview", ""))
    _node(doc, root, "title", f"季 {season_num}")
    _node(doc, root, "premiered", season_info.get("air_date", ""))
    yr = (season_info.get("air_date") or "")[:4]
    _node(doc, root, "year", yr if len(yr) == 4 else "")
    _node(doc, root, "seasonnumber", str(season_num))
    _write_nfo(doc, path)


def gen_episode_nfo(ep: dict, sn: int, en: int, path: str):
    doc = minidom.Document()
    root = _node(doc, doc, "episodedetails")
    _node(doc, root, "dateadded", _now())
    _node(doc, root, "title", ep.get("name") or f"第 {en} 集")
    _node(doc, root, "tmdbid", str(ep.get("id", "")))
    uid = _node(doc, root, "uniqueid", str(ep.get("id", "")))
    uid.setAttribute("type", "tmdb")
    uid.setAttribute("default", "true")
    _cdata(doc, root, "plot", ep.get("overview", ""))
    _node(doc, root, "aired", ep.get("air_date", ""))
    _node(doc, root, "season", str(sn))
    _node(doc, root, "episode", str(en))
    _node(doc, root, "rating", str(ep.get("vote_average", 0)))

    for crew in ep.get("crew") or []:
        if crew.get("job") == "Director":
            d = _node(doc, root, "director", crew.get("name", ""))
            d.setAttribute("tmdbid", str(crew.get("id", "")))
    for gs in (ep.get("guest_stars") or [])[:10]:
        a = _node(doc, root, "actor")
        _node(doc, a, "name", gs.get("name", ""))
        _node(doc, a, "type", "Actor")
        _node(doc, a, "role", gs.get("character", ""))
        _node(doc, a, "tmdbid", str(gs.get("id", "")))

    _write_nfo(doc, path)


# ============================================================
# 图片下载
# ============================================================


def download_image(url, out_path):
    if not url:
        return
    if os.path.exists(out_path):
        print(f"  [IMG] {os.path.basename(out_path)} (已存在，跳过)")
        return
    try:
        r = requests.get(url, timeout=30)
        if r.status_code == 200:
            with open(out_path, "wb") as f:
                f.write(r.content)
            print(f"  [IMG] {os.path.basename(out_path)}")
        else:
            print(f"  [IMG] {os.path.basename(out_path)} 下载失败 (HTTP {r.status_code})")
    except Exception as e:
        print(f"  [IMG] {os.path.basename(out_path)} 下载出错: {e}")


# ============================================================
# 文件操作辅助
# ============================================================


def list_files(folder, exts):
    """列出文件夹直接子级中指定后缀的文件 (已排序)"""
    out = []
    for f in sorted(os.listdir(folder)):
        fp = os.path.join(folder, f)
        if os.path.isfile(fp) and os.path.splitext(f)[1].lower() in exts:
            out.append(fp)
    return out


def safe_name(name: str) -> str:
    """移除文件名中的非法字符"""
    return re.sub(r'[<>:"/\\|?*]', "", name).rstrip(". ")


def find_matching_subs(video_path, all_subs):
    """找到与视频文件匹配的字幕文件"""
    base = os.path.splitext(os.path.basename(video_path))[0].lower()
    matched = []
    for sub in all_subs:
        sub_base = os.path.splitext(os.path.basename(sub))[0].lower()
        # 去掉语言后缀再比较
        sub_clean = re.sub(
            r"\.(chi|chs|cht|eng|zh-cn|zh-tw|zh|en|ja|jpn|简体|繁体|中文|英文)$",
            "", sub_base, flags=re.IGNORECASE,
        )
        if sub_clean == base or sub_base.startswith(base):
            matched.append(sub)
    return matched


def sub_lang_tag(sub_path):
    """从字幕文件名中提取语言标签后缀"""
    name = os.path.splitext(os.path.basename(sub_path))[0]
    if re.search(r"\.(chi|chs|zh-cn|zh|sc|简体|简中|中文)", name, re.I):
        return ".chi.zh-cn"
    if re.search(r"\.(cht|zh-tw|tc|繁体|繁中)", name, re.I):
        return ".zh-tw"
    if re.search(r"\.(eng|en|英文)", name, re.I):
        return ".eng"
    return ""


# ============================================================
# 交互辅助
# ============================================================


def confirm(prompt, default=True):
    hint = " [Y/n] " if default else " [y/N] "
    while True:
        ans = input(prompt + hint).strip().lower()
        if not ans:
            return default
        if ans in ("y", "yes", "是"):
            return True
        if ans in ("n", "no", "否"):
            return False


def choose(items, prompt="请选择"):
    for i, item in enumerate(items, 1):
        print(f"  {i}. {item}")
    print(f"  0. 重新搜索")
    while True:
        try:
            c = input(f"\n{prompt} [1-{len(items)}]: ").strip()
            if c == "0":
                return None
            idx = int(c) - 1
            if 0 <= idx < len(items):
                return idx
        except (ValueError, EOFError):
            pass
        print("  输入无效，请重试")


# ============================================================
# TMDB 搜索 & 选择
# ============================================================


def search_and_select(tmdb: TMDBClient, media_type: str, title: str, year):
    """搜索 TMDB，让用户从结果中选择，返回选中的条目 dict 或 None"""
    while True:
        print(f"\n正在搜索 TMDB: \"{title}\"" + (f" ({year})" if year else ""))
        try:
            if media_type == "movie":
                results = tmdb.search_movie(title, year)
            else:
                results = tmdb.search_tv(title, year)
        except Exception as e:
            print(f"搜索出错: {e}")
            return None

        if not results:
            print("  未找到匹配结果")
            kw = input("请输入新的搜索词 (直接回车退出): ").strip()
            if not kw:
                return None
            title = kw
            year = extract_year(kw)
            if year:
                title = clean_title(kw)
            continue

        top = results[:8]
        lines = []
        for r in top:
            if media_type == "movie":
                name = r.get("title", "")
                orig = r.get("original_title", "")
                date = r.get("release_date", "")
            else:
                name = r.get("name", "")
                orig = r.get("original_name", "")
                date = r.get("first_air_date", "")
            yr = date[:4] if date else "????"
            rating = r.get("vote_average", 0)
            line = name
            if orig and orig != name:
                line += f" ({orig})"
            line += f"  [{yr}]  评分:{rating}"
            lines.append(line)

        print("\n搜索结果:")
        idx = choose(lines)
        if idx is None:
            kw = input("请输入搜索词: ").strip()
            if not kw:
                return None
            title = kw
            year = extract_year(kw)
            if year:
                title = clean_title(kw)
            continue

        return top[idx]


# ============================================================
# 电影处理流程
# ============================================================


def process_movie(folder: str, tmdb: TMDBClient):
    folder = os.path.abspath(folder)
    folder_name = os.path.basename(folder)
    parent_dir = os.path.dirname(folder)

    print(f"\n{'=' * 60}")
    print(f"电影刮削: {folder_name}")
    print(f"{'=' * 60}")

    # --- 1. 解析 & 搜索 ---
    title = clean_title(folder_name)
    year = extract_year(folder_name)
    print(f"从文件夹名识别:  标题=\"{title}\"  年份={year or '未知'}")

    picked = search_and_select(tmdb, "movie", title, year)
    if not picked:
        return

    detail = tmdb.movie_detail(picked["id"])
    m_title = detail.get("title", "")
    m_orig = detail.get("original_title", "")
    m_year = (detail.get("release_date") or "")[:4]

    print(f"\n确认信息:")
    print(f"  标题:       {m_title}")
    print(f"  原始标题:   {m_orig}")
    print(f"  年份:       {m_year}")
    print(f"  评分:       {detail.get('vote_average', 'N/A')}")
    overview = (detail.get("overview") or "")[:100]
    print(f"  简介:       {overview}{'...' if len(detail.get('overview',''))>100 else ''}")

    if not confirm("\n确认使用此信息进行刮削?"):
        print("已取消")
        return

    # --- 2. 计算重命名方案 ---
    base_name = safe_name(f"{m_title} ({m_year})") if m_year else safe_name(m_title)
    new_folder = os.path.join(parent_dir, base_name)

    media_files = list_files(folder, VIDEO_EXTS)
    sub_files = list_files(folder, SUBTITLE_EXTS)

    if not media_files:
        print("\n未找到媒体文件!")
        return

    renames = []  # (类型, 旧文件名, 新文件名)

    if folder != new_folder:
        renames.append(("目录", folder_name, base_name))

    for i, fp in enumerate(media_files):
        ext = os.path.splitext(fp)[1]
        old = os.path.basename(fp)
        if len(media_files) > 1:
            new = f"{base_name} - Part{i + 1}{ext}"
        else:
            new = f"{base_name}{ext}"
        if old != new:
            renames.append(("视频", old, new))

        for sub in find_matching_subs(fp, sub_files):
            sub_ext = os.path.splitext(sub)[1]
            lang = sub_lang_tag(sub)
            sub_old = os.path.basename(sub)
            if len(media_files) > 1:
                sub_new = f"{base_name} - Part{i + 1}{lang}{sub_ext}"
            else:
                sub_new = f"{base_name}{lang}{sub_ext}"
            if sub_old != sub_new:
                renames.append(("字幕", sub_old, sub_new))

    # --- 3. 展示方案 ---
    print(f"\n--- 重命名方案 ---")
    if not renames:
        print("  (无需重命名)")
    for kind, old, new in renames:
        print(f"  [{kind}]  {old}")
        print(f"        -> {new}")

    print(f"\n--- 将生成的刮削文件 ---")
    print(f"  {base_name}.nfo")
    print(f"  poster.jpg")
    print(f"  fanart.jpg")

    if not confirm("\n执行以上操作?"):
        print("已取消")
        return

    # --- 4. 执行重命名 ---
    # 先重命名文件夹内的文件
    for kind, old, new in renames:
        if kind != "目录":
            src = os.path.join(folder, old)
            dst = os.path.join(folder, new)
            if os.path.exists(src) and not os.path.exists(dst):
                os.rename(src, dst)

    # 再重命名文件夹
    if folder != new_folder:
        if os.path.exists(new_folder):
            print(f"  警告: 目标文件夹已存在 {new_folder}，将直接使用")
        else:
            os.rename(folder, new_folder)
    folder = new_folder

    print("  重命名完成")

    # --- 5. 生成 NFO ---
    print(f"\n--- 生成元数据 ---")
    gen_movie_nfo(detail, os.path.join(folder, f"{base_name}.nfo"))

    # --- 6. 下载图片 ---
    download_image(tmdb.img(detail.get("poster_path")),
                   os.path.join(folder, "poster.jpg"))
    download_image(tmdb.img(detail.get("backdrop_path")),
                   os.path.join(folder, "fanart.jpg"))

    print(f"\n电影刮削完成: {base_name}")


# ============================================================
# 电视剧处理流程
# ============================================================


def process_tv(folder: str, tmdb: TMDBClient, season_num=None):
    folder = os.path.abspath(folder)
    folder_name = os.path.basename(folder)
    parent_dir = os.path.dirname(folder)

    print(f"\n{'=' * 60}")
    print(f"电视剧刮削: {folder_name}")
    print(f"{'=' * 60}")

    # --- 1. 解析 & 搜索 ---
    title = clean_title(folder_name)
    year = extract_year(folder_name)
    print(f"从文件夹名识别:  标题=\"{title}\"  年份={year or '未知'}")

    picked = search_and_select(tmdb, "tv", title, year)
    if not picked:
        return

    detail = tmdb.tv_detail(picked["id"])
    tv_title = detail.get("name", "")
    tv_orig = detail.get("original_name", "")
    tv_year = (detail.get("first_air_date") or "")[:4]

    print(f"\n确认信息:")
    print(f"  标题:       {tv_title}")
    print(f"  原始标题:   {tv_orig}")
    print(f"  首播年份:   {tv_year}")
    print(f"  评分:       {detail.get('vote_average', 'N/A')}")
    print(f"  总季数:     {detail.get('number_of_seasons', 'N/A')}")
    overview = (detail.get("overview") or "")[:100]
    print(f"  简介:       {overview}{'...' if len(detail.get('overview',''))>100 else ''}")

    if not confirm("\n确认使用此信息?"):
        print("已取消")
        return

    # --- 2. 确定季号 ---
    if season_num is None:
        # 从文件夹名解析
        m = re.search(r"[Ss](\d{1,2})", folder_name)
        if m:
            season_num = int(m.group(1))
        else:
            # 从文件名探测
            media_files = list_files(folder, VIDEO_EXTS)
            detected = set()
            for f in media_files:
                s, _ = parse_episode(os.path.basename(f))
                if s is not None:
                    detected.add(s)
            if len(detected) == 1:
                season_num = detected.pop()
            else:
                try:
                    season_num = int(input(f"请输入季号 [默认 1]: ").strip() or "1")
                except ValueError:
                    season_num = 1

    print(f"  季号: S{season_num:02d}")

    # 获取季详情
    try:
        season_detail = tmdb.tv_season(picked["id"], season_num)
    except Exception:
        print(f"  警告: 无法获取第 {season_num} 季详情，集级别 NFO 将不可用")
        season_detail = {}

    ep_map = {
        ep["episode_number"]: ep for ep in (season_detail.get("episodes") or [])
    }

    # --- 3. 扫描文件 & 解析集号 ---
    media_files = list_files(folder, VIDEO_EXTS)
    sub_files = list_files(folder, SUBTITLE_EXTS)

    if not media_files:
        print("\n未找到媒体文件!")
        return

    episodes = []       # (filepath, season, episode)
    unrecognized = []
    for fp in media_files:
        s, ep = parse_episode(os.path.basename(fp))
        if ep is not None:
            episodes.append((fp, s if s is not None else season_num, ep))
        else:
            unrecognized.append(fp)

    if unrecognized:
        print(f"\n以下文件无法识别集号:")
        for fp in unrecognized:
            print(f"  - {os.path.basename(fp)}")
        if not confirm("跳过这些文件并继续?"):
            print("已取消")
            return

    episodes.sort(key=lambda x: (x[1], x[2]))

    # --- 4. 计算重命名方案 ---
    show_name = safe_name(f"{tv_title} ({tv_year})") if tv_year else safe_name(tv_title)
    show_root = os.path.join(parent_dir, show_name)

    # renames: (类型, 源绝对路径, 相对于 show_root 的目标路径, 新基名)
    renames = []
    for fp, sn, ep in episodes:
        ext = os.path.splitext(fp)[1]
        season_dir = f"Season {sn:02d}"
        new_base = safe_name(f"{tv_title} - S{sn:02d}E{ep:02d}")
        new_rel = os.path.join(season_dir, f"{new_base}{ext}")
        renames.append(("视频", fp, new_rel, new_base))

        for sub in find_matching_subs(fp, sub_files):
            sub_ext = os.path.splitext(sub)[1]
            lang = sub_lang_tag(sub)
            sub_rel = os.path.join(season_dir, f"{new_base}{lang}{sub_ext}")
            renames.append(("字幕", sub, sub_rel, None))

    # --- 5. 展示方案 ---
    print(f"\n--- 重命名方案 ---")
    print(f"  剧集根目录: {show_name}/")
    cur_season = None
    for kind, src, rel, _ in renames:
        sd = os.path.dirname(rel)
        if sd != cur_season:
            cur_season = sd
            print(f"    {sd}/")
        old_name = os.path.basename(src)
        new_name = os.path.basename(rel)
        print(f"      [{kind}]  {old_name}")
        print(f"            -> {new_name}")

    print(f"\n--- 将生成的刮削文件 ---")
    print(f"  {show_name}/tvshow.nfo")
    print(f"  {show_name}/poster.jpg")
    print(f"  {show_name}/fanart.jpg")
    seen_seasons = set()
    for _, _, rel, base in renames:
        sd = os.path.dirname(rel)
        if sd not in seen_seasons:
            seen_seasons.add(sd)
            print(f"  {show_name}/{sd}/season.nfo")
        if base:
            print(f"  {show_name}/{sd}/{base}.nfo")

    if not confirm("\n执行以上操作?"):
        print("已取消")
        return

    # --- 6. 执行移动 ---
    # 创建目录
    if not os.path.exists(show_root):
        os.makedirs(show_root)

    for kind, src, rel, _ in renames:
        dst = os.path.join(show_root, rel)
        dst_dir = os.path.dirname(dst)
        if not os.path.exists(dst_dir):
            os.makedirs(dst_dir)
        if os.path.exists(src) and not os.path.exists(dst):
            os.rename(src, dst)

    # 清理空的原始文件夹
    if os.path.abspath(folder) != os.path.abspath(show_root):
        try:
            remaining = [f for f in os.listdir(folder) if not f.startswith(".")]
            if not remaining:
                os.rmdir(folder)
                print(f"  已清理空目录: {folder_name}")
        except OSError:
            pass

    print("  重命名完成")

    # --- 7. 生成 NFO & 下载图片 ---
    print(f"\n--- 生成元数据 ---")

    # tvshow.nfo (如果不存在才生成)
    tvshow_nfo = os.path.join(show_root, "tvshow.nfo")
    if not os.path.exists(tvshow_nfo):
        gen_tvshow_nfo(detail, tvshow_nfo)
    else:
        print(f"  [NFO] tvshow.nfo (已存在，跳过)")

    # 剧集根目录图片
    poster_dst = os.path.join(show_root, "poster.jpg")
    download_image(tmdb.img(detail.get("poster_path")), poster_dst)

    fanart_dst = os.path.join(show_root, "fanart.jpg")
    download_image(tmdb.img(detail.get("backdrop_path")), fanart_dst)

    # 各季
    season_dirs = set()
    for _, _, rel, _ in renames:
        season_dirs.add(os.path.dirname(rel))

    for sd in sorted(season_dirs):
        sn_match = re.search(r"Season (\d+)", sd)
        if not sn_match:
            continue
        sn = int(sn_match.group(1))
        sd_abs = os.path.join(show_root, sd)

        # season.nfo
        season_nfo = os.path.join(sd_abs, "season.nfo")
        if not os.path.exists(season_nfo) and season_detail:
            gen_season_nfo(season_detail, sn, season_nfo)

        # season poster
        sp = (season_detail.get("poster_path") if season_detail else None)
        if sp:
            download_image(
                tmdb.img(sp),
                os.path.join(show_root, f"season{sn:02d}-poster.jpg"),
            )

    # 集 NFO
    for kind, _, rel, base in renames:
        if kind != "视频" or not base:
            continue
        m = re.search(r"S(\d+)E(\d+)", base)
        if not m:
            continue
        sn = int(m.group(1))
        en = int(m.group(2))
        ep_info = ep_map.get(en)
        if ep_info:
            nfo_path = os.path.join(show_root, os.path.dirname(rel), f"{base}.nfo")
            if not os.path.exists(nfo_path):
                gen_episode_nfo(ep_info, sn, en, nfo_path)

    print(f"\n电视剧刮削完成: {show_name}")


# ============================================================
# 入口
# ============================================================


def main():
    parser = argparse.ArgumentParser(
        description="独立媒体刮削工具 - 识别影视剧、重命名文件、生成 NFO 和封面",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python media_scraper.py ./Movie.2024.1080p --type movie
  python media_scraper.py ./TV.Show.S01 --type tv --season 1
  TMDB_API_KEY=your_key python media_scraper.py ./folder --type movie

NFO / 图片生成规则 (兼容 Emby / Jellyfin / Plex):
  电影:  {标题} ({年份}).nfo, poster.jpg, fanart.jpg
  电视剧: tvshow.nfo, poster.jpg, fanart.jpg,
          Season XX/season.nfo, seasonXX-poster.jpg,
          Season XX/{标题} - S01E01.nfo (每集)
        """,
    )
    parser.add_argument("folder", help="媒体文件夹路径")
    parser.add_argument(
        "--type", "-t", required=True, choices=["movie", "tv"],
        help="媒体类型: movie(电影) 或 tv(电视剧)",
    )
    parser.add_argument(
        "--season", "-s", type=int, default=None,
        help="季号 (仅电视剧, 默认自动检测或询问)",
    )
    parser.add_argument(
        "--api-key", "-k", default=None,
        help="TMDB API Key (也可设置环境变量 TMDB_API_KEY)",
    )
    parser.add_argument(
        "--lang", "-l", default="zh-CN",
        help="TMDB 查询语言 (默认: zh-CN)",
    )

    args = parser.parse_args()

    # 检查文件夹
    if not os.path.isdir(args.folder):
        print(f"错误: 文件夹不存在: {args.folder}")
        sys.exit(1)

    # 获取 API Key
    api_key = args.api_key or os.environ.get("TMDB_API_KEY")
    if not api_key:
        print("错误: 未设置 TMDB API Key")
        print("  方式 1: export TMDB_API_KEY=your_key")
        print("  方式 2: python media_scraper.py ... --api-key your_key")
        print()
        print("  申请地址: https://www.themoviedb.org/settings/api")
        sys.exit(1)

    # 初始化客户端并测试连通性
    tmdb = TMDBClient(api_key, language=args.lang)
    try:
        tmdb._get("/configuration")
        print("TMDB API 连接成功")
    except Exception as e:
        print(f"错误: TMDB API 连接失败: {e}")
        sys.exit(1)

    # 执行
    if args.type == "movie":
        process_movie(args.folder, tmdb)
    else:
        process_tv(args.folder, tmdb, args.season)


if __name__ == "__main__":
    main()
