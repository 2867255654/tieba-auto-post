"""第二步：把多条资讯摘抄 / 浓缩成一篇贴吧风格摘要帖。

优先用 LLM（OpenAI 兼容接口，可接 DeepSeek 等国内兼容地址）润色；
未配置 API key 时走内置兜底摘要。

正文不标注媒体来源（提示词要求 + 后处理兜底清理），避免每条末尾挂一串括号。
"""
import html
import json
import random
import re
import time
from datetime import datetime

import requests

from config import cfg

SYSTEM_PROMPT = """你是一位混迹{forum}吧多年的老哥，负责把今天的{topic}资讯整理成一篇贴吧帖。请为「{forum}」吧写一篇"每日{topic}资讯摘抄"（最多 {n} 条）。

核心要求（重要程度从高到低）：
1. 【把事说清楚】每条用一句通顺自然的中文讲明白"发生了什么"，这是第一位的。素材若是英文，翻成地道中文，不要逐字硬译——专有名词用通用译名，不要生造直译。
2. 【只写条目，不要开场白和结尾】正文就是一份干净的编号清单。**严禁**出现开场白、"今日锐评"、"锐评"、"收尾梗"、"【收尾梗】"、"盘完了"、"家人们"、"老哥们坐好"之类的套话和梗——这些是机器人味最重的部分，一句都不要写。也不要在标题里加"【】"之类的标记。
3. 【不要玩梗、不要口语词】每条就是陈述事实，像新闻列表一样干净平实。不要写"这波"、"顶"、"寄了"、"蚌埠住了"、"绷不住"、"真有点东西"等梗词；不要用"家人们""家人们谁懂啊""咱就是说"；每条最多只保留必要的语气词。
4. 【不要编造】只根据给定素材整理；不造谣、不人身攻击、不低俗。
5. 【不要输出网址/来源名】正文里禁止出现任何网址（http/https），也禁止在条目后标注"（来源：×）"——来源只用于你自己判断，不进正文。
6. 【标题】只要一个简洁的标题，像正常的资讯盘点标题即可，不要纯标题党、不要堆梗、不要加【】标记。例如："2026年12月{topic}大事盘点"、"本周{topic}值得知道的几件事"。
7. 严格按下面格式输出，不要任何多余解释。
   ⚠️ 正文和标题里严禁出现半角尖括号 < 或 >（贴吧会当成 HTML 标签，导致发帖被拒），
   需要括号时一律用【】或（）。
【标题】
（标题文字）
【正文】
1. 事实描述
2. 事实描述
3. 事实描述
（每条独占一行，一句讲清"谁做了什么、结果如何"，不超过 60 字，不标注来源；正文到第 N 条为止，后面不要加任何东西）"""


