"""移动端贴吧客户端通道（带图发帖）。

为什么需要这个通道
------------------
网页老接口 /f/commit/thread/add 把 content 当**惰性纯文本**存储，实测（2026-12-18）：
  - 塞 #(pic,<pic_id>,宽,高) 标记 → 帖子正文里出现一行难看的代码文字，不渲染
  - 正文直接放外链 URL      → 帖子被贴吧自动删除（外链=广告嫌疑）
所以网页通道发不了图。

移动端客户端接口可以：
  - 上传图片到客户端图床：POST https://tiebac.baidu.com/c/s/uploadPicture → picId
  - 发帖并携带 #(pic,picId,宽,高) 标记：POST http://c.tieba.baidu.com/c/c/thread/add
    客户端会原生解析该标记并渲染成图片。

实现依据（开源项目）
--------------------
  - TiebaDesktop (clb-128258/TiebaDesktop)：完整字段表、图片上传、发帖参数
  - TiebaSignIn (Alcatraz-Zhang/TiebaSignIn)：客户端 sign 算法
  - aiotieba (lumina37/aiotieba)：登录与风控字段（z_id / client_id / sample_id / tbs / cuid）

安全提示
--------
自动发帖本身有被删帖/验证码/封号风险，建议用专用小号、每天低频。
"""

import hashlib
import json
import time
from pathlib import Path

import requests

SIGN_KEY = "tiebaclient!!!"
TIEBA_CLIENT_VERSION = "22.10.1.0"
APP_HOST = "tiebac.baidu.com"

# 客户端请求头（取自 TiebaDesktop consts.http_header_android）
APP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 12; PFGM00 Build/V417IR; wv) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Version/4.0 Chrome/101.0.4951.61 Safari/537.36 "
        f"tieba/{TIEBA_CLIENT_VERSION} skin/default"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate",
    "x-requested-with": "XMLHttpRequest",
    "Subapp-Type": "hybrid",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}

# 上传图片用的精简 App 头（TiebaDesktop 实测可用）
UPLOAD_HEADERS = {
    "User-Agent": "bdtb for Android 7.9.2",
    "Accept": "application/json, text/plain, */*",
    "x-requested-with": "XMLHttpRequest",
    "Subapp-Type": "hybrid",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}


def client_sign(data: dict) -> str:
    """客户端签名：md5(排序后的 k=v 拼接 + SECRET_KEY)，大写。

    注意：sign 本身不参与摘要计算（先算 sign 再把它加进参数）。
    """
    s = "".join(f"{k}={data[k]}" for k in sorted(data))
    return hashlib.md5((s + SIGN_KEY).encode("utf-8")).hexdigest().upper()


def _guess_image_type(raw: bytes) -> tuple[str, str]:
    """按 magic bytes 判断图片格式，返回 (mime, 文件名)。"""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "pic.png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "pic.jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "pic.gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "pic.webp"
    return "image/jpeg", "pic.jpg"


