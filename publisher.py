"""第三步：发帖到贴吧 —— 走移动端客户端通道（tieba_app）。

安全设计：
  - 默认草稿模式（POST_MODE != 1 或 未填 BDUSS）：只把帖子写到 output/draft_*.txt，绝不外发。
  - 仅当 POST_MODE=1 且 配置了 BDUSS 才真正发帖。

发帖流程（唯一通道，tieba_app.TiebaAppClient）：
  1) aiotieba 登录拿风控字段（z_id / client_id / sample_id / tbs / cuid ...）
  2) 配图 → 客户端图床 /c/s/uploadPicture 拿 pic_id → 正文插 #(pic,pic_id,宽,高)
  3) /c/c/thread/add?cmd=309730&format=protobuf （protobuf）发帖
"""
import json
import re
import time

import requests

from config import cfg, OUTPUT_DIR

TIEBA = "https://tieba.baidu.com"


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "sec-ch-ua": '"Not-A.Brand";v="99", "Chromium";v="124", "Google Chrome";v="124"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "X-Requested-With": "XMLHttpRequest",
}


def _cookies() -> dict:
    """组装贴吧所需 Cookie。

    优先级：
      1) COOKIE_STRING —— 从浏览器 F12 整串复制的完整 Cookie（最可靠）。
         只填 BDUSS 往往不够：百度会校验设备指纹，缺 BAIDUID/STOKEN 等易被判异常登录。
      2) 单字段组合 BDUSS + BDUSS_BFESS + STOKEN + BAIDUID ...
    """
    import os

    raw = (os.getenv("COOKIE_STRING") or "").strip()
    if raw:
        parsed = {}
        for part in raw.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                parsed[k] = v
        if parsed:
            return parsed

    cookies = {}
    bduss = cfg.bduss
    bduss_bfess = cfg.bduss_bfess or bduss  # 未填时复用 BDUSS
    if bduss:
        cookies["BDUSS"] = bduss
    if bduss_bfess:
        cookies["BDUSS_BFESS"] = bduss_bfess
    if cfg.stoken:
        cookies["STOKEN"] = cfg.stoken
    baiduid = cfg.baiduid or cfg.baiduid_bfess
    if baiduid:
        cookies["BAIDUID"] = baiduid
    if cfg.baiduid_bfess:
        cookies["BAIDUID_BFESS"] = cfg.baiduid_bfess
    if cfg.baidu_wise_uid:
        cookies["BAIDU_WISE_UID"] = cfg.baidu_wise_uid
    return cookies


def _headers(extra: dict | None = None) -> dict:
    h = dict(HEADERS)
    if extra:
        h.update(extra)
    return h


def _create_session() -> requests.Session:
    """创建 Session 并先访问贴吧首页预热，让百度完成风控校验、设置必要 Cookie。"""
    session = requests.Session()
    session.trust_env = False
    try:
        home_headers = _headers({
            "Referer": "https://www.baidu.com/",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Dest": "document",
        })
        r = session.get(f"{TIEBA}/", headers=home_headers, cookies=_cookies(), timeout=15)
        print(f"[publisher] home page status: {r.status_code}, url: {r.url}")
        if r.history:
            for i, h in enumerate(r.history, 1):
                print(f"[publisher] home redirect {i}: {h.status_code} -> {h.headers.get('Location', h.url)}")
    except Exception as e:  # noqa: BLE001
        print(f"[publisher] home page warn: {type(e).__name__}: {e}")
    return session


def _extract_fid(html: str) -> int | None:
    patterns = (
        r'"forum_id"\s*:\s*(\d+)',
        r'data-fid="(\d+)"',
        r'[?&]fid=(\d+)',
        r'"id":(\d+),"name":"[^"]*"',
        r'"forum"\s*:\s*\{[^}]*"id"\s*:\s*(\d+)',
        r'window\.__forum__\s*=\s*\{[^}]*"id"\s*:\s*(\d+)',
        r'PageData\.forum\s*=\s*\{[^}]*"id"\s*:\s*(\d+)',
        r'"forum_id"\s*:\s*"?(\d+)"?',
    )
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return int(m.group(1))
    return None