def _has_chinese(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


def _clean_text(s: str) -> str:
    """彻底清洗文本：先剥 HTML 标签，再 HTML 实体多轮解码（防 &amp;quot; 双重编码），最后压缩空白。"""
    if not s:
        return ""
    prev, cur = None, s
    for _ in range(3):  # 最多 3 轮：覆盖 &amp;lt;br&amp;gt; -> <br> -> 剥掉 这种嵌套
        prev = cur
        cur = re.sub(r"<[^>]+>", "", cur)
        cur = html.unescape(cur)
        if cur == prev:
            break
    return re.sub(r"\s+", " ", cur).strip()


def _clean_summary(text: str, limit: int = 150) -> str:
    """清洗并安全截断摘要：解码 HTML 实体、压缩空白，按句子/词边界断，不半句截断。"""
    text = _clean_text(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # 优先在中文/英文句末标点处断句
    m = re.search(r"^(.*[。！？!?])", cut)
    if m:
        return m.group(1).strip()
    # 英文按空格断词
    sp = cut.rfind(" ")
    if sp > limit * 0.5:
        return cut[:sp].strip() + "…"
    return cut.strip() + "…"


def _strip_source_tags(text: str) -> str:
    """清掉正文里残留的「（来源：xxx）」来源标注。

    提示词已经要求不写来源，但模型偶尔会照旧习惯输出。这里做兜底清理：
      （来源：机核 gcores）  /  (来源:xxx)  /  【来源：xxx】  /  行尾的 来源：xxx
    只删标注本身，保留正文内容。
    """
    if not text:
        return ""
    # 带括号的来源标注（中英文括号 + 方括号）
    text = re.sub(r"[（(【]\s*来源\s*[:：]\s*[^）)】]{1,40}\s*[）)】]", "", text)
    # 行尾裸的「来源：xxx」
    text = re.sub(r"[ \t]*来源\s*[:：]\s*[^\n|｜]{1,40}(?=\n|\||｜|$)", "", text)
    # 清理标注删除后残留的空格/空括号
    text = re.sub(r"[（(【]\s*[）)】]", "", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def _strip_bot_tone(text: str) -> str:
    """删掉正文里机器人味最重的套话行：开场白、"今日锐评"、"收尾梗"、互动口号。

    提示词已经要求只输出编号清单，但模型仍可能习惯性加这些。这里做兜底：
    只删**整行**的套话，条目内容一律保留。
    """
    if not text:
        return ""
    # 整行匹配这些套话开头就删（可带【】前缀）。主题无关的通用词 + 游戏向旧词都保留，
    # 这样换主题后如果模型仍套用老模板也能清掉。
    pat = (
        r"^\s*[【\[]?\s*(今日锐评|锐评|今日点评|点评|收尾梗|结尾|结语|总结|"
        r"老哥们?坐好|家人们谁懂啊|家人们|坐稳了|又到饭点|来[，,]?\s*给?大?伙?盘一盘|"
        r"划重点|速来围观|这波真有点东西|细品|这事儿给大伙捋捋|重点来了|吃瓜预警|速览|"
        r"欢迎讨论|评论区见|理性讨论|友好交流|不喜勿喷|码住|求顶|求赞|"
        r"每日游戏圈吃瓜|游戏圈速报|抗压日报|今日游戏圈|游戏圈今日大事件)\s*[】\]]?\s*[:：]?.*$"
    )
    lines = [ln for ln in text.splitlines() if not re.match(pat, ln)]
    # 去掉行尾的互动口号（"—— 瓜吃完了，理性讨论别急眼" 这类）
    text = "\n".join(lines)
    text = re.sub(r"[—–\-]{1,2}\s*[^|\n]{0,60}?(理性讨论|不互喷|不引战|开麦|扣个\s*1|码住|求顶)[^|\n]{0,30}$", "", text, flags=re.M)
    # 收尾清理空行
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _strip_links(text: str) -> str:
    """去掉正文里的网址和来源标注（贴吧版面塞长链接很乱）：先清「链接：URL」整块，再兜底清残留 URL。"""
    if not text:
        return ""
    text = re.sub(r"(?:[|｜]\s*)?(?:链接|原文链接|原文|来源链接)\s*[:：]?\s*<?https?://\S+>?", "", text)
    text = re.sub(r"https?://\S+", "", text)
    text = _strip_source_tags(text)
    text = re.sub(r"[（(]\s*[）)]", "", text)      # 删链接后可能留下空括号
    text = re.sub(r"[ \t]+", " ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return text


def _build_user_content(items: list) -> str:
    """给 LLM 的素材：只给标题/摘要/来源名，不提供链接（从源头避免模型把长 URL 写进正文）。"""
    lines = []
    for i, it in enumerate(items, 1):
        title = _clean_text(it.get("title") or "")
        summary = _clean_summary(it.get("summary") or "", limit=200)
        lines.append(
            f"{i}. 标题：{title}\n"
            f"   摘要：{summary}\n"
            f"   来源：{it.get('source', '')}"
        )
    return "\n".join(lines)


def _split_title_body(text: str):
    title, body = "", text.strip()
    m = re.search(r"【标题】\s*(.*?)\s*【正文】\s*(.*)", text, re.S)
    if m:
        title = m.group(1).strip()
        body = m.group(2).strip()
    return title or f"每日{cfg.topic_name}资讯摘抄", body


def _looks_broken(title: str, body: str) -> bool:
    """判断 LLM 输出是否可交付。

    真正的异常：标题/正文太短、正文是报错说明、标题残留格式标记。
    编号格式（1. 2. 3.）**不作为硬性要求** —— 模型偶尔会写成无编号的段落，
    内容本身可用，强行重试只是白白多花一次 API 调用。
    """
    if len(title) < 4 or len(body) < 30:
        return True
    if re.search(r"抱歉|无法|对不起|error|exception", body, re.I):
        return True
    if title.startswith("【标题】") or "[标题]" in title:
        return True
    # 正文完全没有条目迹象（既没编号也没分段）：多半是模型只回了半句
    has_number = bool(re.search(r"^\s*\d+[.、．]", body, re.M))
    has_lines = len([ln for ln in body.splitlines() if ln.strip()]) >= 3
    if not has_number and not has_lines:
        return True
    return False


def _llm_digest(items: list, forum: str, n: int, retries: int = 2):
    url = cfg.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.llm_api_key}",
        "Content-Type": "application/json",
    }
    last_err = None
    for attempt in range(1 + max(0, retries)):
        payload = {
            "model": cfg.llm_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT.format(forum=forum, n=n, topic=cfg.topic_name)},
                {"role": "user", "content": _build_user_content(items)},
            ],
            "temperature": 0.7 if attempt == 0 else 0.9,
        }
        resp = None
        try:
            print(f"[digest] LLM 请求（第 {attempt + 1} 次）：{url}  model={cfg.llm_model}")
            resp = requests.post(url, json=payload, headers=headers, timeout=60)
            if resp.status_code != 200:
                print(f"[digest] LLM 响应异常 status={resp.status_code} body={resp.text[:400]!r}")
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            title, body = _split_title_body(content)
            body = _strip_links(body)
            body = _strip_bot_tone(body)
            if not _looks_broken(title, body):
                return title, body
            print(
                f"[digest] LLM 输出格式异常（第 {attempt + 1} 次，"
                f"title={title[:20]!r} body_len={len(body)}），重试"
            )
            last_err = ValueError("输出格式异常")
        except Exception as e:  # noqa: BLE001
            # 把响应状态码/正文带出来，便于区分：401/403=权限、404=模型名或端点、429=限流
            status = getattr(resp, "status_code", "?") if resp is not None else "?"
            body = ""
            if resp is not None:
                try:
                    body = f" body={resp.text[:400]!r}"
                except Exception:
                    pass
            print(f"[digest] LLM 调用失败（status={status}{body}）：{type(e).__name__}: {e}")
            last_err = e
            if attempt < retries:
                print(f"[digest] 等待 {2 ** attempt}s 后重试")
                time.sleep(2 ** attempt)
    raise last_err if last_err else RuntimeError("LLM 调用失败")