def _read_image_size(raw: bytes) -> tuple[int, int]:
    """从图片字节读宽高（不依赖 Pillow）。解析失败返回 (0,0)。"""
    try:
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            # PNG: IHDR 在固定偏移，宽高各 4 字节大端
            w = int.from_bytes(raw[16:20], "big")
            h = int.from_bytes(raw[20:24], "big")
            return w, h
        if raw[:3] == b"\xff\xd8\xff":
            # JPEG: 扫 SOF0/SOF2 段
            i = 2
            while i < len(raw) - 9:
                if raw[i] != 0xFF:
                    i += 1
                    continue
                marker = raw[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                    h = int.from_bytes(raw[i + 5:i + 7], "big")
                    w = int.from_bytes(raw[i + 7:i + 9], "big")
                    return w, h
                seg_len = int.from_bytes(raw[i + 2:i + 4], "big")
                i += 2 + seg_len
            return 0, 0
        if raw[:6] in (b"GIF87a", b"GIF89a"):
            w = int.from_bytes(raw[6:8], "little")
            h = int.from_bytes(raw[8:10], "little")
            return w, h
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            chunk = raw[12:16]
            if chunk == b"VP8X":
                w = 1 + int.from_bytes(raw[24:27], "little")
                h = 1 + int.from_bytes(raw[27:30], "little")
                return w, h
            if chunk == b"VP8 ":
                w = int.from_bytes(raw[26:28], "little") & 0x3FFF
                h = int.from_bytes(raw[28:30], "little") & 0x3FFF
                return w, h
    except Exception:
        pass
    return 0, 0


def _cookie_field(name: str) -> str:
    """从环境变量 COOKIE_STRING 里取某个 Cookie 字段的值。

    用户常把完整 Cookie 串填在 COOKIE_STRING 里（推荐配法），而 STOKEN 往往
    只出现在那里、没单独填进 STOKEN=。客户端通道需要 STOKEN，所以这里兜底取。
    """
    import os

    raw = (os.getenv("COOKIE_STRING") or "").strip()
    if not raw:
        return ""
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip().upper() == name.upper():
            return v.strip()
    return ""


def _acc_get(acc, *names: str) -> str:
    """按顺序取 Account 上第一个存在的属性（兼容 aiotieba 各版本的命名差异）。

    例：z_id（4.8.x）→ zid（4.9.x）。
    """
    for name in names:
        val = getattr(acc, name, None)
        if val:
            return str(val)
    return ""


class TiebaAppError(RuntimeError):
    """客户端通道错误"""


class TiebaAppClient:
    """移动端贴吧客户端。

    典型用法::

        client = TiebaAppClient(bduss, stoken)
        with client:
            pics = client.upload_images([path1, path2])
            res = client.add_thread(fid, kw, title, body, pics=pics)
    """

    def __init__(self, bduss: str, stoken: str = "") -> None:
        self.bduss = bduss or _cookie_field("BDUSS")
        # 【实测 2026-12-19】上传接口 c/s/uploadPicture 传了 STOKEN 反而判"未登录"，
        # 不传才成功（error_code=1 needlogin）。所以默认不自动带 STOKEN；
        # 若调用方显式传入有效的 STOKEN 才使用。
        self.stoken = stoken or ""
        self._session: requests.Session | None = None
        self._fields: dict | None = None

    # ---------- 会话 ----------

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self) -> None:
        if self._session is not None:
            return
        if not self.bduss:
            raise TiebaAppError("缺少 BDUSS")
        s = requests.Session()
        # 贴吧接口直连更稳：绕过系统代理（实测代理下 tiebac 上传会读超时）
        s.trust_env = False
        s.headers.update(APP_HEADERS)
        s.cookies.set("BDUSS", self.bduss, domain=".baidu.com")
        if self.stoken:
            s.cookies.set("STOKEN", self.stoken, domain=".baidu.com")
        self._session = s

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self.open()
        return self._session

    def _cookies(self) -> dict:
        """请求级显式 cookies（贴吧客户端接口要求显式传参，session jar 不被认可）。"""
        cookies = {"BDUSS": self.bduss}
        if self.stoken:
            cookies["STOKEN"] = self.stoken
        return cookies

    # ---------- 风控字段 ----------

    def get_access_fields(self) -> dict:
        """取发帖所需的风控字段。

        走 aiotieba 登录拿到 z_id / client_id / sample_id / tbs / cuid_galaxy2 /
        c3_aid / android_id，以及用户昵称 show_name。
        这些字段缺失会返回 110001。
        """
        if self._fields is not None:
            return self._fields

        try:
            import asyncio

            import aiotieba
        except ImportError as e:
            raise TiebaAppError(
                "需要 aiotieba 获取登录态字段：pip install aiotieba"
            ) from e

        async def _fetch():
            async with aiotieba.Client(BDUSS=self.bduss, STOKEN=self.stoken) as client:
                # 触发 tbs 初始化
                try:
                    await client.get_self_info()
                except Exception as e:
                    print(f"[app] get_self_info 警告：{type(e).__name__}: {e}")

                # z_id / client_id / sample_id 是发帖必填的风控字段，
                # aiotieba 用私有方法初始化（__init_z_id / __init_client_id / __init_sample_id）
                acc = client.account
                for init_name in (
                    "_Client__init_z_id",
                    "_Client__init_zid",
                    "_Client__init_client_id",
                    "_Client__init_sample_id",
                ):
                    init = getattr(client, init_name, None)
                    if init is None:
                        continue
                    try:
                        await init()
                    except Exception as e:
                        print(f"[app] {init_name} 失败：{type(e).__name__}: {e}")

                show_name = ""
                try:
                    res = await client.get_self_info()
                    show_name = getattr(res, "show_name", "") or ""
                except Exception:
                    pass

                return {
                    # aiotieba 4.9.x 把 z_id 改名成 zid，这里兼容两个版本
                    "z_id": _acc_get(acc, "z_id", "zid"),
                    "client_id": acc.client_id or "",
                    "sample_id": acc.sample_id or "",
                    "tbs": acc.tbs or "",
                    "cuid_galaxy2": acc.cuid_galaxy2 or "",
                    "c3_aid": acc.c3_aid or "",
                    "android_id": acc.android_id or "",
                    "show_name": show_name,
                    "uuid": acc.uuid or "",
                }

        try:
            self._fields = asyncio.run(_fetch())
        except Exception as e:
            raise TiebaAppError(f"获取登录态/风控字段失败：{type(e).__name__}: {e}") from e

        missing = [k for k in ("z_id", "client_id", "sample_id", "tbs") if not self._fields[k]]
        if missing:
            raise TiebaAppError(f"缺少风控字段：{missing}（登录态可能已失效）")
        return self._fields

    # ---------- 图片上传 ----------

    def upload_image(self, image_bytes: bytes, width: int = 0, height: int = 0) -> dict:
        """上传图片到客户端图床，返回 {'pic_id','width','height'}。

        端点：POST https://tiebac.baidu.com/c/s/uploadPicture
        参数要点：resourceId = 图片 MD5 大写；chunk 文件名 = image_<md5>；
                  isFinish=1 表示单次上传完成（不分片）；
                  width/height 必须传真实尺寸（传 0 会被判定异常）。
        """
        if not image_bytes:
            raise TiebaAppError("图片内容为空")
        mime, fname = _guess_image_type(image_bytes)
        md5 = hashlib.md5(image_bytes).hexdigest()
        if width <= 0 or height <= 0:
            width, height = _read_image_size(image_bytes)
        payload = {
            "BDUSS": self.bduss,
            "_client_type": "2",
            "_client_version": TIEBA_CLIENT_VERSION,
            "alt": "json",
            "chunkNo": "1",
            "groupId": "1",
            "height": str(height),
            "isFinish": "1",
            "is_bjh": "0",
            "resourceId": md5.upper(),
            "saveOrigin": "1",
            "support_image": "jepgwebp",
            "width": str(width),
        }
        if self.stoken:
            payload["stoken"] = self.stoken
        files = {"chunk": (f"image_{md5}", image_bytes, mime)}
        try:
            r = self.session.post(
                f"https://{APP_HOST}/c/s/uploadPicture",
                data=payload, files=files, headers=UPLOAD_HEADERS,
                cookies=self._cookies(), timeout=45,
            )
            data = r.json()
        except Exception as e:
            raise TiebaAppError(f"图片上传失败：{type(e).__name__}: {e}") from e

        pic_id = str(data.get("picId") or "")
        if not pic_id:
            code = data.get("error_code")
            msg = data.get("error_msg") or ""
            raise TiebaAppError(
                f"图片上传未返回 picId error_code={code} error_msg={msg!r} raw={str(data)[:200]}"
            )
        info = data.get("picInfo") or {}
        origin = info.get("originPic") or {}
        width = int(origin.get("width") or width)
        height = int(origin.get("height") or height)
        print(f"[app] 图片上传成功 pic_id={pic_id} {width}x{height}")
        return {"pic_id": pic_id, "width": width, "height": height}

    # ---------- 发帖 ----------

    def add_thread(
        self,
        fid: int,
        kw: str,
        title: str,
        content: str,
        pics: list | None = None,
    ) -> dict:
        """客户端发帖（protobuf 协议）。

        【实测 2026-12-19】/c/c/thread/add **只认 protobuf**：
        表单格式（urlencoded）无论字段多齐全都返回 error_code=110001；
        必须用 protobuf 序列化 + ?cmd=309730&format=protobuf 才能发成功。

        pics 为 [{'pic_id','width','height'}] 列表，正文会自动插入
        #(pic,pic_id,宽,高) 标记 —— 客户端服务端会把它解析成真正的图片节点
        （实测帖子页 DOM 里是 <img src="https://tiebapic.baidu.com/forum/pic/item/...">，
        不是文本）。
        """
        f = self.get_access_fields()
        now_ms = int(time.time() * 1000)

        body = content or ""
        if pics:
            tags = [
                f"#(pic,{p['pic_id']},{p.get('width') or 0},{p.get('height') or 0})"
                for p in pics
                if p.get("pic_id")
            ]
            if tags:
                body = body.rstrip() + "\n" + "\n".join(tags)

        try:
            from proto.AddThreadReqIdl_pb2 import AddThreadReqIdl
        except ImportError as e:
            raise TiebaAppError(
                "缺少 protobuf 定义（proto/ 目录）。发帖接口只认 protobuf 格式。"
            ) from e

        msg = AddThreadReqIdl()
        d = msg.data
        cm = d.common

        # —— common 字段（照抄 TiebaDesktop 的 add_thread）——
        cm._client_type = 2
        cm._client_version = TIEBA_CLIENT_VERSION
        cm._client_id = f["client_id"]
        cm._phone_imei = "000000000000000"
        cm._from = "ad_wandoujia"
        cm.cuid = f["cuid_galaxy2"]
        cm._timestamp = now_ms
        cm.model = "PFGM00"
        cm.BDUSS = self.bduss
        cm.tbs = f["tbs"]
        cm.net_type = 1
        cm.subapp_type = "pc"
        cm.pversion = "1.0.3"
        cm._os_version = "12"
        cm.brand = "oppo"
        cm.lego_lib_version = "3.0.0"
        cm.applist = ""
        if self.stoken:
            cm.stoken = self.stoken
        cm.z_id = f["z_id"]
        cm.cuid_galaxy2 = f["cuid_galaxy2"]
        cm.cuid_gid = ""
        cm.c3_aid = f["c3_aid"]
        cm.sample_id = f["sample_id"]
        cm.scr_w = 900
        cm.scr_h = 1600
        cm.scr_dip = 1.5
        cm.q_type = 0
        cm.is_teenager = 0
        cm.sdk_ver = "3.36.0"
        cm.framework_ver = "3340042"
        cm.naws_game_ver = "1030000"
        cm.active_timestamp = now_ms - 86400 * 30 * 1000
        cm.first_install_time = now_ms - 86400 * 30 * 1000
        cm.last_update_time = now_ms - 86400 * 30 * 1000
        cm.event_day = time.strftime("%Y%m%d")
        cm.android_id = f["android_id"]
        cm.cmode = 1
        cm.start_scheme = ""
        cm.start_type = 1
        cm.idfv = "0"
        cm.extra = ""
        cm.user_agent = APP_HEADERS["User-Agent"]
        cm.personalized_rec_switch = 1
        cm.device_score = "0.4"
        cm.package_version = "hybrid-main-pb_1.0.324.1"

        # —— 发帖字段 ——
        d.anonymous = "1"
        d.can_no_forum = "0"
        d.is_feedback = "0"
        d.takephoto_num = "0"
        d.entrance_type = "1"
        d.vcode_tag = "12"
        d.new_vcode = "1"
        d.is_pictxt = "1" if pics else "0"
        d.is_show_bless = 0
        d.call_from = "2"
        d.is_forum_business_account = "0"
        d.is_hide = "0"
        d.is_repost_to_dynamic = "0"
        d.pro_zone = "0"
        d.is_link_thread = "0"
        d.is_xiuxiu_thread = 0
        d.is_article = "0"
        d.private_chat_page_height = 0
        d.private_chat_page_width = 0
        d.activity_product_id = 0
        d.activity_business_id = 0
        d.ext = json.dumps(
            {
                "need_image": 1 if pics else 0,
                "is_hide": 0,
                "need_follow_forum": 0,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        d.content = body
        d.fid = str(fid)
        d.kw = kw
        d.name_show = f["show_name"]
        d.title = title
        d.is_ntitle = "0" if title else "1"

        payload = msg.SerializeToString()

        headers = {
            "User-Agent": APP_HEADERS["User-Agent"],
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "x_bd_data_type": "protobuf",
        }
        try:
            r = self.session.post(
                f"https://{APP_HOST}/c/c/thread/add",
                params={"cmd": "309730", "format": "protobuf"},
                headers=headers,
                files={"data": ("file", payload)},
                cookies=self._cookies(),
                timeout=25,
            )
        except Exception as e:
            raise TiebaAppError(f"发帖请求失败：{type(e).__name__}: {e}") from e

        code, msg_text, tid = _parse_thread_response(r.content)
        if code != 0:
            raise TiebaAppError(
                f"客户端发帖失败 error_code={code} error_msg={msg_text!r}"
            )
        print(f"[app] ✅ 客户端发帖成功 tid={tid}")
        return {"error_code": "0", "data": {"tid": tid, "fname": kw, "fid": str(fid)}}


def _parse_thread_response(raw: bytes) -> tuple[int, str, str]:
    """从 protobuf 响应里解出 (error_code, error_msg, tid)。

    响应结构：AddThreadResIdl { Error error = 1; DataRes_AddThread data = 2; }
    为避免依赖一堆子消息的 pb2 文件，这里手写最小解码：
      field 1 = Error { code(1,varint) / msg(2,string) }
      field 2 = DataRes { tid(2,string) }
    """
    import io as _io

    buf = _io.BytesIO(raw)
    code, msg_text, tid = 0, "", ""

    def _read_varint(buf):
        val, shift = 0, 0
        while True:
            nb = buf.read(1)
            if not nb:
                return val
            b = nb[0]
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val
            shift += 7

    def _skip(buf, wt):
        if wt == 0:
            _read_varint(buf)
        elif wt == 2:
            ln = _read_varint(buf)
            buf.read(ln)
        elif wt == 5:
            buf.read(4)
        elif wt == 1:
            buf.read(8)

    while True:
        b = buf.read(1)
        if not b:
            break
        tag = b[0]
        fn, wt = tag >> 3, tag & 7
        if fn == 1 and wt == 2:
            # Error 子消息
            ln = _read_varint(buf)
            sub = _io.BytesIO(buf.read(ln))
            while True:
                sb = sub.read(1)
                if not sb:
                    break
                stag = sb[0]
                sfn, swt = stag >> 3, stag & 7
                if sfn == 1 and swt == 0:
                    code = _read_varint(sub)
                elif sfn == 2 and swt == 2:
                    sln = _read_varint(sub)
                    msg_text = sub.read(sln).decode("utf-8", "replace")
                else:
                    _skip(sub, swt)
        elif fn == 2 and wt == 2:
            # DataRes 子消息
            ln = _read_varint(buf)
            sub = _io.BytesIO(buf.read(ln))
            while True:
                sb = sub.read(1)
                if not sb:
                    break
                stag = sb[0]
                sfn, swt = stag >> 3, stag & 7
                if sfn == 2 and swt == 2:
                    sln = _read_varint(sub)
                    tid = sub.read(sln).decode("utf-8", "replace")
                else:
                    _skip(sub, swt)
        else:
            _skip(buf, wt)

    return code, msg_text, tid


def download_and_upload(url: str, client: TiebaAppClient) -> dict | None:
    """下载源站图片并上传到客户端图床。失败返回 None。"""
    try:
        r = requests.get(url, timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        })
        if r.status_code != 200 or not r.content:
            print(f"[app] 图片下载失败 status={r.status_code}")
            return None
        # 源站常有防盗链：若拿到的是 HTML 错误页则放弃
        if r.content[:15].lower().startswith(b"<!doctype html"):
            print(f"[app] 图片被防盗链拦截（返回 HTML）")
            return None
        return client.upload_image(r.content)
    except Exception as e:
        print(f"[app] 图片下载异常：{type(e).__name__}: {e}")
        return None
