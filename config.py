"""配置加载：环境变量 + sources.yaml。
所有敏感项（BDUSS）只从环境变量读取，不写进仓库。
"""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    # python-dotenv 未安装也不影响运行（环境变量仍可来自系统）
    pass

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
OUTPUT_DIR.mkdir(exist_ok=True)


@dataclass
class Config:
    # 目标吧列表（热门游戏吧，逗号分隔）。默认仅抗压背锅吧。
    # 兼容旧的 FORUM_NAME 单值写法；FORUM_NAMES 优先。
    forum_names: list = field(
        default_factory=lambda: [
            s.strip()
            for s in (os.getenv("FORUM_NAMES") or os.getenv("FORUM_NAME") or "抗压背锅吧").split(",")
            if s.strip()
        ]
    )

    # 贴吧登录态（仅 POST_MODE=1 时需要）。从浏览器 F12 → Cookie 复制对应字段
    bduss: str = os.getenv("BDUSS", "")
    # STOKEN：部分账号发帖接口还需要这个 Cookie
    stoken: str = os.getenv("STOKEN", "")
    # BDUSS_BFESS：百度新版登录态补充 Cookie，和 BDUSS 在同一列表里，发帖时可能需要
    bduss_bfess: str = os.getenv("BDUSS_BFESS", "")
    # BAIDUID：百度通用设备/会话 Cookie，很多页面接口需要它才能返回正常内容而不是跳转
    baiduid: str = os.getenv("BAIDUID", "")
    # BAIDUID_BFESS：新版百度设备 Cookie；若浏览器里没有 BAIDUID 而有这个，值可填到 BAIDUID 里
    baiduid_bfess: str = os.getenv("BAIDUID_BFESS", "")
    # BAIDU_WISE_UID：百度移动端/wise 站点 Cookie，部分移动端接口需要
    baidu_wise_uid: str = os.getenv("BAIDU_WISE_UID", "")

    # 手动 fid 映射（JSON 格式），用于高热度/反爬严重的吧：{"epic吧":"123456",...}
    forum_fid_map: dict = field(
        default_factory=lambda: json.loads(os.getenv("FORUM_FID_MAP") or "{}")
    )

    # 发帖开关：默认 False（草稿预览），绝不自动发帖
    post_mode: bool = os.getenv("POST_MODE", "0") in ("1", "true", "True", "yes")

    # ===== 浏览器发帖（Playwright）—— 默认关闭，保留为备用通道 =====
    # 主路线仍是原生 requests 发帖。若哪天 requests 又被贴吧风控卡死，
    # 把 BROWSER_MODE 设为 1 即可切到「真实 Chrome 模拟点击」通道（需装 playwright）。
    browser_mode: bool = os.getenv("BROWSER_MODE", "0") in ("1", "true", "True", "yes")
    # 是否无头运行。默认有头（headless=0）—— 百度对无头浏览器有检测，
    # 有头模式更接近真人操作，成功率更高；无头仅用于调试/服务器环境。
    browser_headless: bool = os.getenv("BROWSER_HEADLESS", "0") in ("1", "true", "True", "yes")
    # Chrome 可执行通道：chrome / msedge / 留空（用 Playwright 自带 chromium）
    browser_channel: str = os.getenv("BROWSER_CHANNEL", "chrome")
    # 从浏览器 F12 整串复制的 Cookie（含 BDUSS / STOKEN / BAIDUID 等）。
    # 填了它就用它，最完整；留空则用下面的 BDUSS / STOKEN / BAIDUID 组合。
    cookie_string: str = os.getenv("COOKIE_STRING", "")

    # 每天摘抄条数 / 资讯时间窗口（小时）
    top_n: int = int(os.getenv("TOP_N", "8"))
    max_age_hours: int = int(os.getenv("MAX_AGE_HOURS", "24"))

    # LLM（OpenAI 兼容接口，可填 DeepSeek / 通义 / 智谱 的兼容地址）
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "gpt-4o-mini")

    # RSSHub 实例地址列表（逗号分隔）。建议把【你自建的实例放第一个】，
    # 其后跟公开兜底实例；任一可用即可。公开实例常超时，强烈建议自建并置首位。
    rsshub_bases: list = field(
        default_factory=lambda: [
            s.strip().rstrip("/")
            for s in (os.getenv("RSSHUB_BASE") or "https://rsshub.app").split(",")
            if s.strip()
        ]
    )

    # 发帖前随机延迟上限（秒），降低风控命中
    delay_seconds: float = float(os.getenv("DELAY_SECONDS", "3"))

    # 运行结果通知（webhook POST，支持 Server酱/钉钉/飞书机器人等）。
    # WEBHOOK_MODE：off=不通知（默认）；failure=只在发帖失败时通知；always=成败都通知。
    # WEBHOOK_URL 留空则无论如何都不通知。
    webhook_url: str = os.getenv("WEBHOOK_URL", "")
    webhook_mode: str = os.getenv("WEBHOOK_MODE", "off").strip().lower() or "off"

    # output/ 下旧草稿与响应日志的保留天数；过期的自动清理，避免无限堆积。
    # 设 0 关闭清理。
    output_retain_days: int = int(os.getenv("OUTPUT_RETAIN_DAYS", "30"))

    # 配图模式：
    #   off  = 不带图（默认）
    #   url  = 正文末尾放外链图片 URL —— 服务端只当文本存；实测会触发删帖，不推荐
    #   app  = 移动端客户端通道：图片上传到客户端图床，正文插 #(pic,...) 标记，
    #          客户端原生解析成图片。**唯一实测可用的带图方式**，需要 BDUSS。
    image_mode: str = (os.getenv("IMAGE_MODE") or "off").strip().lower() or "off"

    # ===== 内容主题（想发别的主题时改这里，不用改代码）=====
    # TOPIC_NAME：主题名，会写进标题和提示词。例：游戏 / 数码 / 影视 / 科技 / 财经
    topic_name: str = os.getenv("TOPIC_NAME", "游戏").strip() or "游戏"
    # TOPIC_KEYWORDS：打分关键词（逗号分隔）。采集中文新闻时，标题/摘要命中
    # 这些词的条目加分排前。想换主题就换成对应领域的关键词。
    # 留空 = 不做关键词过滤（所有源条目都进候选，适合垂直媒体源）。
    topic_keywords: list = field(
        default_factory=lambda: [
            s.strip()
            for s in (
                os.getenv("TOPIC_KEYWORDS")
                or "游戏,手游,端游,主机,Steam,PS5,电竞,版号,发售,上线,公测,联动,赛事,独立游戏,游戏公司,更新,补丁,DLC"
            ).split(",")
            if s.strip()
        ]
    )
    # SOURCES_FILE：资讯源文件（默认 sources.yaml）。想用另一套源时，
    # 复制 sources.yaml 改成新主题的源，再把这里指向它（如 sources_digital.yaml）。
    sources_file: str = os.getenv("SOURCES_FILE", "sources.yaml").strip() or "sources.yaml"

    sources: list = field(default_factory=list)


def load_sources(path: Path | None = None) -> list:
    p = path or (ROOT / cfg.sources_file) if path is None else path
    if not p.is_absolute():
        p = ROOT / str(p)
    if not p.exists():
        if p.name != "sources.yaml":
            print(f"[config] 找不到源文件 {p}，回退默认 sources.yaml")
            p = ROOT / "sources.yaml"
    if not p.exists():
        return []
    with open(p, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data.get("sources", [])


cfg = Config()
cfg.sources = load_sources()