def _fallback_digest(items: list, forum: str, n: int):
    """兜底摘要（未配 LLM_API_KEY 时用）：干净的编号列表，无套话。

    与 LLM 输出保持一致的风格：只有标题 + 编号条目，不带开场白/锐评/收尾，
    不带来源标注，条目前不加口语前缀——避免一眼看出是机器人。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    # 中文优先：只保留含中文的条目（针对中文贴吧；纯英文条目对读者像"乱码"）。
    # 仅当当天一条中文都没有时，才兜底用原文，避免空帖。
    # 想保留/翻译英文，请配置 LLM_API_KEY（提示词已要求把英文翻译成中文）。
    zh = [it for it in items if _has_chinese(it.get("title", "")) or _has_chinese(it.get("summary", ""))]
    chosen = zh[:n] if zh else items[:n]
    count = len(chosen)

    topic = cfg.topic_name or "资讯"
    title_pool = [
        f"{today} {topic}资讯汇总",
        f"{topic}今日大事件汇总（{today}）",
        f"{today} {topic}资讯速览",
        f"本周{topic}值得知道的几件事（{today}）",
        f"{topic}资讯速报 {today}",
    ]

    lines = []
    for i, it in enumerate(chosen, 1):
        title = _clean_text(it.get("title") or "")
        summary = _clean_summary(it.get("summary") or "")
        lines.append(f"{i}. {title}")
        if summary:
            lines.append(f"   {summary}")
        lines.append("")

    # 去掉尾部多余空行
    while lines and not lines[-1]:
        lines.pop()
    return random.choice(title_pool), "\n".join(lines)


def generate_digest(items: list, forum_name: str | None = None, top_n: int | None = None):
    forum = forum_name or cfg.forum_names[0]
    n = top_n or cfg.top_n
    if cfg.llm_api_key:
        try:
            title, body = _llm_digest(items, forum, n)
            print(f"[digest] ✅ 标题与正文均由 LLM 生成（model={cfg.llm_model}）")
            return title, body
        except Exception as e:  # noqa: BLE001
            print(f"[digest] LLM 调用失败（含重试），回退兜底摘要：{e}")
    else:
        print("[digest] 未配置 LLM_API_KEY：标题与正文均为内置兜底模板（未经 AI 润色）")
    return _fallback_digest(items, forum, n)
