"""编排入口：采集 → 摘抄生成 → 发布（默认草稿）。

用法：
  python main.py            # 正常跑（采集真实 RSS，草稿预览）
  python main.py --demo     # 用内置样本跑通全流程（无需网络）
  python main.py --post     # 强制发帖（仍需 .env 中 POST_MODE=1 且填了 BDUSS）

建议配合定时任务（cron / 任务计划 / GitHub Actions）每天跑一次。
"""
import sys

# Windows 控制台默认 GBK：正文里的 emoji 等字符会让 print 抛 UnicodeEncodeError，
# 使进程退出码非零、定时任务被判失败。这里只把错误处理改成 replace，**编码仍用系统默认**
# （这样用记事本/CMD 打开 run_log.txt 不会乱码；改成 UTF-8 反而会让日志看着全乱）。
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
except Exception:  # noqa: BLE001
    pass

import json
import os
import random
import time
from pathlib import Path

import requests

from collector import SAMPLE_ITEMS, collect
from config import cfg, OUTPUT_DIR, ROOT
from digest import generate_digest
from publisher import publish

# 每个吧单独生成标题/正文：多吧全发时内容各不相同（更贴吧味，也分散风控）。
# 设 FORUM_UNIQUE_CONTENT=0 可回到旧行为（所有吧同一份内容）。
UNIQUE_PER_FORUM = os.getenv("FORUM_UNIQUE_CONTENT", "1") == "1"


def _cleanup_output(retain_days: int) -> None:
    """清理 output/ 下的旧草稿与发帖响应，避免文件无限堆积。

    只动明确属于本项目的两类文件（draft_*.txt / post_response_*.txt），
    不动 run_*.json（每天一个、已有 run_YYYYMMDD 命名）。
    """
    if retain_days <= 0 or not OUTPUT_DIR.exists():
        return
    cutoff = time.time() - retain_days * 86400
    removed = 0
    for p in OUTPUT_DIR.iterdir():
        if not p.is_file():
            continue
        if not (p.name.startswith("draft_") or p.name.startswith("post_response_")):
            continue
        if p.name.endswith(".txt") and p.stat().st_mtime < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        print(f"[main] 已清理 {removed} 个超过 {retain_days} 天的旧草稿/响应文件")


def _send_webhook(title: str, log: dict, only_failure: bool) -> None:
    """把本次运行结果 POST 到 webhook（Server酱/钉钉/飞书等通用 JSON 结构）。"""
    if not cfg.webhook_url:
        return
    if only_failure and not _any_failed(log.get("results", {})):
        return
    results = log.get("results", {})
    summary = []
    for k, v in results.items():
        if isinstance(v, dict):
            if v.get("dry_run"):
                kind = "草稿"
            elif v.get("no") == 0 or v.get("data", {}).get("tid"):
                kind = "✅ 成功"
            else:
                kind = "❌ 失败"
        else:
            kind = str(v)[:40]
        summary.append(f"{k}: {kind}")
    payload = {
        "title": f"贴吧摘抄运行：{'草稿' if log.get('mode') == 'draft' else '发帖'}",
        "time": log.get("time", ""),
        "forums": log.get("forums", []),
        "items": log.get("items", 0),
        "title_text": title or log.get("title", ""),
        "results": "\n".join(summary),
    }
    try:
        r = requests.post(cfg.webhook_url, json=payload, timeout=15)
        print(f"[main] webhook 通知已发送：status={r.status_code}")
    except Exception as e:  # noqa: BLE001
        print(f"[main] webhook 发送失败：{type(e).__name__}: {e}")


def _any_failed(results: dict) -> bool:
    for v in results.values():
        if isinstance(v, dict):
            if v.get("error") or v.get("no") not in (None, 0):
                return True
        elif v is not None:
            return True
    return False


