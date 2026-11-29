"""每日投递主编排（纯 stdlib，可靠·确定·便宜）。

流程：选曲 → iTunes 补封面/试听 → 写不可变 issue 快照(data/issues/YYYY-MM-DD.json)
→ 从所有快照全量重建 site/archive/*.html + 最新一期 site/index.html → 更新 history 去重索引
→ 写 data/latest.json（供部署成功后的通知步骤用）。
微信推送在 CI 里由部署成功后的 notify_after_deploy.py 负责（本脚本 --push 仅供本地）。

用法：
  python3 scripts/build_daily.py                 # 北京日期，出网页
  python3 scripts/build_daily.py --date 2026-07-28
  python3 scripts/build_daily.py --force-rebuild  # 重新生成当期快照（否则当天幂等复用）
  python3 scripts/build_daily.py --no-itunes      # 离线：跳过 iTunes
  python3 scripts/build_daily.py --render-only    # 只从现存数据离线重建页面，不生成日报或通知
  python3 scripts/build_daily.py --push --url <PAGES_URL>   # 本地顺带发微信
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import unicodedata
import urllib.parse
from pathlib import Path

import itunes
import netease
import picker as selector
import push_wechat
import render_grid
import render_landing
import render_random
import render_classic_grid
import render_classic_landing
import render_classic_random
import shutil

RENDERERS = {"grid": render_grid}

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SITE = ROOT / "site"
ISSUES = DATA / "issues"


def _beijing_today() -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).strftime("%Y-%m-%d")


def _load_json(p: Path, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def enrich(tracks: list[dict], use_itunes: bool) -> tuple[list[dict], list[str]]:
    """给每首补 _cover/_preview/_apple。返回 (tracks, iTunes未命中列表)。"""
    misses: list[str] = []
    cache = itunes.load_cache() if use_itunes else {}
    media = _load_json(MEDIA, {}) if not use_itunes else {}
    for t in tracks:
        if t.get("selection_status") == "discovery_not_curated":
            # 已从 discovery.json 的严格验证投影得到精确媒体，不能用模糊查询覆盖。
            continue
        stored = media.get(t["id"], {})
        if stored:
            t["_cover"], t["_preview"], t["_apple"] = stored.get("c", ""), stored.get("p", ""), stored.get("a", "")
            continue
        info = itunes.lookup(t["artist"], t["title"], cache) if use_itunes else {"found": False}
        # 判据是 status ∈ ACCEPT，不是 found —— lookup 在拿不到 exact/acceptable 时
        # 会退回 best_nonexact（version_mismatch / artist_mismatch）并且 found 仍为真。
        # 用 found 采纳等于把别人的歌挂上封面和试听：实测缓存 1297 条里有 44 条
        # 命中这种情况，含 bigthief|paul 这类 artist_mismatch。
        # media_check.py 早就用对了判据，这里是同一个 bug 的漏网处（2026-08-04 审计）。
        if info.get("found") and info.get("status") in itunes.ACCEPT:
            t["_cover"], t["_preview"], t["_apple"] = info["artwork"], info["preview"], info["apple_url"]
        else:
            t["_cover"], t["_preview"], t["_apple"] = t.get("cover_url", ""), "", ""
            misses.append(f"{t['title']} — {t['artist']}")
    if use_itunes:
        itunes.save_cache(cache)
    return tracks, misses


def _write_snapshot(date: str, issue_no: int, theme: str, picks: list[dict],
                    title: str, nc_text: str, selection_policy: str = "legacy",
                    superseded_tracks=()) -> dict:
    snap = {
        "issue_no": issue_no, "date": date,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "theme": theme, "playlist_title": title, "netease_text": nc_text, "tracks": picks,
        "selection_policy": selection_policy,
        **({"superseded_tracks": list(superseded_tracks)} if superseded_tracks else {}),
    }
    ISSUES.mkdir(parents=True, exist_ok=True)
    (ISSUES / f"{date}.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap


def _recent_titles(before: str = "", extra: dict[str, str] | None = None, k: int = 6) -> list[str]:
    """近 k 期已用过的歌单名（去掉尾部日期括号），用于避开重名。
    before 非空时只看该日期之前的期；extra 是还没落盘的 {date: title}（backfill 累积用）。"""
    got: list[tuple[str, str]] = []
    for pth in ISSUES.glob("*.json"):
        if before and pth.stem >= before:
            continue
        try:
            got.append((pth.stem, json.loads(pth.read_text(encoding="utf-8")).get("playlist_title", "")))
        except Exception:
            pass
    for d, t in (extra or {}).items():
        if not before or d < before:
            got.append((d, t))
    out = []
    for _d, t in sorted(got)[-k:]:
        base = re.sub(r"（[^）]*）\s*$", "", t)
        if base:
            out.append(base)
    return out


def _backfill_snapshots(history: dict, pool: list[dict], skip_date: str = "",
                        use_itunes: bool = True) -> None:
    """给还没有快照的历史日期补一份，避免历史 archive 丢失。
    也补 iTunes 封面/试听（多数走缓存），否则补出来的 archive 页会没有封面和试听。
    跳过 skip_date（当前正在正常构建的日期，由主流程新鲜生成）。"""
    by_id = {t["id"]: t for t in _random_catalog_items(pool)}
    ISSUES.mkdir(parents=True, exist_ok=True)
    made: dict[str, str] = {}                     # 本轮已补的 {date: title}，链式累积避免互相撞名
    for i, date in enumerate(sorted(history), 1):
        if date == skip_date or (ISSUES / f"{date}.json").exists():
            continue
        picks = [dict(by_id[i2]) for i2 in history[date] if i2 in by_id]
        if not picks:
            continue
        picks, _ = enrich(picks, use_itunes=use_itunes)   # 补封面/试听，别产出空封面快照
        title = netease.playlist_title(picks, date,
                                       recent_titles=_recent_titles(before=date, extra=made))
        made[date] = title
        _write_snapshot(date, i, "grid", picks, title, netease.build_text(picks, title))


def _n_eligible() -> int:
    """随机页可听曲目数（精选 + 待精选，落地页沿用同一口径）。"""
    pool = _load_json(DATA / "pool.json", [])
    return len(_random_catalog_items([t for t in pool if selector.is_eligible(t)[0]]))


def _artist_ctx(pool: list[dict]) -> dict[str, dict]:
    """每位艺人的浮层上下文：bio（来自 data/artists.json）+ 年代跨度 + 本站收录曲目。

    bio 缺失不影响其它字段——artists.json 是逐步补齐的，缺的那位浮层就只少一段。
    """
    import collections
    bios = {a["artist"]: a.get("bio", "")
            for a in _load_json(DATA / "artists.json", [])}
    by: dict[str, list[dict]] = collections.defaultdict(list)
    for t in pool:
        by[t.get("artist", "")].append(t)
    out: dict[str, dict] = {}
    for a, ts in by.items():
        yrs = sorted(str(t.get("year", "")) for t in ts if t.get("year"))
        out[a] = {
            "bio": bios.get(a, ""),
            "years": (yrs[0] if yrs[0] == yrs[-1] else f"{yrs[0]}–{yrs[-1]}") if yrs else "",
            "inpool": [t.get("title", "") for t in ts][:8],
        }
    return out


def _rebuild_site(target=None, grid=None, landing=None) -> None:
    """清空 archive，从所有 issue 快照全量重建 archive/*.html 与最新一期 index.html。"""
    classic = target is not None
    target = target or SITE
    grid = grid or render_grid
    landing = landing or render_landing
    arch = target / "archive"
    if arch.exists():
        for f in arch.glob("*.html"):
            f.unlink()
    arch.mkdir(parents=True, exist_ok=True)
    snaps = sorted((json.loads(p.read_text(encoding="utf-8")) for p in ISSUES.glob("*.json")),
                   key=lambda s: s["date"])
    # 浮层的艺人上下文按全池算（不只当期），这样「本站收录」能列出该艺人的全部曲目
    grid.ARTIST_CTX = _artist_ctx(_random_catalog_items(_load_json(DATA / "pool.json", [])))
    # snaps 已按 date 升序 —— 相邻两项就是上一期 / 下一期
    for i, s in enumerate(snaps):
        r = grid
        html = r.build_html(
            s["date"], s["tracks"], s["issue_no"], s["netease_text"],
            archive_href="index.html", random_href="../random.html",
            prev_date=snaps[i - 1]["date"] if i > 0 else "",
            next_date=snaps[i + 1]["date"] if i + 1 < len(snaps) else "")
        if classic:
            html = _classic_link(html, "../../archive/" + s['date'] + ".html")
        (arch / f"{s['date']}.html").write_text(html, encoding="utf-8")
    if snaps:
        idx = grid.build_archive_index([
            {"date": s2["date"], "issue_no": s2["issue_no"],
             "playlist_title": s2.get("playlist_title", ""), "n": len(s2["tracks"])}
            for s2 in reversed(snaps)])
        (arch / "index.html").write_text(_classic_link(idx, "../../archive/index.html") if classic else idx, encoding="utf-8")
        latest = snaps[-1]
        r = grid
        # 日报本体在 daily.html；index.html 让给开机自检落地页（站点入口）
        (target / "daily.html").write_text(
            r.build_html(latest["date"], latest["tracks"], latest["issue_no"],
                         latest["netease_text"],
                         # 首页永远是最新一期：没有「下一期」，「上一期」进 archive/
                         prev_date=snaps[-2]["date"] if len(snaps) > 1 else ""),
            encoding="utf-8")
        (target / "index.html").write_text(
            landing.build_html(
                n_issues=len(snaps), n_tracks=_n_eligible(),
                latest_date=latest["date"]),
            encoding="utf-8")
        if classic:
            for name in ("daily.html", "index.html"):
                p = target / name
                p.write_text(_classic_link(p.read_text(encoding="utf-8"), "../" + name), encoding="utf-8")
    if not classic:
        _rebuild_site(SITE / "legacy", render_classic_grid, render_classic_landing)
        for asset in SITE.glob("icon-*.png"):
            shutil.copy2(asset, SITE / "legacy" / asset.name)
        manifest = SITE / "manifest.webmanifest"
        if manifest.exists():
            shutil.copy2(manifest, SITE / "legacy" / manifest.name)


def _classic_link(page: str, href: str) -> str:
    """旧外观与新版读取同一份日报；切换入口避开播放器。"""
    link = ('<a href="' + href + '" style="position:fixed;right:12px;top:calc(72px + env(safe-area-inset-top,0px));'
            'z-index:1100;padding:10px 12px;background:#0f0e12;color:#fff;font:12px monospace;border:1px solid #ccc">'
            '旧版外观 · 返回新版 ↗</a>')
    if '新发现 · 待精选' in page:
        page = page.replace('<h1 class="lc">今日精选</h1>', '<h1 class="lc">今日日报</h1>').replace('<b>70–120</b>', '<b>待核实</b>')
    return page.replace('</body>', link + '</body>')


MEDIA = DATA / "pool_media.json"          # id -> {c,p,a} 封面/试听/Apple 链接，增量累积
_MEDIA_BUDGET = 60                        # 单次最多现查多少首（CI 时长可控；其余下次继续）


def _discovery_work_key(track: dict) -> tuple[str, str]:
    """日报与随机库共用作品身份，避免两套去重规则漂移。"""
    return selector.work_key(track)


def _random_catalog_items(items: list[dict]) -> list[dict]:
    """投影已验真但待精选的独立曲库；保持与听审精选池分离。

    不沿用种子曲的听感、心情或 BPM。状态说明用旧页面现有文字位展示，
    日报可将这些曲目明确作为新发现推荐，不能冒充完成听审的精选。
    """
    out = list(items)
    discovery_path = DATA / "discovery.json"
    if not discovery_path.exists():
        return out
    payload = _load_json(discovery_path, {})
    if not isinstance(payload, dict) or payload.get("schema") != 1 or payload.get("status") != "discovery_not_curated" or not isinstance(payload.get("tracks"), list):
        raise ValueError("discovery.json 必须为保留待精选状态的 schema 1 曲目对象")
    discovery = payload["tracks"]
    # 正式池优先，即使同一作品提升入库时换了上架 ID 或暂不符合随机筛选。
    curated = _load_json(DATA / "pool.json", [])
    existing = list(items) + curated
    seen_ids = {str(t.get("id") or "") for t in existing}
    seen_apple = {str(t.get("apple_track_id") or "") for t in existing}
    seen_apple.update(i[6:] for i in seen_ids if i.startswith("apple:"))
    seen_works = {_discovery_work_key(t) for t in existing}
    for track in discovery:
        if not isinstance(track, dict):
            raise ValueError("discovery.json 曲目必须为对象")
        if track.get("status") != "listening_and_editorial_review_required":
            raise ValueError("discovery.json 曲目必须保留待精选状态")
        apple_id = str(track.get("apple_track_id") or "")
        tid = str(track.get("review_id") or "")
        if not apple_id.isdigit() or tid != "apple:" + apple_id:
            raise ValueError("discovery.json 曲目 ID 与 Apple ID 不一致")
        work = _discovery_work_key(track)
        if tid in seen_ids or apple_id in seen_apple or work in seen_works:
            continue
        for field in ("title", "artist", "album"):
            value = track.get(field)
            # 旧随机页直接拼接 HTML：新数据必须是纯文本，不能携带标记。
            if not isinstance(value, str) or not value.strip() or any(c in value for c in "<>") or any(unicodedata.category(c) in {"Cc", "Cf"} for c in value):
                raise ValueError(f"discovery.json {field} 必须为非空纯文本")
        year = track.get("apple_edition_year")
        if not isinstance(year, str) or not re.fullmatch(r"\d{4}", year):
            raise ValueError("discovery.json 缺少 Apple 发行版本年份")
        media = {}
        hosts = {"preview_url": {"audio-ssl.itunes.apple.com"}, "apple_url": {"music.apple.com"},
                 "artwork_url": {f"is{i}-ssl.mzstatic.com" for i in range(1, 6)}}
        for field, allowed in hosts.items():
            value = str(track.get(field) or "")
            parsed = urllib.parse.urlsplit(value)
            if parsed.scheme != "https" or parsed.hostname not in allowed or parsed.username or parsed.password or any(c.isspace() or c in '<>"' for c in value):
                raise ValueError(f"discovery.json {field} 必须为 Apple HTTPS 媒体链接")
            media[field] = value
        genre = track.get("apple_genre", "")
        if not isinstance(genre, str) or any(c in genre for c in '<>"') or any(unicodedata.category(c) in {"Cc", "Cf"} for c in genre):
            raise ValueError("discovery.json 流派必须为纯文本")
        genre = genre.lower()
        out.append({
            "id": tid, "title": track["title"], "artist": track["artist"],
            "selection_status": "discovery_not_curated",
            "album": track["album"], "year": year, "genres": [genre] if genre else [],
            "artist_oneliner": "新发现 · 待精选",
            "source": "Apple Music", "source_url": media["apple_url"],
            "why": f"曲目资料已核对；{year} 年为 Apple 当前发行版本年份，原始发行年与逐曲听感仍待核实。",
            "_cover": media["artwork_url"], "_preview": media["preview_url"], "_apple": media["apple_url"],
        })
        seen_ids.add(tid)
        seen_apple.add(apple_id)
        seen_works.add(work)
    return out


def write_random_assets(items: list[dict]) -> int:
    """写随机页的三件产物：pool.min.json / artists.min.json / random.html。

    **抽成函数是因为已经漂移过两次**：import-bios.yml 里内联复制了这一段，
    2026-08-03 漏了 artists.min.json（导入简介后随机页浮层看不到新简介，
    要等次日 daily 才自愈），2026-08-04 审计又发现它仍然漏着。
    补一行只会抄成第三份，下次这里增写第四个文件时会以同样方式再漏。
    workflow 与 build_daily 都调这个函数 —— 一处增写，两边同时生效。

    入参 items 必须已经补好媒体字段（_cover/_preview/_apple）；
    iTunes 查询留在调用侧，别把网络调用带进 workflow 链路。
    """
    items = _random_catalog_items(items)
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "pool.min.json").write_text(
        render_random.build_pool_json(items), encoding="utf-8")
    # 艺人上下文侧表：随机页浮层的 bio / 年代 / 本站收录都从这里取。
    # 日报是把 ARTIST_CTX 内联进 HTML，随机页数据是异步加载的，所以单独出一份。
    bios = {a["artist"]: a.get("bio", "")
            for a in _load_json(DATA / "artists.json", [])}
    (SITE / "artists.min.json").write_text(
        render_random.build_artist_json(items, bios), encoding="utf-8")
    (SITE / "random.html").write_text(
        render_random.build_html(len(items)), encoding="utf-8")
    legacy = SITE / "legacy"
    legacy.mkdir(parents=True, exist_ok=True)
    for name in ("pool.min.json", "artists.min.json"):
        shutil.copy2(SITE / name, legacy / name)
    (legacy / "random.html").write_text(
        _classic_link(render_classic_random.build_html(len(items)), "../random.html"), encoding="utf-8")
    return len(items)


def _build_random(pool: list[dict], use_itunes: bool) -> int:
    """生成随机页 + 精简池 JSON。媒体字段增量补：只查还没有的，单次上限 _MEDIA_BUDGET 首。"""
    media = _load_json(MEDIA, {})
    items = [dict(t) for t in pool if selector.is_eligible(t)[0]]
    todo = [t for t in items if t["id"] not in media]
    if use_itunes and todo:
        cache = itunes.load_cache()
        for t in todo[:_MEDIA_BUDGET]:
            info = itunes.lookup(t["artist"], t["title"], cache)
            media[t["id"]] = ({"c": info["artwork"], "p": info["preview"], "a": info["apple_url"]}
                              if info.get("found") and info.get("status") in itunes.ACCEPT
                              else {"c": "", "p": "", "a": ""})   # 判据同 enrich()：ACCEPT 才采纳
        itunes.save_cache(cache)
        MEDIA.write_text(json.dumps(media, ensure_ascii=False), encoding="utf-8")
        print(f"🎧 媒体增量补 {min(len(todo), _MEDIA_BUDGET)} 首（剩 {max(0, len(todo) - _MEDIA_BUDGET)} 首下次继续）")
    for t in items:
        m = media.get(t["id"], {})
        t["_cover"], t["_preview"], t["_apple"] = m.get("c", ""), m.get("p", ""), m.get("a", "")
    return write_random_assets(items)


def _low_pool_warn(pool: list[dict], history: dict, n: int) -> str | None:
    candidates = selector.daily_candidates(pool, _random_catalog_items([]))
    unsent = len({selector.work_key(t) for t in selector.unsent_tracks(candidates, history, _historical_tracks())})
    return (f"⚠️ 还剩 {unsent} 首从未推荐的作品（不足 7 期），请补库；不会回填旧歌。" if unsent < n * 7 else None)


def _historical_tracks() -> list[dict]:
    return [t for p in sorted(ISSUES.glob("*.json"))
            for field in ("tracks", "superseded_tracks") for t in _load_json(p, {}).get(field, [])]


def _complete_history(history: dict) -> dict:
    """缺失/落后的 history 不能让旧歌重新入选；快照也是已发证据。"""
    combined = {d: list(ids) for d, ids in history.items()}
    for p in sorted(ISSUES.glob("*.json")):
        snap = _load_json(p, {})
        date = snap["date"]
        tracks = snap["tracks"] + snap.get("superseded_tracks", [])
        combined[date] = list(dict.fromkeys(combined.get(date, []) + [t["id"] for t in tracks]))
    return combined


def _render_only() -> int:
    """复用正式页面生成链，只写 site/；不补快照、不选曲、不联网或通知。"""
    pool = _load_json(DATA / "pool.json", [])
    if not pool:
        raise SystemExit("pool.json 为空，无法从现存曲库重建页面")
    snapshots = list(ISSUES.glob("*.json"))
    if not snapshots:
        raise SystemExit("没有现存日报快照；--render-only 不会创建新日报")
    _rebuild_site()
    # 这里只使用 pool_media.json 和 discovery.json 中已经核实的媒体。
    # --no-itunes 的普通主流程仍会挑歌、写 latest；不能拿它代替早返回。
    n_random = _build_random(pool, use_itunes=False)
    print(f"📄 离线重建完成：site/ 主页、日报、{len(snapshots)} 期归档、随机页 {n_random} 首；data/ 未写入")
    return n_random


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=_beijing_today())
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--theme", choices=list(RENDERERS), default="grid")
    ap.add_argument("--force-rebuild", action="store_true", help="重生成当期快照（否则当天幂等复用）")
    ap.add_argument("--no-itunes", action="store_true")
    ap.add_argument("--render-only", action="store_true", help="只从全部现存快照离线重建 site/，不选曲、不写 data/、不通知")
    ap.add_argument("--push", action="store_true", help="本地顺带发微信（CI 用 notify_after_deploy）")
    ap.add_argument("--url", default="")
    ap.add_argument("--report-exhausted", action="store_true", help="候选用完时以状态码 3 退出，供日报工作流识别")
    args = ap.parse_args()

    if args.render_only:
        if args.push or args.force_rebuild:
            ap.error("--render-only 不能与 --push 或 --force-rebuild 一起使用")
        _render_only()
        return

    pool = _load_json(DATA / "pool.json", [])
    history = _complete_history(_load_json(DATA / "history.json", {}))
    previous_latest = _load_json(DATA / "latest.json", {})
    if not pool:
        raise SystemExit("pool.json 为空，先建候选池")

    snap_path = ISSUES / f"{args.date}.json"

    if snap_path.exists() and not args.force_rebuild:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        print(f"↻ 复用当期快照 第 {snap['issue_no']} 期 · {args.date} · {len(snap['tracks'])} 首（幂等）")
        fresh = False
    else:
        fresh = True
        previous_snap = _load_json(snap_path, {})
        superseded = previous_snap.get("tracks", []) + previous_snap.get("superseded_tracks", [])
        discoveries = _random_catalog_items([])
        picks = selector.select_daily(pool, history, args.date, n=args.n,
                                      discoveries=discoveries, history_tracks=_historical_tracks())
        if not picks:
            if args.report_exhausted:
                print("从未推荐的作品已耗尽：本次跳过，不回填旧歌。")
                raise SystemExit(3)  # daily.yml: 正常停刊，不部署、不通知
            raise SystemExit("❌ 从未推荐的作品已耗尽：停止生成，不回填旧歌；请补充新曲库。")
        if len(picks) < args.n:
            print(f"⚠️ 本期仅有 {len(picks)} 首符合条件的新作品，按实际数量发布，不凑旧歌。")
        picks = [dict(t) for t in picks]
        picks, misses = enrich(picks, use_itunes=not args.no_itunes)
        _backfill_snapshots(history, pool, skip_date=args.date, use_itunes=not args.no_itunes)
        existing = sorted(p.stem for p in ISSUES.glob("*.json"))
        # 守卫：往【已有期号区间内部】补一期会编出错号。
        # 新日期一律拿「现有期数+1」，不管时间上排第几；而 _backfill_snapshots
        # 用 enumerate(sorted(history),1) 按时间序编 —— 两套规则不一致。
        # 实测 --date 2026-07-25 得「第 9 期」，archive 里它排在最末却标 009，
        # 而它前面的 2026-07-28 是 001。
        #
        # 触发条件是 args.date 不在 existing 里【且】小于 max(existing)：
        # 当前 8 期日期连续，所以此刻只有 < 首期才会撞；但一旦漏跑形成空档
        # （如 08-04、08-06 已有而补 08-05），中间那天就是触发点 —— 这才是
        # 运维里真会遇到的形态。
        #
        # 不自动重编号：既有快照永不重编（_backfill_snapshots 对已有的 continue、
        # refresh_snapshot_copy 也明确不动 issue_no），只改新期算法必然撞号 ——
        # 实测「sorted(existing+[date]).index()+1」会把「顺序错」换成「编号重复」。
        # 所以这里只拦住，让人显式处理。
        if existing and args.date not in existing and args.date < max(existing):
            raise SystemExit(
                f"❌ 拒绝生成：{args.date} 落在已有期号区间内部"
                f"（现有 {existing[0]} … {existing[-1]}，共 {len(existing)} 期）。\n"
                f"   直接生成会编成第 {len(existing) + 1} 期，与日期顺序矛盾；\n"
                f"   而既有快照不会重编号，自动按时间序编又会与已有期号撞车。\n"
                f"   需要人工处理：先决定这一期占哪个号，再把该号及其后所有快照的\n"
                f"   issue_no 一起重排（data/issues/*.json 的 issue_no 字段），\n"
                f"   然后跑 _rebuild_site() 重建。没有现成命令能替你做这件事。")
        issue_no = existing.index(args.date) + 1 if args.date in existing else len(existing) + 1
        title = (f"今天第一次推荐的 {len(picks)} 首（{args.date[5:].replace('-', '.')}）"
                 if any(t.get("selection_status") == "discovery_not_curated" for t in picks)
                 else netease.playlist_title(picks, args.date, recent_titles=_recent_titles(before=args.date)))
        snap = _write_snapshot(args.date, issue_no, args.theme, picks, title,
                               netease.build_text(picks, title), selection_policy="never_repeat_v1",
                               superseded_tracks=superseded)
        history[args.date] = [t["id"] for t in picks]
        (DATA / "history.json").write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✅ 第 {issue_no} 期 · {args.date} · {len(picks)} 首")
        for i, t in enumerate(picks, 1):
            print(f"  {i:2d}. {t['title']} — {t['artist']} [{(t.get('genres') or ['?'])[0]}]"
                  f"{'' if t.get('_cover') else '  (无封面)'}")
        if misses:
            print(f"⚠️  iTunes 未命中 {len(misses)} 首（用兜底封面）")
        if selector.LAST_RELAX:
            print(f"⚠️  选曲放宽软约束: {selector.LAST_RELAX}")

    if not fresh:
        _backfill_snapshots(history, pool, skip_date=args.date, use_itunes=not args.no_itunes)
    _rebuild_site()
    n_rand = _build_random(pool, use_itunes=not args.no_itunes)
    print(f"🎲 随机页已生成（{n_rand} 首可摇）")
    warn = _low_pool_warn(pool, history, args.n)
    (DATA / "latest.json").write_text(json.dumps({
        "date": snap["date"], "issue_no": snap["issue_no"], "playlist_title": snap["playlist_title"],
        "tracks_brief": [{"title": t["title"], "artist": t["artist"]} for t in snap["tracks"][:6]],
        "n": len(snap["tracks"]), "low_pool_warn": warn, "relax": selector.LAST_RELAX,
        "fresh_build": fresh,
        "selection_policy": snap.get("selection_policy", "legacy"),
        **({"notified": previous_latest["notified"]}
           if previous_latest.get("date") == snap["date"] and previous_latest.get("notified") == snap["date"] else {}),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"📄 已重建 site/（archive {len(list(ISSUES.glob('*.json')))} 期 + index）")

    if args.push:
        url = args.url or f"file://{SITE / 'index.html'}"
        title, desp = push_wechat.build_desp(snap["date"], url, snap["tracks"], warn=warn)
        push_wechat.push(title, desp)


if __name__ == "__main__":
    main()
