"""站内读原文：把网页正文抽出来（纯标准库，不跳浏览器）。

为什么不用现成的 readability 库：项目铁律是纯标准库，单文件 exe 里塞不进 lxml。
这里的取舍是**够用就好**——按块（p/h2/h3/li/blockquote）收集文字、丢掉导航与脚本，
再按长度过滤掉「分享」「版权」这类噪声块。抽不全时如实说，并给「在浏览器打开」的退路。
"""

from __future__ import annotations

import html
import ipaddress
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
MAX_BYTES = 3_000_000
SKIP_TAGS = {"script", "style", "nav", "header", "footer", "aside", "form",
             "noscript", "svg", "iframe", "figcaption", "time"}
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "td"}
# 常见噪声块：整块都是这些内容就丢掉
JUNK = re.compile(r"^(分享|转载|版权|©|关注我们|点击|订阅|广告|上一篇|下一篇|相关阅读|"
                  r"Read more|Share|Subscribe|Sign up|Cookie|Accept)", re.I)

# 嵌在正文里的按钮/工具文字（arXiv 那种页面特别多），命中就抹掉
NOISE = re.compile(
    r"(View\s+a\s+PDF\s+of\s+the\s+paper.*?(?=View\s+PDF|HTML\s*\(|$)"
    r"|View\s+PDF\s*HTML\s*\(experimental\)"
    r"|View\s+PDF|HTML\s*\(experimental\)"
    r"|Report\s+issue\s+for\s+preceding\s+element"
    r"|Cite\s+as\s*:?|Submission\s+history|Bibliographic\s+Explorer"
    r"|Code,\s*Data\s+and\s+Media\s+Associated\s+with\s+this\s+Article"
    r"|Bookmark\s*$)", re.I)

# 元信息行：`(or arXiv:2612.06321v1 [cs.CL] for this version)` 这类
META = re.compile(r"^(\(or\s+arXiv|Submitted\s+on|Subjects\s*:|Comments\s*:|"
                  r"Journal\s+reference\s*:|Cite\s+as\s*:|DOI\s*:|License\s*:|"
                  r"https?://(dx\.)?doi\.org/|From:\s+\w)", re.I)
META_MORE = re.compile(r"(arXiv-issued DOI|Focus to learn more|DataCite|"
                       r"\[view email\]|Full-text links|Toggle|\(What is )", re.I)

# 导航类块（arXiv 侧栏那些）：分类跳转、开关、配套工具
NAVISH = re.compile(r"^(\w{2,4}\.\w{2}\s+new\s*\||new\s*\|\s*recent|recent\s*\||Toggle|"
                    r"Change\s+to\s+browse\s+by|Connected\s+Papers|Look\s+up|Back\s+to\s+top|"
                    r"Skip\s+to|Help\s*\|)", re.I)

# 分类面包屑：`Computer Science > Computation and Language`
CRUMB = re.compile(r"^[A-Z][\w .&/-]{2,40}\s*>\s*[\w ,.&/-]{2,60}$")


def _clean(text: str) -> str:
    text = NOISE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.title = ""
        self._buf: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_body = False
        self._main_depth = 0      # 进入 <article>/<main> 的层数
        self._seen_main = False

    # ---- 收集
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
        elif tag == "body":
            self._in_body = True
        if tag in ("article", "main"):
            self._main_depth += 1
            self._seen_main = True
            self._flush()
        if tag in SKIP_TAGS:
            self._skip += 1
        if tag in BLOCK_TAGS and not self._skip:
            self._flush()

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        if tag in ("article", "main") and self._main_depth:
            self._main_depth -= 1
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag in BLOCK_TAGS and not self._skip:
            self._flush()

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        if data.strip():
            self._buf.append(data)

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf.clear()
        text = re.sub(r"<[^>]{1,300}>", " ", text)     # 有些站把 HTML 当文本嵌进来（还可能很长）
        text = _clean(text)
        if (len(text) < 40 or JUNK.search(text) or CRUMB.match(text)
                or META.match(text) or META_MORE.search(text)
                or NAVISH.match(text) or text.count("|") >= 2):
            return
        if self._main_depth or not self._seen_main:
            self.blocks.append(text)


# 这几个段 Python 的 ipaddress 会算成 is_private，但它们**不是内网**：
# 2001::/23 = IETF 协议分配（含 Teredo 2001::/32）；64:ff9b::/96 = NAT64。
# 实测踩过：newrepublic.com 解析出 2001::67e2:f663（Teredo），整个域名被误判成内网，
# 同一个链接有时能读有时读不了（取决于 DNS 这次给不给 AAAA 记录）。
_SKIP_NETS = (ipaddress.ip_network("2001::/23"), ipaddress.ip_network("64:ff9b::/96"))


