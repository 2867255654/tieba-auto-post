"""用浏览器通道实测：能不能发出带真实换行的帖子（并读回 DOM 验证）。

只验证，不改主流程。发完请手动删除测试帖。
"""
import re

from config import cfg

TITLE = "浏览器换行验证帖（看到请忽略）"
LINES = [
    "第一段：这条帖子由浏览器通道发出。",
    "第二段：如果你能看到我独占一行，说明换行成功。",
    "第三段：验证完请删除本贴。",
]


def main() -> None:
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
        ctx = b.new_context(user_agent=ua, locale="zh-CN", viewport={"width": 1500, "height": 1000})
        ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        ctx.add_cookies(cookies)
        pg = ctx.new_page()

        # 抓 thread/add 的响应，看服务端到底怎么回的
        def _on_response(resp):
            if "thread/add" in resp.url:
                try:
                    print("[resp]", resp.status, resp.url.split("?")[0], resp.text()[:400])
                except Exception as e:  # noqa: BLE001
                    print("[resp] 读取失败:", e)

        def _on_request(req):
            if "thread/add" in req.url and req.method == "POST":
                try:
                    d = req.post_data or ""
                    print("[req]", req.url.split("?")[0], "len=", len(d))
                except Exception:  # noqa: BLE001
                    pass

        pg.on("response", _on_response)
        pg.on("request", _on_request)

        pg.goto("https://tieba.baidu.com/f?kw=扒皮", wait_until="domcontentloaded", timeout=45000)
        pg.wait_for_timeout(3000)
        pg.click(".add-post .add-btn", timeout=8000)
        pg.wait_for_timeout(4000)

        eds = pg.locator(".ql-editor")
        print("ql-editor 数量:", eds.count())
        eds.nth(0).click()
        pg.keyboard.type(TITLE, delay=8)
        pg.wait_for_timeout(400)

        eds.nth(1).click()
        for i, line in enumerate(LINES):
            if i:
                pg.keyboard.press("Enter")
            pg.keyboard.type(line, delay=5)
        pg.wait_for_timeout(600)
        print("编辑器 HTML:", pg.evaluate("()=>document.querySelectorAll('.ql-editor')[1].innerHTML")[:300])

        clicked = False
        for sel in (
            "div.issue-btn",
            ".footer-safe-issue .center",
            ".footer-safe-issue",
            "button:has-text('发布')",
            "text=发布",
        ):
            try:
                pg.click(sel, timeout=4000)
                clicked = True
                print("点击发布：", sel)
                break
            except Exception:  # noqa: BLE001
                continue
        if not clicked:
            print("❌ 没找到发布按钮")
            b.close()
            return

        pg.wait_for_timeout(9000)
        print("URL:", pg.url)
        m = re.search(r"/p/(\d+)", pg.url)
        if not m:
            print("❌ 没跳转到帖子页，页面文案：", pg.inner_text("body")[:200].replace("\n", " | "))
            b.close()
            return
        tid = m.group(1)
        print("✅ 发帖成功 tid =", tid)

        pg.goto(f"https://tieba.baidu.com/p/{tid}", wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(4000)
        info = pg.evaluate(
            """()=>{const w=document.querySelector('.pb-content-wrap');
                return w? {br:w.querySelectorAll('br').length,
                           items:w.querySelectorAll('.richtext-item').length,
                           text:w.innerText.slice(0,200)} : null;}"""
        )
        print("读回:", info)
        if info and (info["br"] > 0 or info["items"] > 1):
            print("✅ 换行生效（浏览器通道可用）")
        else:
            print("❌ 换行仍未生效")
        b.close()


if __name__ == "__main__":
    main()