def _looks_like_real_name(name: str | None) -> bool:
    """过滤掉雷达页/通用页/小程序页返回的无意义标题。"""
    if not name:
        return False
    name = name.strip()
    bad = {"", "吧", "贴吧", "百度贴吧", "贴吧小程序", "百度"}
    if name in bad:
        return False
    # 登录错误页、小程序页 title 里常见这些词
    if re.search(r'登录|小程序|错误|error|登陆|Auth', name, re.I):
        return False
    # 真实吧名通常以“吧”结尾
    return name.endswith("吧")


def _canonical_name_from_title(title: str | None) -> str | None:
    """从 <title>Steam吧_百度贴吧</title> 提取规范吧名（去后缀）。"""
    if not title:
        return None
    name = re.sub(r'[_-]?\s*百度贴吧.*$', '', title).strip()
    return name if _looks_like_real_name(name) else None


def _fid_via_share_api(session: requests.Session, encoded: str, referer: str):
    """分享 API 返回 JSON，最稳，通常不被“雷达接入”网页拦截；顺便拿规范吧名。

    返回 (fid, canonical_name)。两条路径：fnameShareApi 与 fname。
    """
    fid = None
    canonical = None
    for path in ("/f/commit/share/fnameShareApi", "/f/commit/share/fname"):
        try:
            api_url = f"{TIEBA}{path}?ie=utf-8&fname={encoded}"
            r = session.get(
                api_url,
                headers=_headers({"Referer": referer, "X-Requested-With": "XMLHttpRequest"}),
                cookies=_cookies(),
                timeout=15,
            )
            print(f"[publisher] share_api {path} status: {r.status_code}")
            raw = r.text.strip()
            print(f"[publisher] share_api {path} raw[:200]: {raw[:200]!r}")
            # 处理 JSONP 包装：callback({...}) 或 ({...})
            if raw.startswith("(") and raw.endswith(")"):
                raw = raw[1:-1]
            # 去掉常见 callback 前缀/后缀
            raw = re.sub(r'^[\w.]+\(', '', raw)
            raw = re.sub(r'\);?$', '', raw)
            # 稳健提取最外层 JSON 对象：从第一个 { 到最后一个 }
            start = raw.find("{")
            end = raw.rfind("}")
            if start == -1 or end == -1 or end <= start:
                continue
            data = json.loads(raw[start:end + 1])
            print(f"[publisher] share_api {path} response: {data}")
            d = data.get("data", {}) if isinstance(data.get("data"), dict) else {}
            fid = d.get("fid") or d.get("forum_id") or data.get("fid") or data.get("forum_id")
            candidate = d.get("forum_name") or d.get("name")
            if _looks_like_real_name(candidate):
                canonical = candidate
            if fid == 0:
                err = data.get("error") or d.get("error") or ""
                print(f"[publisher] share_api {path} 返回 fid=0（error={err!r}），该吧名可能不存在或已被合并")
                fid = None
            elif fid:
                print(f"[publisher] get_fid share_api OK: {fid}")
                return int(fid), canonical
        except Exception as e:  # noqa: BLE001
            print(f"[publisher] share_api {path} failed: {type(e).__name__}: {e}")
    return None, canonical


