"""一次性验证：发一篇多段测试帖，再用浏览器读回真实渲染，确认换行生效。

用法： python _t_verify.py
注意：会真实发帖一次（默认发到「扒皮」吧）。验证完请手动删掉测试帖。
"""
import re
import time
from urllib.parse import urlencode

import requests

from config import cfg
import publisher

FORUM = "扒皮"
TITLE = "换行格式验证帖（看到请忽略）"
CONTENT = (
    "第一段：这条帖子用来验证换行。\n"
    "第二段：如果你能看到我独占一行，说明换行已经生效。\n"
    "第三段：验证完请删除本贴。"
)


def _read_back(tid: str) -> None:
    """用浏览器打开帖子页，从 DOM 判断正文是否真的换行了。"""
    from playwright.sync_api import sync_playwright

    cookies = []
    for part in cfg.cookie_string.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            cookies.append({
                "name": k.strip(),
                "value": v.strip(),
                "domain": ".tieba.baidu.com" if k.strip().upper() == "STOKEN" else ".baidu.com",
                "path": "/",
            })
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    with sync_playwright() as p:
        b = p.chromium.launch(
            channel="chrome",
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
        )
        ctx = b.new_context(user_agent=ua, locale="zh-CN", viewport={"width": 1400, "height": 1000})
        ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        ctx.add_cookies(cookies)
        pg = ctx.new_page()
        pg.goto(f"{publisher.TIEBA}/p/{tid}", wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(5000)
        info = pg.evaluate(
            """()=>{const w=document.querySelector('.pb-content-wrap');
                if(!w) return null;
                return {html:w.innerHTML.slice(0,900),
                        br:w.querySelectorAll('br').length,
                        blocks:w.querySelectorAll('.richtext-item').length};}"""
        )
        b.close()

    if not info:
        print("[verify] ⚠️ 页面里没找到正文区块，请手动打开核对：", f"{publisher.TIEBA}/p/{tid}")
        return
    print(f"[verify] richtext-item 区块数 = {info['blocks']}，<br> 数量 = {info['br']}")
    print("[verify] DOM 片段：")
    print(info["html"][:600])
    if info["br"] > 0 or info["blocks"] > 1:
        print("[verify] ✅ 换行已生效")
    else:
        print("[verify] ❌ 换行仍未生效（正文被折叠成一段）")


def main() -> None:
    session = publisher._create_session()
    tbs = publisher.get_tbs(session)
    fid, canonical = publisher.get_fid(session, FORUM)
    forum = canonical or FORUM
    print(f"[verify] fid={fid} forum={forum!r}")
    if not fid or not tbs:
        print("[verify] ❌ 拿不到 fid 或 tbs，先检查登录态")
        return

    data = publisher._build_post_data(fid, forum, TITLE, CONTENT, tbs)
    print(f"[verify] content 实际发送值：{data['content']!r}")
    body = urlencode(data, encoding="utf-8").encode("ascii")

    time.sleep(2)
    r = session.post(
        f"{publisher.TIEBA}/f/commit/thread/add",
        data=body,
        headers=publisher._headers({
            "Referer": f"{publisher.TIEBA}/f?kw={requests.utils.quote(forum)}",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }),
        cookies=publisher._cookies(),
        timeout=20,
    )
    try:
        res = r.json()
    except Exception:  # noqa: BLE001
        res = {"raw": r.text[:400]}
    ok, why = publisher._judge_post_response(res)
    print(f"[verify] {'✅ 发帖成功：' if ok else '❌ 发帖失败：'}{why}")
    if not ok:
        print(f"[verify] 原始响应：{str(res)[:400]}")
        return

    tid = str((res.get("data") or {}).get("tid"))
    print("[verify] 帖子地址：", f"{publisher.TIEBA}/p/{tid}")
    time.sleep(5)
    _read_back(tid)


if __name__ == "__main__":
    main()