def main():
    demo = "--demo" in sys.argv
    force_post = "--post" in sys.argv

    # 目标吧选择：默认从 FORUM_NAMES 随机挑 1 个发（更稳、更像真人）；
    # 设环境变量 FORUM_PICK_ALL=1 才全发（保留原批量行为）
    pick_all = os.getenv("FORUM_PICK_ALL", "0") == "1"
    if pick_all:
        target_forums = list(cfg.forum_names)
    else:
        target_forums = [random.choice(cfg.forum_names)]

    # 登录态：客户端通道（IMAGE_MODE=app）需要 BDUSS；
    # 网页/浏览器通道用 COOKIE_STRING（推荐）/ BDUSS / 浏览器登录态文件。
    # 【修正】旧逻辑只看 BDUSS，只配 COOKIE_STRING 时会误判为"未登录"而只存草稿。
    if cfg.image_mode == "app":
        has_login = bool(cfg.bduss)
    else:
        has_login = bool(
            cfg.bduss or cfg.cookie_string or (ROOT / ".auth_state.json").exists()
        )
    mode = "发帖" if (cfg.post_mode and has_login and not demo) else "草稿预览"
    pick_desc = "随机1吧" if not pick_all else f"全{len(target_forums)}吧"
    print(f"=== 贴吧{cfg.topic_name}资讯摘抄 | 目标：{pick_desc} | 模式：{mode} ===")

    items = SAMPLE_ITEMS if demo else collect()
    print(f"[collect] 命中 {len(items)} 条")
    for it in items:
        print(f"  - {it['title']}  ({it['source']})")

    if not items:
        print("[collect] 未采集到资讯，结束（可检查 sources.yaml / 网络 / RSSHUB_BASE）")
        return

    if demo:
        dry_run = True  # demo 模式强制草稿，绝不真发
    elif force_post:
        dry_run = not (cfg.post_mode and has_login)
    else:
        dry_run = None  # 由 publisher 根据 cfg 自行判断
    will_post = mode == "发帖"
    results = {}
    titles = {}
    # 配图：由 IMAGE_MODE 决定（off / url / app）。
    #   off = 不带图（默认）
    #   url = 正文末尾放外链图片 URL —— 服务端只当文本存，客户端可能不渲染；
    #         且实测会触发贴吧删帖（外链=广告嫌疑），不推荐。
    #   app = 走移动端客户端通道（IMAGE_MODE=app）：图片上传到客户端图床拿 pic_id，
    #         正文插 #(pic,...) 标记，客户端原生解析成图片。**唯一实测可用的带图方式**。
    # 兼容旧开关：ENABLE_IMAGES=1 等价于 IMAGE_MODE=url。
    image_mode = cfg.image_mode
    if os.getenv("ENABLE_IMAGES", "0") == "1" and image_mode == "off":
        image_mode = "url"
    try:
        max_images = max(0, int(os.getenv("IMAGE_COUNT", "2")))
    except ValueError:
        max_images = 2
    if image_mode != "off":
        image_urls = [it.get("image") for it in items if it.get("image")][:max_images]
    else:
        image_urls = []
    if image_urls:
        print(f"[main] 准备 {len(image_urls)} 张配图（模式：{image_mode}）")

    for idx, forum in enumerate(target_forums):
        print(f"\n=== 发往：{forum} ===")
        # 每个吧单独生成一份内容：标题里带上目标吧名，开场白/口吻贴合该吧。
        # 单吧模式只需生成一次；全发模式逐吧生成，内容互不相同。
        if UNIQUE_PER_FORUM or idx == 0:
            title, body = generate_digest(items, forum_name=forum)
            titles[forum] = title
            print(f"\n[digest] 生成标题：{title}\n")
            # 把正文也打出来：便于确认正文到底来自 LLM 还是兜底模板
            print(f"[digest] 生成正文（{len(body)} 字）：\n{body}\n")
            print("[digest] ---- 以上为将发往贴吧的完整内容 ----\n")
        res = publish(title, body, forum_name=forum, dry_run=dry_run, image_urls=image_urls)
        results[forum] = res
        # 仅「全发模式」才需要多吧间隔；随机单吧无需间隔
        if will_post and pick_all and idx < len(target_forums) - 1:
            gap = random.uniform(15, 45)
            print(f"[main] 多吧间隔 {gap:.0f}s，降低风控")
            time.sleep(gap)

    log = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "post" if will_post else "draft",
        "forums": cfg.forum_names,
        "items": len(items),
        "title": titles.get(target_forums[0], "") if target_forums else "",
        "titles": titles,
        "results": {k: (v if isinstance(v, dict) else str(v)) for k, v in results.items()},
    }
    (OUTPUT_DIR / f"run_{time.strftime('%Y%m%d')}.json").write_text(
        json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 运行收尾：清理旧文件 + 可选 webhook 通知（默认均不打扰）
    _cleanup_output(cfg.output_retain_days)
    _send_webhook(titles.get(target_forums[0], "") if target_forums else "", log, cfg.webhook_mode == "failure")


if __name__ == "__main__":
    main()