def _fid_via_mobile(session: requests.Session, encoded: str, referer: str):
    """移动端接口，干净移动头返回 JSON 风格页面；顺带拿规范吧名。"""
    fid = None
    canonical = None
    # 多个移动入口：部分高热度吧对特定路径/参数风控强度不同
    mo_urls = [
        f"{TIEBA}/mo/q/fid?kw={encoded}",
        f"{TIEBA}/mo/q/fid?kw={encoded}&ie=utf-8",
        f"{TIEBA}/f?kw={encoded}&lp=5028&mo_device=1&is_baidu=1",
        f"https://wapp.baidu.com/f?kw={encoded}&lp=5028&mo_device=1",
    ]
    mo_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 10; SM-G981B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": f"{TIEBA}/",
    }
    for mo_url in mo_urls:
        try:
            r = session.get(mo_url, headers=mo_headers, cookies=_cookies(), timeout=15)
            print(f"[publisher] get_fid mo status: {r.status_code}, url: {r.url}")
            raw = r.text.strip()
            # 移动端页面常见字段："forum_id":123 或 "fid":123 或 "id":123
            for pat in (
                r'"forum_id"\s*:\s*(\d+)',
                r'"fid"\s*:\s*(\d+)',
                r'"id"\s*:\s*(\d+)',
            ):
                mf = re.search(pat, raw)
                if mf:
                    fid = int(mf.group(1))
                    print(f"[publisher] get_fid mo OK: {fid}")
                    break
            # 移动端页面里常见的规范吧名/标题
            mt = re.search(r'"forum_name"\s*:\s*"([^"]+)"', raw) or re.search(
                r'<title>([^<]+)</title>', raw, re.I
            )
            if mt:
                name = _canonical_name_from_title(mt.group(1))
                if name:
                    canonical = name
            if fid:
                return fid, canonical
        except Exception as e:  # noqa: BLE001
            print(f"[publisher] get_fid mo {mo_url} failed: {type(e).__name__}: {e}")
    return fid, canonical


