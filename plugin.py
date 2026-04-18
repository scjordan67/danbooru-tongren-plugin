"""
同人图插件 (Danbooru) —— 适配 MaiBot / 麦麦 Bot
================================================

功能
----
* /tongren 或 /tr 命令：从 Danbooru 搜索同人图
    - 支持英文 tag 直接检索（hatsune_miku、original …）
    - 支持中文自动翻译为 Danbooru tag（经 LLM）
    - 支持数量参数（/tr 3 miku）
    - 支持 rating 命令级覆盖（rating:safe / questionable / explicit）
* LLM Action：由麦麦在对话上下文中自行决定是否搜图

安全
----
* 三档 rating 开关：allow_safe / allow_questionable / allow_explicit
* 默认仅 allow_safe=true，其他关闭（R18 默认关闭）
* config 预留 Danbooru login + api_key；留空即匿名（匿名仅限 2 tag 且无 R18）

参考逻辑：saberlights/lolicon-setu-plugin
作者：Shao Chi
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import time
from typing import Dict, List, Optional, Tuple, Type

import httpx

from src.plugin_system import (  # type: ignore
    ActionActivationType,
    BaseAction,
    BaseCommand,
    BasePlugin,
    ComponentInfo,
    register_plugin,
)
from src.plugin_system.apis import llm_api, send_api  # type: ignore
from src.plugin_system.base.config_types import ConfigField  # type: ignore

logger = logging.getLogger(__name__)

# ============================================================
# 常量
# ============================================================

DANBOORU_BASE_DEFAULT = "https://danbooru.donmai.us"

DEFAULT_UA = (
    "Mozilla/5.0 (compatible; MaiBot-Tongren-Plugin/1.0; "
    "+https://github.com/scjordan67/danbooru-tongren-plugin)"
)

RATING_LABEL = {
    "g": "general 一般",
    "s": "sensitive 轻微",
    "q": "questionable 可疑",
    "e": "explicit R18",
}

# 进程内缓存
_TRANSLATE_CACHE: Dict[str, str]  = {}
_COOLDOWN:        Dict[str, float] = {}


# ============================================================
# Danbooru 客户端
# ============================================================

_EN_TAG_RE   = re.compile(r"^[A-Za-z0-9_\-:.()]+$")
_CHINESE_RE  = re.compile(r"[\u4e00-\u9fff]")


def is_english_tag(token: str) -> bool:
    return bool(_EN_TAG_RE.match(token))


def contains_chinese(s: str) -> bool:
    return bool(_CHINESE_RE.search(s))


def build_rating_filter(
    allow_safe: bool,
    allow_questionable: bool,
    allow_explicit: bool,
) -> Optional[str]:
    """依据三档开关构造 Danbooru 的 rating 过滤片段。全允许时返回 None。"""
    ratings: List[str] = []
    if allow_safe:
        ratings.extend(["g", "s"])
    if allow_questionable:
        ratings.append("q")
    if allow_explicit:
        ratings.append("e")
    if not ratings:
        return None
    if set(ratings) == {"g", "s", "q", "e"}:
        return None
    return "rating:" + ",".join(ratings)


async def danbooru_search(
    client: httpx.AsyncClient,
    tags: List[str],
    *,
    base_url: str,
    limit: int = 20,
    login: Optional[str] = None,
    api_key: Optional[str] = None,
    random_order: bool = True,
) -> List[dict]:
    """调用 Danbooru posts.json 搜索图片元数据。"""
    params: Dict[str, object] = {
        "tags":  " ".join(tags),
        "limit": max(1, min(limit, 200)),
    }
    if random_order:
        params["random"] = "true"
    if login and api_key:
        params["login"]   = login
        params["api_key"] = api_key

    url = base_url.rstrip("/") + "/posts.json"
    resp = await client.get(
        url,
        params=params,
        headers={"User-Agent": DEFAULT_UA, "Accept": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and "posts" in data:
        data = data["posts"]
    if not isinstance(data, list):
        return []
    return data


def apply_image_proxy(url: str, image_proxy: Optional[str]) -> str:
    """把图片原始 URL 的主机替换成 image_proxy 中的主机（若配置）。"""
    if not url or not image_proxy:
        return url
    try:
        from urllib.parse import urlparse, urlunparse
        proxy_parsed = urlparse(image_proxy if "://" in image_proxy else f"https://{image_proxy}")
        orig_parsed  = urlparse(url)
        return urlunparse((
            proxy_parsed.scheme or orig_parsed.scheme,
            proxy_parsed.netloc or proxy_parsed.path,
            orig_parsed.path,
            orig_parsed.params,
            orig_parsed.query,
            orig_parsed.fragment,
        ))
    except Exception:
        return url


async def download_image(
    client: httpx.AsyncClient,
    url: str,
    *,
    referer: str,
    image_proxy: Optional[str] = None,
) -> Optional[str]:
    """下载 URL 并转为 base64 字符串。支持通过 image_proxy 替换主机。"""
    try:
        fetch_url = apply_image_proxy(url, image_proxy)
        resp = await client.get(
            fetch_url,
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer":    referer,
            },
        )
        resp.raise_for_status()
        return base64.b64encode(resp.content).decode("ascii")
    except Exception as exc:
        logger.warning(f"下载图片失败 {url}: {exc}")
        return None


def pick_image_url(post: dict, prefer: str = "large") -> Optional[str]:
    """根据偏好尺寸选取图片 URL，回退顺序：prefer → large → original → preview。"""
    chain = {
        "original": ["file_url", "large_file_url", "preview_file_url"],
        "large":    ["large_file_url", "file_url", "preview_file_url"],
        "preview":  ["preview_file_url", "large_file_url", "file_url"],
    }.get(prefer, ["large_file_url", "file_url", "preview_file_url"])
    for key in chain:
        u = post.get(key)
        if u:
            return u
    return None


def format_post_caption(post: dict, base_url: str) -> str:
    """将 Danbooru post 元数据拼成展示文本。"""
    pid     = post.get("id")
    rating  = post.get("rating", "?")
    artist  = (post.get("tag_string_artist")    or "").replace(" ", ", ")
    chars   = (post.get("tag_string_character") or "").replace(" ", ", ")
    copyr   = (post.get("tag_string_copyright") or "").replace(" ", ", ")
    src     = post.get("source") or ""
    w, h    = post.get("image_width"), post.get("image_height")

    lines: List[str] = [f"🎨 Danbooru #{pid}"]
    if copyr:
        lines.append(f"📚 作品：{copyr}")
    if chars:
        lines.append(f"👤 角色：{chars}")
    if artist:
        lines.append(f"✍️ 画师：{artist}")
    lines.append(f"🏷️ 分级：{RATING_LABEL.get(rating, rating)}")
    if w and h:
        lines.append(f"📐 尺寸：{w} × {h}")
    if src:
        lines.append(f"🔗 源站：{src}")
    lines.append(f"🌐 详情：{base_url.rstrip('/')}/posts/{pid}")
    return "\n".join(lines)


# ============================================================
# 中文 → Danbooru tag 翻译（LLM）
# ============================================================

async def translate_chinese_to_tags(chinese_query: str) -> List[str]:
    """调用 LLM 把中文转为 Danbooru 英文 tag 列表。失败返回 []。"""
    key = chinese_query.strip()
    if not key:
        return []
    if key in _TRANSLATE_CACHE:
        return _TRANSLATE_CACHE[key].split()

    try:
        models = llm_api.get_available_models()
        if not models:
            return []
        model_key = next(
            (k for k in ("utils", "replyer") if k in models),
            next(iter(models)),
        )
        prompt = (
            "你是 Danbooru 图库 tag 翻译器。用户会输入一段中文，"
            "内容可能是动漫角色名、作品名或其他二次元词汇。\n"
            "请将其转换为 Danbooru 常用英文 tag：\n"
            "1. 多个 tag 之间用空格分隔\n"
            "2. 每个 tag 内部用下划线连接 (例 hatsune_miku)\n"
            "3. 全部小写，仅使用 ASCII\n"
            "4. 角色名优先给出 Danbooru 该角色通用 tag\n"
            "5. 作品名使用该作品的 copyright tag\n"
            "6. 只输出 tag，不要任何解释、引号或标点\n\n"
            f"输入：{chinese_query}\n"
            "输出："
        )
        ok, text, _, _ = await llm_api.generate_with_model(
            prompt=prompt,
            model_config=models[model_key],
            request_type="plugin.tongren_translate",
        )
        if not ok or not text:
            return []
        tags = [t.strip().lower() for t in text.strip().split() if t.strip()]
        tags = [t for t in tags if _EN_TAG_RE.match(t)]
        if tags:
            _TRANSLATE_CACHE[key] = " ".join(tags)
        return tags
    except Exception as exc:
        logger.warning(f"中文 tag 翻译失败: {exc}")
        return []


# ============================================================
# 命令参数解析
# ============================================================

_NUM_RE    = re.compile(r"^\d+$")
_RATING_RE = re.compile(r"^rating:(g|s|q|e|safe|questionable|explicit)$", re.I)


def parse_command_args(raw: str) -> Tuple[int, List[str], List[str], Optional[str]]:
    """解析命令参数 → (数量, 英文 tag 列表, 中文片段列表, rating 覆盖)。"""
    tokens = raw.strip().split()
    count           = 0
    en_tags:  List[str] = []
    zh_parts: List[str] = []
    rating_override: Optional[str] = None

    for tok in tokens:
        m = _RATING_RE.match(tok)
        if m:
            r = m.group(1).lower()
            rating_override = {"safe": "g", "questionable": "q", "explicit": "e"}.get(r, r)
            continue
        if _NUM_RE.match(tok) and count == 0:
            count = int(tok)
            continue
        if contains_chinese(tok):
            zh_parts.append(tok)
        elif is_english_tag(tok):
            en_tags.append(tok.lower())
        else:
            cleaned = re.sub(r"[^A-Za-z0-9_\-:.()]", "_", tok).strip("_")
            if cleaned:
                en_tags.append(cleaned.lower())

    return count, en_tags, zh_parts, rating_override


HELP_TEXT = (
    "📖 同人图插件使用说明\n"
    "────────────────\n"
    "命令：/tongren 或 /tr [数量] [tag ...]\n\n"
    "示例：\n"
    "  /tongren hatsune_miku       —— 一张初音图\n"
    "  /tr 3 初音未来               —— 3 张（中文自动翻译）\n"
    "  /tr 原神 可莉                —— 中文组合\n"
    "  /tr miku rating:safe         —— 临时收紧到 safe\n"
    "  /tr 2 blue_archive 1girl     —— 多 tag 组合\n\n"
    "rating 配置项（默认关闭 R18）：\n"
    "  allow_safe          默认 true\n"
    "  allow_questionable  默认 false\n"
    "  allow_explicit      默认 false\n\n"
    "命令级覆盖仅能收紧，无法突破配置上限。\n"
    "匿名模式（未填 login+api_key）最多 2 个 tag 且无法搜 R18。"
)


# ============================================================
# 核心搜索流程（Command / Action 共用）
# ============================================================

async def perform_search(
    get_config,
    args_raw: str,
    *,
    sender,
    chat_id: str,
    skip_cooldown: bool = False,
) -> Tuple[bool, str]:
    """
    公共搜索 + 发送流程。
    * get_config: 类似 self.get_config 的函数。
    * sender: 异步对象，实现 send_text(text) / send_image(base64)。
    * chat_id: 冷却键。
    返回 (成功?, 说明)。
    """
    cooldown = int(get_config("features.cooldown_seconds", 10))
    now = time.time()
    if (not skip_cooldown) and cooldown > 0:
        last = _COOLDOWN.get(chat_id, 0.0)
        if (now - last) < cooldown:
            remain = int(cooldown - (now - last))
            await sender.send_text(f"⏳ 搜图冷却中，请 {remain}s 后再来。")
            return True, "cooldown"

    count, en_tags, zh_parts, rating_override = parse_command_args(args_raw)

    max_per     = int(get_config("features.max_per_request", 10))
    default_num = int(get_config("features.default_num", 1))
    if count <= 0:
        count = default_num
    count = max(1, min(count, max_per))

    # 中文翻译
    if zh_parts:
        zh_query = " ".join(zh_parts)
        translated = await translate_chinese_to_tags(zh_query)
        if translated:
            en_tags.extend(translated)
            await sender.send_text(f"🈶 中文识别：「{zh_query}」→ {' '.join(translated)}")
        else:
            await sender.send_text(f"⚠️ 无法识别中文 tag「{zh_query}」，已忽略")

    # rating
    allow_safe = bool(get_config("features.allow_safe", True))
    allow_q    = bool(get_config("features.allow_questionable", False))
    allow_exp  = bool(get_config("features.allow_explicit", False))
    if rating_override == "g":
        allow_q, allow_exp = False, False
    elif rating_override == "q":
        if not allow_q:
            await sender.send_text("⚠️ 当前配置未允许 questionable，已回退。")
        allow_exp = False
    elif rating_override == "e":
        if not allow_exp:
            await sender.send_text("⚠️ 当前配置未允许 explicit (R18)，已回退。")
            allow_q, allow_exp = False, False

    # 全部 rating 都被关闭 → 拒绝搜索（而不是退化成"全都能看"）
    if not (allow_safe or allow_q or allow_exp):
        await sender.send_text(
            "⚠️ 当前配置中三档 rating (safe / questionable / explicit) 全部关闭，"
            "没有任何内容可以返回。请在 config.toml 里至少启用 allow_safe。"
        )
        return True, "all rating disabled"

    rating_filter = build_rating_filter(allow_safe, allow_q, allow_exp)

    # 凭证
    login_val   = get_config("auth.login", "") or ""
    api_key_val = get_config("auth.api_key", "") or ""
    login   = str(login_val).strip()   or None
    api_key = str(api_key_val).strip() or None

    # 拼装 tag
    search_tags = list(dict.fromkeys(en_tags))  # 去重保序
    if rating_filter and rating_filter not in search_tags:
        search_tags.append(rating_filter)

    if not (login and api_key) and len(search_tags) > 2:
        kept, dropped = search_tags[:2], search_tags[2:]
        await sender.send_text(
            f"⚠️ 匿名模式仅支持 2 tag，已使用：{' '.join(kept)}；"
            f"忽略：{' '.join(dropped)}。"
            f"填写 config 中的 login+api_key 可解除限制。"
        )
        search_tags = kept

    if not search_tags:
        await sender.send_text("⚠️ 没有可用的 tag，请提供搜索词或输入 /tongren help 查看帮助。")
        return True, "empty tags"

    prefer_size  = str(get_config("features.prefer_size", "large"))
    api_timeout  = float(get_config("features.api_timeout", 20.0))
    show_caption = bool(get_config("features.show_caption", True))

    # 网络选项
    base_url    = str(get_config("network.api_base_url", DANBOORU_BASE_DEFAULT)).strip() or DANBOORU_BASE_DEFAULT
    proxy_raw   = str(get_config("network.proxy", "") or "").strip()
    image_proxy = str(get_config("network.image_proxy", "") or "").strip() or None
    client_kwargs: Dict[str, object] = {"timeout": api_timeout, "follow_redirects": True}
    if proxy_raw:
        # httpx 0.26+ 用 proxy=...；旧版本用 proxies={"all://": ...}
        try:
            client_kwargs["proxy"] = proxy_raw
        except Exception:
            client_kwargs["proxies"] = {"all://": proxy_raw}

    async with httpx.AsyncClient(**client_kwargs) as client:
        try:
            posts = await danbooru_search(
                client,
                search_tags,
                base_url=base_url,
                limit=max(count * 4, 20),
                login=login,
                api_key=api_key,
                random_order=True,
            )
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            hint = ""
            if code == 403:
                hint = (
                    "\n💡 403 通常是 Danbooru 的 Cloudflare 拦截了你所在的网络。"
                    "可在 config.toml 的 [network] 段设置 proxy（如 "
                    "http://127.0.0.1:7890），或改用镜像站的 api_base_url。"
                )
            elif code == 422:
                hint = "\n💡 422 多半是 tag 太多触发匿名限制，或者 tag 拼写有误。"
            elif code == 429:
                hint = "\n💡 429 触发限流，稍等一会再试或加长 cooldown_seconds。"
            await sender.send_text(f"❌ Danbooru 返回错误：HTTP {code}{hint}")
            return False, f"http {code}"
        except httpx.TimeoutException:
            await sender.send_text("❌ Danbooru 请求超时，请检查网络或 [network] 里的 proxy 配置。")
            return False, "timeout"
        except Exception as exc:
            await sender.send_text(f"❌ 请求 Danbooru 失败：{exc}")
            return False, str(exc)

        usable = [p for p in posts if pick_image_url(p, prefer_size)]
        if not usable:
            await sender.send_text(
                f"🔍 没找到匹配「{' '.join(search_tags)}」的图片，换个 tag 试试？"
            )
            return True, "no results"

        random.shuffle(usable)
        chosen = usable[:count]
        _COOLDOWN[chat_id] = time.time()

        success = fail = 0
        for post in chosen:
            url = pick_image_url(post, prefer_size)
            if not url:
                fail += 1
                continue
            b64 = await download_image(client, url, referer=base_url, image_proxy=image_proxy)
            if not b64:
                fail += 1
                continue
            if show_caption:
                try:
                    await sender.send_text(format_post_caption(post, base_url))
                except Exception:
                    pass
            ok = False
            try:
                ok = await sender.send_image(b64)
            except Exception as exc:
                logger.warning(f"send_image 失败: {exc}")
            if ok is not False:  # None / True 都视为成功
                success += 1
            else:
                fail += 1

        if success == 0:
            await sender.send_text("❌ 图片全部下载或发送失败，请稍后重试。")
            return False, "all failed"
        if fail > 0:
            await sender.send_text(f"✅ 已发送 {success} 张，{fail} 张失败。")
        return True, f"sent {success}"


# ============================================================
# 上下文工具 —— 兼容不同版本 MaiBot 的 message 结构
# ============================================================

def _extract_chat_id(self_obj) -> str:
    """从 Command / Action 实例里尽力抽取一个稳定的 chat id（用于冷却键）。"""
    for path in (
        lambda: self_obj.message.chat_stream.stream_id,
        lambda: self_obj.message.chat_id,
        lambda: self_obj.message.message_info.message_stream.stream_id,
        lambda: self_obj.chat_stream.stream_id,
        lambda: self_obj.action_message.get("chat_id"),
    ):
        try:
            v = path()
            if v:
                return str(v)
        except Exception:
            continue
    return "global"


def _extract_raw_text(self_obj) -> str:
    """尽力取到用户原始消息文本。"""
    for path in (
        lambda: self_obj.message.processed_plain_text,
        lambda: self_obj.message.raw_message,
        lambda: self_obj.action_message.get("processed_plain_text"),
    ):
        try:
            v = path()
            if isinstance(v, str) and v:
                return v
        except Exception:
            continue
    return ""


# ============================================================
# 命令组件 /tongren /tr
# ============================================================

class TongrenCommand(BaseCommand):
    """/tongren 或 /tr —— 搜索并发送同人图。"""

    command_name        = "tongren_search"
    command_description = "从 Danbooru 搜索并发送同人图（中英文 tag 皆可）"
    command_pattern     = r"^[/！!](?:tongren|tr)(?:\s+(?P<args>.+))?$"

    async def execute(self) -> Tuple[bool, Optional[str], bool]:
        try:
            args_raw: str = ""
            # 优先从 matched_groups 拿
            try:
                mg = getattr(self, "matched_groups", None) or {}
                args_raw = (mg.get("args") or "").strip()
            except Exception:
                args_raw = ""

            # fallback: 从原消息文本里再抠一次
            if not args_raw:
                raw_text = _extract_raw_text(self).strip()
                m = re.match(r"^[/！!](?:tongren|tr)(?:\s+(.+))?$", raw_text, re.I)
                if m and m.group(1):
                    args_raw = m.group(1).strip()

            if args_raw.lower() in ("help", "帮助", "?", "？"):
                await self.send_text(HELP_TEXT)
                return True, None, True

            if not args_raw:
                await self.send_text(HELP_TEXT)
                return True, None, True

            chat_id = _extract_chat_id(self)
            ok, note = await perform_search(
                self.get_config,
                args_raw,
                sender=self,
                chat_id=chat_id,
            )
            return ok, note if not ok else None, True
        except Exception as exc:
            logger.error(f"/tongren 命令执行失败: {exc}", exc_info=True)
            try:
                await self.send_text(f"❌ 同人图插件执行出错：{exc}")
            except Exception:
                pass
            return False, str(exc), True


# ============================================================
# Action 组件：由 LLM 在对话中决定是否搜图
# ============================================================

class TongrenAction(BaseAction):
    """让麦麦在对话里自己决定要不要搜同人图。"""

    action_name = "tongren_auto"
    action_description = (
        "当用户在聊天中表达出想看动漫角色 / 作品的同人插画、立绘、"
        "二次元美图等需求时，使用此动作从 Danbooru 搜索并发送一张对应的图。"
    )

    # 完全交 LLM 判断：只要此 action 进入候选池就靠 LLM 决策
    activation_type  = ActionActivationType.LLM_JUDGE if hasattr(ActionActivationType, "LLM_JUDGE") \
                       else ActionActivationType.ALWAYS
    associated_types = ["text", "image"]
    parallel_action  = False

    # 描述给 LLM 的参数契约
    action_parameters = {
        "query": "要搜索的关键词：可以是中文角色/作品名（如“初音未来”“原神”“可莉”）或 Danbooru 英文 tag（如 hatsune_miku、blue_archive）。多个关键词空格分隔。",
        "count": "要返回的图片数量，1-5 之间的整数，默认 1。",
    }

    action_require = [
        "用户明确表达想看某角色 / 作品的同人图、插画、立绘、二次元图片",
        "用户说“来张图”“来点图”“看看 XX 的图” 这类请求",
        "对话里有清晰的搜索目标，而不是泛泛的闲聊",
        "⚠️ 如果用户明显在索要色情/R18 内容，除非 config 开启 allow_explicit，否则不要选择此动作",
    ]

    async def execute(self) -> Tuple[bool, str]:
        try:
            data = getattr(self, "action_data", None) or {}
            query = str(data.get("query", "")).strip()
            count_v = data.get("count", 1)

            # fallback：直接从消息文本里抽关键词
            if not query:
                raw = _extract_raw_text(self).strip()
                # 去掉常见触发词保留搜索词
                raw = re.sub(r"(来[一几]?[张点幅]|看看|想看|给我|发[一几]?张|图[片呗吗]?)", " ", raw)
                query = raw.strip()

            if not query:
                return False, "未识别出搜索词"

            try:
                count = int(count_v)
            except Exception:
                count = 1
            count = max(1, min(count, 5))

            args_raw = f"{count} {query}"

            chat_id = _extract_chat_id(self)
            ok, note = await perform_search(
                self.get_config,
                args_raw,
                sender=self,
                chat_id=chat_id,
            )

            # 记入 prompt 上下文，方便麦麦之后对话中引用
            try:
                await self.store_action_info(
                    action_build_into_prompt=True,
                    action_prompt_display=f"[已搜索同人图] query={query}, count={count}, 结果={note}",
                    action_done=True,
                )
            except Exception:
                pass

            return ok, note
        except Exception as exc:
            logger.error(f"TongrenAction 执行失败: {exc}", exc_info=True)
            return False, f"执行出错：{exc}"


# ============================================================
# 插件主类
# ============================================================

@register_plugin
class TongrenPlugin(BasePlugin):
    """同人图 (Danbooru) 插件主类。"""

    plugin_name          = "tongren_plugin"
    enable_plugin        = True
    dependencies:        list = []
    python_dependencies: list = ["httpx"]
    config_file_name     = "config.toml"

    config_section_descriptions = {
        "plugin":   "插件基本设置",
        "features": "搜图行为（rating、数量、冷却、图片偏好等）",
        "network":  "网络选项：代理 / 镜像站 / 图片反代（国内用户遇到 403 必看）",
        "auth":     "Danbooru 账号凭证（可选，填写后可突破匿名限制）",
    }

    config_schema = {
        "plugin": {
            "enabled": ConfigField(
                type=bool, default=True,
                description="是否启用同人图插件",
            ),
            "enable_command": ConfigField(
                type=bool, default=True,
                description="是否启用 /tongren /tr 命令组件",
            ),
            "enable_action": ConfigField(
                type=bool, default=True,
                description="是否启用 LLM 自动搜图 Action（让麦麦自己决定是否搜图）",
            ),
        },
        "features": {
            "allow_safe": ConfigField(
                type=bool, default=True,
                description="是否允许 safe (general + sensitive) 分级",
            ),
            "allow_questionable": ConfigField(
                type=bool, default=False,
                description="是否允许 questionable 分级（边缘内容，默认关闭）",
            ),
            "allow_explicit": ConfigField(
                type=bool, default=False,
                description="是否允许 explicit 分级（R18，默认关闭）⚠️",
            ),
            "default_num": ConfigField(
                type=int, default=1,
                description="用户未指定数量时默认返回几张",
                example=1,
            ),
            "max_per_request": ConfigField(
                type=int, default=10,
                description="单次请求最多返回图片数上限（1-10）",
                example=10,
            ),
            "cooldown_seconds": ConfigField(
                type=int, default=10,
                description="同一聊天的搜图冷却秒数，0 表示无冷却",
                example=10,
            ),
            "api_timeout": ConfigField(
                type=float, default=20.0,
                description="Danbooru API 超时秒数",
                example=20.0,
            ),
            "prefer_size": ConfigField(
                type=str, default="large",
                description="首选图片尺寸：original=原图，large=大图，preview=预览图",
                choices=["original", "large", "preview"],
            ),
            "show_caption": ConfigField(
                type=bool, default=True,
                description="发送图片前是否附上作品信息（作者、角色、分级、链接）",
            ),
        },
        "network": {
            "api_base_url": ConfigField(
                type=str, default="https://danbooru.donmai.us",
                description="Danbooru API 根地址；如有反代或镜像可改此项",
                example="https://danbooru.donmai.us",
            ),
            "proxy": ConfigField(
                type=str, default="",
                description="HTTP/SOCKS 代理地址（为空 = 直连）。示例：http://127.0.0.1:7890 或 socks5://127.0.0.1:1080",
                example="",
            ),
            "image_proxy": ConfigField(
                type=str, default="",
                description="图片反代主机。留空 = 直接走 Danbooru 原图域名；填写后图片 URL 的主机会被替换（保留路径和参数）。示例：cdn.donmai.us 或 你自己的反代域名",
                example="",
            ),
        },
        "auth": {
            "login": ConfigField(
                type=str, default="",
                description="Danbooru 用户名（留空走匿名；填写后可突破 2-tag 限制 / 访问 R18）",
                example="",
            ),
            "api_key": ConfigField(
                type=str, default="",
                description="Danbooru API Key（在 Danbooru 网站 My Account → API Key 生成）",
                example="",
            ),
        },
    }

    def get_plugin_components(self) -> List[Tuple[ComponentInfo, Type]]:
        components: List[Tuple[ComponentInfo, Type]] = []
        if self.get_config("plugin.enable_command", True):
            components.append((TongrenCommand.get_command_info(), TongrenCommand))
        if self.get_config("plugin.enable_action", True):
            components.append((TongrenAction.get_action_info(), TongrenAction))
        return components
