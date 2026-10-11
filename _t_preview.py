"""对照脚本：打印「将要发给贴吧的表单体」，不联网、不发帖。

用法： python _t_preview.py
把它和浏览器抓到的 payload 逐字段对照即可，确认字段名/换行方式一致。
"""
from config import cfg  # noqa: F401  (导入即加载 .env)
from urllib.parse import urlencode

import publisher

fid = 706939          # 扒皮吧（来自抓包）
forum = "扒皮"
title = "一进来全是引流贴"
content = "这吧是没落了吗，\n记得之前还挺火"   # 故意带一个换行，模拟多段正文

data = publisher._build_post_data(fid, forum, title, content, "TBS占位", images=None)
body = urlencode(data, encoding="utf-8")

print("=" * 60)
print("表单字段（按提交顺序）")
print("=" * 60)
for k, v in data.items():
    shown = v if len(str(v)) <= 90 else str(v)[:90] + "..."
    print(f"{k:20} = {shown}")

print()
print("=" * 60)
print("编码后的请求体（前 400 字符）")
print("=" * 60)
print(body[:400])

print()
print("content 原始值 repr:", repr(data["content"]))
print("换行是否以 %0A 传输:", "%0A" in body)

# 段数自检：不同段数都要能被正确拆开
multi = "第一段甲。\n\n第二段乙。\n第三段丙。"
print()
print("多段测试 ->", repr(publisher._format_content(multi)))

# 尖括号防护仍然生效
print("尖括号测试 ->", repr(publisher._format_content("这是<收尾梗>测试")))