def _fid_via_wap(session: requests.Session, encoded: str, referer: str):
    """WAP 旧版贴吧（waptieba.baidu.com）服务端渲染，HTML 源码里直接带 fid，
    不像 PC 版用 JS 异步填充，能绕开“雷达接入”壳页。"""
    fid = None
    canonical = None
    wap_urls = [
        f"https://waptieba.baidu.com/f?kw={encoded}",
        f"https://waptieba.baidu.com/f?kw={encoded}&fr=home",
    ]
    wap_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 10; SM-G981B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://waptieba.baidu.com/",
    }
    for wap_url in wap_urls:
        try:
            r = session.get(wap_url, headers=wap_headers, cookies=_cookies(), timeout=15)
            print(f"[publisher] get_fid wap status: {r.status_code}, url: {r.url}")
            text = r.text
            mt = re.search(r'<title>([^<]+)</title>', text, re.I)
            if mt:
                name = _canonical_name_from_title(mt.group(1))
                if name:
                    canonical = name
            # WAP 页链接形如 /p/123?fid=67890 或 f?kw=xxx&fid=67890；也可能内联 forum_id
            for pat in (
                r'[?&]fid=(\d+)',
                r'data-fid="(\d+)"',
                r'"forum_id"\s*:\s*(\d+)',
                r'"fid"\s*:\s*(\d+)',
            ):
                mf = re.search(pat, text)
                if mf:
                    fid = int(mf.group(1))
                    print(f"[publisher] get_fid wap OK: {fid}")
                    return fid, canonical
            print(f"[publisher] get_fid wap HTML snippet: {text[:300].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"[publisher] get_fid wap {wap_url} failed: {type(e).__name__}: {e}")
    return fid, canonical


def _fid_via_rss(session: requests.Session, encoded: str, referer: str):
    """RSS 订阅源绕开网页雷达页；部分吧能从频道信息拿到 fid / 规范名。"""
    fid = None
    canonical = None
    try:
        rss_url = f"{TIEBA}/f?kw={encoded}&rss=1&ie=utf-8"
        r = session.get(rss_url, headers=_headers({"Referer": referer}), cookies=_cookies(), timeout=15)
        print(f"[publisher] get_fid rss status: {r.status_code}")
        text = r.text
        mt = re.search(r'<title>(.*?)</title>', text, re.S)
        if mt:
            rss_title = mt.group(1).strip()
            print(f"[publisher] get_fid rss title: {rss_title[:80]}")
            name = _canonical_name_from_title(rss_title)
            if name:
                canonical = name
        # 某些 RSS 模板会内联 forum_id
        mf = re.search(r'forum_id["\']?\s*[:=]\s*["\']?(\d+)', text)
        if mf:
            fid = int(mf.group(1))
            print(f"[publisher] get_fid rss OK: {fid}")
    except Exception as e:  # noqa: BLE001
        print(f"[publisher] get_fid rss failed: {type(e).__name__}: {e}")
    return fid, canonical


def _fid_via_home_html(session: requests.Session, encoded: str, referer: str):
    """吧首页 HTML，最容易被雷达页拦截，放最后；顺带拿规范吧名。"""
    fid = None
    canonical = None
    urls_to_try = [
        f"{TIEBA}/f?kw={encoded}&fr=home",
        f"{TIEBA}/f?kw={encoded}&ie=utf-8&fr=home",
        f"{TIEBA}/f?kw={encoded}&ie=utf-8",
        f"{TIEBA}/f?kw={encoded}",
        f"{TIEBA}/f?kw={encoded}&ie=utf-8&pn=0",
        f"{TIEBA}/f?kw={encoded}&fr=search",
    ]
    for url in urls_to_try:
        r = session.get(url, headers=_headers({"Referer": referer}), cookies=_cookies(), timeout=15)
        print(f"[publisher] get_fid home status: {r.status_code}, url: {r.url}")
        if r.history:
            for i, h in enumerate(r.history, 1):
                print(f"[publisher] get_fid home redirect {i}: {h.status_code} -> {h.headers.get('Location', h.url)}")
        raw = r.text
        mt = re.search(r'<title>([^<]+)</title>', raw, re.I)
        if mt:
            name = _canonical_name_from_title(mt.group(1))
            if name:
                canonical = name
        fid = _extract_fid(raw)
        if fid:
            print(f"[publisher] get_fid home OK: {fid}")
            return fid, canonical
    snippet = raw[:600].replace("\n", " ")
    print(f"[publisher] get_fid home HTML snippet: {snippet}")
    return None, canonical


def _fid_via_like(session: requests.Session, encoded: str, referer: str):
    """关注/签到接口兜底。"""
    try:
        like_url = f"{TIEBA}/f/like/furank?kw={encoded}&ie=utf-8"
        r = session.get(like_url, headers=_headers({"Referer": referer}), cookies=_cookies(), timeout=15)
        print(f"[publisher] get_fid like status: {r.status_code}")
        fid = _extract_fid(r.text)
        if fid:
            print(f"[publisher] get_fid like OK: {fid}")
            return fid, None
    except Exception as e:  # noqa: BLE001
        print(f"[publisher] get_fid like failed: {type(e).__name__}: {e}")
    return None, None


def get_fid(session: requests.Session, forum_name: str):
    """返回 (fid, canonical_name)。

    canonical 是百度认可的**规范吧名**（拿不到时为 None）。发帖时应优先用它作为 kw，
    否则当用户输入的写法与百度规范名不一致时，会被拒发（错误码 2000 无效参数 fname）。
    """
    encoded = requests.utils.quote(forum_name)
    referer = f"{TIEBA}/"

    # 优先使用手动 fid 映射（高热度/反爬严重的吧可在 .env 里直接写死）
    manual_fid = cfg.forum_fid_map.get(forum_name)
    if manual_fid:
        print(f"[publisher] get_fid 使用手动映射：{forum_name} -> {manual_fid}")
        return int(manual_fid), None

    canonical: str | None = None

    # 方案 A：分享 API（JSON，最稳，通常不被雷达页拦截）
    fid, c = _fid_via_share_api(session, encoded, referer)
    if c:
        canonical = c
    if fid:
        return fid, canonical

    # 方案 A2：WAP 旧版（服务端渲染，源码直接带 fid，绕开 PC 雷达壳页）
    fid, c = _fid_via_wap(session, encoded, referer)
    if c:
        canonical = c
    if fid:
        return fid, canonical

    # 方案 B：移动端接口（JSON 风格，干净移动头）
    fid, c = _fid_via_mobile(session, encoded, referer)
    if c:
        canonical = c
    if fid:
        return fid, canonical

    # 方案 C：RSS 订阅源（绕开网页雷达页）
    fid, c = _fid_via_rss(session, encoded, referer)
    if c:
        canonical = c
    if fid:
        return fid, canonical

    # 方案 D：吧首页 HTML（最容易被雷达页拦截，放最后）
    fid, c = _fid_via_home_html(session, encoded, referer)
    if c:
        canonical = c
    if fid:
        return fid, canonical

    # 方案 E：关注/签到接口
    fid, _ = _fid_via_like(session, encoded, referer)
    if fid:
        return fid, canonical

    # 拿到规范吧名但没拿到 fid：多半是大小写/别名问题，用规范名重试一次
    if canonical and canonical != forum_name:
        print(f"[publisher] 用规范吧名重试：{forum_name} -> {canonical}")
        return get_fid(session, canonical)

    return None, None


def publish(
    title: str,
    content: str,
    forum_name: str | None = None,
    dry_run: bool | None = None,
    image_urls: list | None = None,
):
    """发帖入口：走移动端客户端通道（tieba_app.TiebaAppClient）。

    - 草稿模式（POST_MODE != 1 或 没有登录态）→ 只写 output/draft_*.txt
    - 真发：图片上传客户端图床 → protobuf 发帖（add_thread）
    """
    forum = forum_name or cfg.forum_names[0]
    # 登录态：客户端通道用 BDUSS 登录取风控字段（aiotieba）。
    # COOKIE_STRING 里含 BDUSS 时 TiebaAppClient 会兜底取到（不用另填）。
    has_login = bool(cfg.bduss or cfg.cookie_string)
    should_post = (cfg.post_mode if dry_run is None else (not dry_run)) and has_login

    if not should_post:
        if cfg.post_mode and not has_login:
            print("[publisher] POST_MODE=1 但没有任何登录态（BDUSS 缺失）→ 只存草稿")
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r'[\\/:*?"<>|]', "_", forum)
        path = OUTPUT_DIR / f"draft_{safe}_{ts}.txt"
        path.write_text(
            f"吧名：{forum}\n标题：{title}\n\n{content}",
            encoding="utf-8",
        )
        print(f"[publisher] 草稿模式（未发帖），已保存：{path}")
        print(f"[publisher] 标题：{title}")
        print(f"[publisher] 正文预览：\n{content[:600]}")
        return {"dry_run": True, "path": str(path)}

    # 移动端客户端通道（唯一发帖通道）：图片上传客户端图床 → protobuf 发帖
    try:
        from tieba_app import TiebaAppClient, download_and_upload

        with TiebaAppClient(cfg.bduss, cfg.stoken) as app_client:
            pics = []
            for u in (image_urls or [])[:2]:
                if not u:
                    continue
                up = download_and_upload(u, app_client)
                if up:
                    pics.append(up)
            if pics:
                print(f"[publisher] 已上传 {len(pics)} 张配图到客户端图床")

            # 取 fid：客户端接口同样需要吧 ID
            s = _create_session()
            fid, canonical = get_fid(s, forum)
            if not fid:
                raise RuntimeError(f"无法获取「{forum}」的 fid")
            kw = canonical or forum
            res = app_client.add_thread(fid, kw, title, content, pics=pics)
            print(f"[publisher] 发帖响应：{res}")
            data = res.get("data") or {}
            tid = str(data.get("tid") or "")
            print(
                f"[publisher] {'✅ 发帖成功' if tid else '⚠️ 已提交'}"
                f"{' tid=' + tid if tid else ''}"
            )
            (OUTPUT_DIR / f"post_response_{time.strftime('%Y%m%d_%H%M%S')}.txt").write_text(
                str(res), encoding="utf-8"
            )
            return res
    except Exception as e:  # noqa: BLE001
        print(f"[publisher] 客户端发帖失败（{forum}）：{type(e).__name__}: {e}")
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r'[\\/:*?"<>|]', "_", forum)
        fallback = OUTPUT_DIR / f"draft_{safe}_{ts}.txt"
        fallback.write_text(
            f"吧名：{forum}\n标题：{title}\n\n{content}", encoding="utf-8"
        )
        print(f"[publisher] 已保存失败草稿：{fallback}")
        return {"error": str(e), "forum": forum}