def _ip_ok(ip) -> bool:
    """这个地址能不能直连：不是本机 / 内网 / 保留 / 组播。

    协议分配段（Teredo 等）算"可直连"——它们不是内网，不该因为解析到它就拦住整个域名；
    真连不上是另一回事（连接会失败）。
    """
    for net in _SKIP_NETS:
        if ip.version == net.version and ip in net:
            return True
    # 100.64/10 是运营商级 NAT 段：不是"公网"，但 is_private 也不认它，单独挡
    if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


_FIG_SKIP = re.compile(r"(logo|icon|avatar|badge|button|sprite|qr|pixel|tracker|\.svg$)", re.I)


def first_image(url: str, timeout: float = 20) -> str:
    """取页面里第一张"像插图"的图：优先 <figure><img>，其次任意 img。

    arXiv HTML 的图都是 `<figure><img src="/html/2612.xxxxx/fig1.png">`，
    拿它当封面比什么都不显示强；没有就返回空串。
    """
    import urllib.parse as _up
    parts = _up.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not _safe_host(host):
        return ""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(min(MAX_BYTES, 400_000))
            ctype = r.headers.get("Content-Type", "")
    except Exception:  # noqa: BLE001
        return ""
    if "html" not in (ctype or "").lower() and "<html" not in raw[:2000].decode("utf-8", "replace").lower():
        return ""
    text = _decode(raw, ctype)
    cands = re.findall(r"<figure[^>]*>.*?<img[^>]+?src=[\"']([^\"']+)[\"']", text, re.I | re.S)
    if not cands:
        cands = re.findall(r"<img[^>]+?src=[\"']([^\"']+)[\"']", text, re.I)
    for src in cands:
        if _FIG_SKIP.search(src):
            continue
        if src.startswith("//"):
            return "https:" + src
        if src.startswith("/"):
            return f"{parts.scheme}://{host}{src}"
        if src.startswith("http"):
            return src
        return _up.urljoin(url, src)      # arXiv 的图是相对路径（2612.xxx/cases.png）
    return ""


def _safe_host(host: str) -> bool:
    """只让公网地址出去：挡掉 localhost / 内网 / 保留段（防 SSRF）。

    判定口径：**一个可用地址就够了**；只要出现真正的内网/本机地址就整条拒绝
    （防域名同时解析到公网和内网的名字）。
    """
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    usable = False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not _ip_ok(ip):
            return False
        usable = True
    return usable


def _decode(raw: bytes, ctype: str) -> str:
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    cands = [m.group(1)] if m else []
    cands += ["utf-8", "gb18030", "big5"]
    head = raw[:3000].decode("ascii", "ignore")
    m2 = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if m2:
        cands.insert(0, m2.group(1))
    for c in cands:
        try:
            return raw.decode(c, "replace")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def extract(url: str, timeout: float = 15.0) -> dict:
    """返回 {ok, url, site, title, paras[], chars, error}。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return {"ok": False, "error": "链接格式不对", "url": url}
    if parts.scheme not in ("http", "https"):
        return {"ok": False, "error": "只支持 http/https", "url": url}
    if not _safe_host(parts.hostname or ""):
        return {"ok": False, "error": "这个地址指向内网或本机，不读", "url": url}
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_BYTES)
            ctype = r.headers.get("Content-Type", "")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}：取不到页面", "url": url}
    if "pdf" in ctype.lower() or url.lower().endswith(".pdf"):
        return {"ok": False, "error": "这是 PDF，站内读不了", "url": url}

    parser = _Extractor()
    try:
        parser.feed(_decode(raw, ctype))
        parser.close()
    except Exception:  # noqa: BLE001  坏 HTML 不许炸
        pass
    paras = parser.blocks

    # 站点尾注（arXivLabs / 隐私声明之类）出现就截断
    for _j, _p in enumerate(paras):
        if re.search(r"arXivLabs|arXiv is a free|Privacy Policy|Terms of Use", _p, re.I):
            paras = paras[:_j]
            break
    for _i, _p in enumerate(paras):
        if re.match(r"^(Abstract|摘要)[:：\s]", _p, re.I) or _p.lower().startswith("abstract"):
            paras = paras[_i:]
            break
    if not paras:
        return {"ok": False, "error": "没抽出正文（可能是纯 JS 渲染的页面）", "url": url}
    # 太短说明只抓到导航/版权
    total = sum(len(p) for p in paras)
    if total < 200:
        return {"ok": False, "error": f"只抓到 {total} 字，像是导航栏", "url": url}
    return {
        "ok": True, "url": url,
        "site": parts.hostname or "",
        "title": html.unescape(re.sub(r"\s+", " ", parser.title)).strip()[:120],
        "paras": paras[:200],
        "chars": total,
        "error": "",
    }
