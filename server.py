"""OCS 题库服务：把脚本的搜题请求转给 AI，返回脚本能精确匹配的答案。

端点：
  POST   /solve          脚本调用
  GET    /health         健康检查
  GET    /stats          缓存统计
  GET    /               管理面板（看板 + 缓存浏览）
  GET    /api/dashboard  看板数据
  GET    /api/cache      缓存分页浏览
  DELETE /api/cache/{key} 删除单条缓存（需配置 OCS_API_TOKEN）
"""
from __future__ import annotations

import asyncio
import atexit
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

import cache
from ai_client import ask_ai, build_feedback, tool_name_for
from config import settings
from normalize import (
    DEFAULT_SEPARATORS,
    build_answer_string,
    choice_rows,
    letters_to_indices,
    match_text_to_options,
    resolve_judgement,
    split_options,
)

# 多选题答案分隔符：与 normalize.build_answer_string 共用同一个来源，
# 避免 server 用 "#"、normalize 用 "===" 这种两处常量各说各话。
MULTI_SEP = DEFAULT_SEPARATORS[0]

STATIC_DIR = Path(__file__).resolve().parent / "static"
_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


class _JSON(JSONResponse):
    """显式声明 charset。

    Starlette 默认发 `application/json` 不带 charset，按规范 JSON 必为 UTF-8，
    但 PowerShell 5.1 这类客户端会退化成 Latin-1 解码，中文全变乱码。
    """

    media_type = "application/json; charset=utf-8"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("server")

# httpx 对每个请求都打一条 INFO，并发时会把业务日志整屏刷掉
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

app = FastAPI(
    title="OCS AI Tiku",
    version="1.0.0",
    # 端点直接返回 dict 时由 FastAPI 自动序列化，必须在这里指定才会带上 charset
    default_response_class=_JSON,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

START_TS = time.time()
# 计数器。failed = 未能正常回答的题目数，按「题」计不按「次」计：
# 一道题重试 3 次才放弃，只算 1 个 failed。空答案和传输层错误都归到这里，
# 看板上「多少题没答出来」比区分失败原因更有用。
STATS_KEYS = ("requests", "cache_hit", "ai_calls", "failed")
# 本进程计数（"本次运行"）。累计值走 cache 的 counters 表，重启不丢。
STATS: dict[str, int] = {k: 0 for k in STATS_KEYS}


def _stat(name: str, n: int = 1) -> None:
    """计数一次：内存给本次运行用，同时累加进持久化的 counters。"""
    STATS[name] = STATS.get(name, 0) + n
    cache.bump(name, n)


def _counters() -> tuple[dict[str, int], dict[str, int]]:
    """返回 (累计, 本次运行)。累计缺省项补 0，兼容老的 cache 库。"""
    cumulative = cache.read_counters()
    for k in STATS_KEYS:
        cumulative.setdefault(k, 0)
    return cumulative, dict(STATS)

# 命中计数攒批写盘，退出时兜底刷一次，别把最后几十次命中丢了
atexit.register(cache.flush)


def _extract_token(request: Request) -> str:
    """从请求头取令牌：X-API-Token / X-OCS-Token / Authorization: Bearer。"""
    token = (
        request.headers.get("x-api-token")
        or request.headers.get("x-ocs-token")
        or ""
    )
    if token:
        return token.strip()
    authz = request.headers.get("authorization", "")
    if authz.lower().startswith("bearer "):
        return authz[7:].strip()
    return ""


def _const_eq(a: str, b: str) -> bool:
    """常量时间比较，避免按字节提前返回泄露前缀。"""
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _auth_ok(request: Request) -> bool:
    """脚本调用 /solve 的鉴权。

    OCS_API_TOKEN 为空 = 不校验（本机自用默认）。它和删除用的令牌是两回事：
    这个管「谁能解题」，OCS_ADMIN_TOKEN 管「谁能删缓存」。
    """
    if not settings.api_token:
        return True
    return _const_eq(_extract_token(request), settings.api_token)


def _admin_ok(request: Request) -> bool:
    """管理操作的鉴权。

    OCS_ADMIN_TOKEN 为空 = 删除能力整体关闭（不是「谁都能删」）。
    刻意不复用 OCS_API_TOKEN：否则一开删除就把脚本也锁在门外了。
    """
    if not settings.admin_token:
        return False
    return _const_eq(_extract_token(request), settings.admin_token)


async def _read_body(request: Request) -> dict[str, Any]:
    """兼容 JSON body 与表单提交。"""
    ct = (request.headers.get("content-type") or "").lower()
    if "application/json" in ct:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    form = await request.form()
    return {k: str(v) for k, v in form.items()}


def _parse_images(raw: Any) -> list[str]:
    """脚本用 ${images} 传数组，JSON.stringify 后是数组；也可能被转成字符串。"""
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                v = json.loads(s)
                if isinstance(v, list):
                    return [str(x) for x in v if x]
            except (json.JSONDecodeError, ValueError):
                pass
        if s.startswith("data:"):
            return [s]
    return []


def _validate_images(images: list[str]) -> str | None:
    """校验图片数量与体积，返回错误原因或 None。

    超限时**整体拒绝**而不是丢掉几张：图片是解题必需信息，
    丢图等于让 AI 瞎猜，而且裁剪后的图片列表还会污染缓存键
    （有图请求退化成无图请求的键）。
    """
    if len(images) > max(0, settings.max_images):
        return "too_many_images"
    max_bytes = max(1, settings.max_image_kb) * 1024
    for img in images:
        if not img:
            continue
        # data URI 的 base64 段长度 × 3/4 ≈ 原始字节数
        approx = len(img) * 3 // 4 if img.startswith("data:") else len(img.encode("utf-8"))
        if approx > max_bytes:
            return "image_too_large"
    return None


def _is_meaningful_answer(answer: Any) -> bool:
    """答案是否有实质内容。

    `json.dumps([])` 产出的是 "[]"——一个**非空**字符串，能骗过
    `if not answer_text` 的判断，被当成成功答案写进缓存。这里把
    空串、全空白、空 JSON 数组都判为无效。
    """
    if not isinstance(answer, str):
        return False
    a = answer.strip()
    if not a:
        return False
    if a.startswith("["):
        try:
            v = json.loads(a)
        except (json.JSONDecodeError, ValueError):
            return True  # 不是合法 JSON，当普通文本处理
        if isinstance(v, list):
            return any(str(x).strip() for x in v)
    return True


# 可以用反馈重试的失败：模型这一轮确实回了东西，只是答案不可用。
# 把它的原始输出 + 哪里不对一起发回去，第二遍通常能改对。
#
# 刻意排除两类：
#   传输层/超时 —— 模型根本没看到这道题，喂什么都没用
#   low_confidence —— 模型说「没把握」通常是题目真的缺信息（听力题没音频、
#     图片题没图），再问几遍也是同一个答案，纯粹白烧 token。日志里
#     连续 4 次 confidence 0.00 就是这种。
_FEEDBACK_REASONS = frozenset({"no_payload", "unmatched", "index_out_of_range"})

# 把 reason 翻译成给模型看的话。写成人话而不是错误码，
# 模型更容易理解自己错在哪。
_REASON_HINT = {
    "no_payload": "你没有调用任何工具提交答案",
    "unmatched": "你提交的答案无法对应到题目要求的格式，或者内容为空",
    "index_out_of_range": "你提交的选项字母超出了题目给出的选项范围",
}


def _fail(reason: str) -> dict[str, Any]:
    """内部失败标记。只有 reason，最终会由 _fallback 转成对外的完整响应。"""
    return {"ok": False, "reason": reason}


def _failure_response(
    title: str,
    qtype: str,
    reason: str,
    confidence: float = 0.0,
) -> dict[str, Any]:
    """失败响应。

    字段和成功响应完全一致（question / answer / type / confidence / cached），
    外加 reason 说明为什么没答出来。answer 为空串——脚本判断的是
    `res.ok && res.answer`，ok:false 时不会去读它。
    保持同一套结构，客户端不用为失败单独写一套解析。
    """
    return {
        "ok": False,
        "question": title,
        "answer": "",
        "type": qtype,
        "confidence": confidence,
        "cached": False,
        "reason": reason,
    }


# 兜底答案：答不出来时按配置填一个默认值，免得整题留空。
# 三项配置留空 = 该题型不填，直接返回 ok:false + reason。
# 填出来的结果会带 fallback 标记并存进缓存，管理面板上加【未作答】前缀。
FALLBACK_FLAG = "fallback"


def _apply_choice_fallback(raw: str, options: list[str]) -> str:
    """把选择题兜底值解析成页面上的选项原文。

    支持三种写法：
      - 单个字母 A/B/C  -> 映射到 options[对应下标] 的原文（脚本才能精确匹配）
      - 选项原文         -> 归一化后能对上就直接用页面原文
      - 其它             -> 原样返回，由调用方自己保证可用性
    """
    raw = raw.strip()
    if not raw:
        return ""

    # 单个字母
    if len(raw) == 1 and raw.isascii() and raw.isalpha():
        idx = ord(raw.upper()) - 65
        if 0 <= idx < len(options) and options[idx].strip():
            return options[idx]
        log.warning(
            "OCS_FALLBACK_CHOICE=%r 超出选项范围（共 %d 项），按原值返回",
            raw,
            len(options),
        )
        return raw

    # 选项原文：归一化后匹配，返回页面原文
    hit = match_text_to_options(raw, options)
    if hit:
        return hit[0]
    return raw


def _fallback_answer(qtype: str, options: list[str]) -> str:
    """按配置生成兜底答案。返回空串表示该题型没有配兜底，应返回错误。"""
    if qtype == "completion":
        raw = settings.fallback_completion.strip()
        if not raw:
            return ""
        # 填空的格式是 JSON 数组字符串，空位数不知道就先给一个
        return json.dumps([raw], ensure_ascii=False)

    if qtype == "judgement":
        raw = settings.fallback_judgement.strip()
        if not raw:
            return ""
        # 归一化成脚本认识的对/错
        return resolve_judgement(raw) or raw

    raw = settings.fallback_choice
    if not raw.strip():
        return ""
    return _apply_choice_fallback(raw, options)


async def _attempt(
    title: str,
    options: list[str],
    qtype: str,
    images: list[str],
    feedback: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """调一次 AI 并构造答案，返回 (result, output_items)。

    不写缓存：写不写由调用方决定，重试时中间失败的结果不该落盘。
    output_items 是模型这一轮的原始输出，调用方拿去做反馈重试。
    """
    try:
        _stat("ai_calls")
        payload, output_items = await ask_ai(
            title, options, qtype, images, feedback
        )
    except httpx.TimeoutException:
        # 计数统一由 _solve 按最终 reason 记，这里不重复记，
        # 否则一次超时会被记成两次 errors。
        log.warning("AI 超时 %ss，题目: %s", settings.ai_timeout, title[:40])
        return _fail("timeout"), []
    except httpx.HTTPError as e:
        log.error("AI 网络错误: %s", e)
        return _fail("network"), []
    except Exception as e:  # noqa: BLE001
        log.exception("AI 调用异常: %s", e)
        return _fail("exception"), []

    if not payload:
        return _fail("no_payload"), output_items

    confidence = payload.get("confidence")
    # bool 是 int 的子类：模型返回 true 时不能被当成 1.0
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = 0.0
    confidence = float(confidence)
    if confidence < settings.min_confidence:
        log.info(
            "置信度 %.2f 低于阈值 %.2f: %s",
            confidence,
            settings.min_confidence,
            title[:40],
        )
        return _fail("low_confidence"), output_items

    letters = payload.get("letters") or []
    blanks = payload.get("blanks") or []
    answer_text = ""

    if qtype == "completion":
        if isinstance(blanks, list) and blanks:
            parts = [str(b).strip() for b in blanks if str(b).strip()]
            # 过滤后为空就别 json.dumps 了，否则产出 "[]" 这个「非空但无内容」的串
            if parts:
                answer_text = json.dumps(parts, ensure_ascii=False)
    else:
        letter_str = ""
        if isinstance(letters, list):
            letter_str = "".join(str(x).upper().strip() for x in letters if str(x).strip())
        elif isinstance(letters, str):
            letter_str = letters.upper().strip()

        if letter_str:
            # 复用 normalize 里的实现：去重 + 排序，别在 server 里再手写一遍
            idxs = letters_to_indices(letter_str)
            out_of_range = [i for i in idxs if i >= len(options)]
            if out_of_range:
                # AI 幻觉出页面不存在的字母。宁可判失败也不要给半截答案：
                # 多选题丢一项必然判错，单选题错位会填错选项。
                log.warning(
                    "AI 返回越界字母 letters=%s idxs=%s 选项数=%d，题目: %s",
                    letter_str,
                    idxs,
                    len(options),
                    title[:40],
                )
                return _fail("index_out_of_range"), output_items
            picked = [options[i] for i in idxs]
            if picked:
                if qtype == "judgement":
                    answer_text = resolve_judgement(picked[0]) or ""
                elif qtype == "multiple":
                    # 选项里可能有空行（split_options 保留结构），全空时别 join 出 "==="
                    filled = [p for p in picked if p.strip()]
                    if filled:
                        answer_text = MULTI_SEP.join(filled)
                else:
                    answer_text = picked[0]

        if not answer_text and isinstance(blanks, list) and blanks:
            answer_text = build_answer_string(qtype, str(blanks[0]), options)

    if not _is_meaningful_answer(answer_text):
        return _fail("unmatched"), output_items

    return (
        {
            "ok": True,
            "question": title,
            "answer": answer_text,
            "type": qtype,
            "confidence": confidence,
            "cached": False,
        },
        output_items,
    )


async def _fallback(
    title: str,
    options: list[str],
    qtype: str,
    images: list[str],
    reason: str,
) -> dict[str, Any]:
    """答不出来时的收尾：配了兜底就填，没配就返回错误。

    兜底值来自 OCS_FALLBACK_CHOICE / _JUDGEMENT / _COMPLETION，
    对应题型留空就退回 ok:false + reason（空答案也走这条）。
    填了兜底的话会带 fallback 标记、照常存进缓存——下次直接命中不再烧 token，
    管理面板会加【未作答】前缀，方便事后找出来删掉重问。
    """
    _stat("failed")
    answer_text = _fallback_answer(qtype, options)

    if not answer_text:
        log.info("未能正常回答（%s），该题型未配置兜底: %s", reason, title[:40])
        return _failure_response(title, qtype, reason)

    result = {
        "ok": True,
        "question": title,
        "answer": answer_text,
        "type": qtype,
        "confidence": 0.0,
        "cached": False,
        FALLBACK_FLAG: True,
        "reason": reason,
    }
    log.info("未能正常回答（%s），填入兜底答案 %r: %s", reason, answer_text, title[:40])
    await asyncio.to_thread(cache.put, title, options, qtype, result, images)
    return result


async def _solve(title: str, options_raw: str, qtype: str, images: list[str]) -> dict[str, Any]:
    options = split_options(options_raw)
    qtype = (qtype or "").strip().lower()
    if qtype not in ("single", "multiple", "judgement", "completion"):
        qtype = "unknown"
    if qtype in ("single", "multiple"):
        options = [text for _, text in choice_rows(options)]

    # 缓存是同步 SQLite，丢线程池：不能在事件循环里 fsync 阻塞整个服务。
    cached = await asyncio.to_thread(cache.get, title, options, qtype, images)
    if cached is not None:
        if _is_meaningful_answer(cached.get("answer")):
            _stat("cache_hit")
            cached = dict(cached)
            cached["cached"] = True
            return cached
        # 旧版本把空答案当成功写过缓存，命中后直接返回等于这题永远答不出。
        # 删掉这条脏记录，当作未命中重新作答。
        log.info("丢弃历史空答案缓存: %s", title[:40])
        stale_key = cache.make_key(title, options, qtype, images)
        await asyncio.to_thread(cache.delete, stale_key)

    # 失败重试：次数由 OCS_RETRY_ON_EMPTY 控制（默认 1，即最多问两次）。
    max_tries = 1 + max(0, settings.retry_on_empty)
    feedback: list[dict[str, Any]] = []
    tool_name = tool_name_for(qtype)

    for attempt in range(1, max_tries + 1):
        result, output_items = await _attempt(
            title, options, qtype, images, feedback
        )

        if result.get("ok"):
            if attempt > 1:
                log.info("第 %d 次尝试拿到答案: %s", attempt, title[:40])
            await asyncio.to_thread(cache.put, title, options, qtype, result, images)
            return result

        reason = result.get("reason")

        # 不可重试的失败（low_confidence / timeout / network / exception）：
        # 直接走兜底。
        if reason not in _FEEDBACK_REASONS:
            return await _fallback(title, options, qtype, images, reason)

        if attempt >= max_tries:
            log.info("第 %d 次尝试仍失败（%s），改填兜底答案: %s", attempt, reason, title[:40])
            return await _fallback(title, options, qtype, images, reason)

        # 把模型这一轮的原始输出 + 错误说明拼成下一轮的输入。
        # 调用过工具就用 function_call_output 回传，没调工具才用 user 消息。
        hint = _REASON_HINT.get(reason, f"上一次提交失败（{reason}）")
        feedback = build_feedback(output_items, hint, tool_name)
        log.info(
            "第 %d/%d 次失败（%s），带错误反馈重试: %s",
            attempt,
            max_tries,
            reason,
            title[:40],
        )

    return _failure_response(title, qtype, "unmatched")  # pragma: no cover


@app.api_route("/solve", methods=["GET", "HEAD"])
async def solve_probe() -> dict[str, Any]:
    """连接探测端点，专供脚本的 probeAnswerer 使用。

    脚本先发 HEAD，遇到 405/501 再退回 GET，只有 2xx/3xx 才显示「连接成功」。
    探测请求不带鉴权头，所以这里不做 token 校验。
    Starlette 会为 GET 路由自动注册 HEAD。
    """
    return {
        "ok": True,
        "service": "ocs-ai-tiku",
        "endpoint": "POST /solve",
        "probe": True,
    }


@app.post("/solve")
async def solve(request: Request) -> JSONResponse:
    _stat("requests")

    if not _auth_ok(request):
        return _JSON(_failure_response("", "unknown", "unauthorized"), status_code=401)

    body = await _read_body(request)
    title = str(body.get("title") or "").strip()
    options_raw = str(body.get("options") or "")
    qtype = str(body.get("type") or "unknown").strip().lower()
    if qtype not in ("single", "multiple", "judgement", "completion"):
        qtype = "unknown"
    images = _parse_images(body.get("images"))

    if not title:
        return _JSON(_failure_response(title, qtype, "empty_title"), status_code=200)

    bad_images = _validate_images(images)
    if bad_images:
        _stat("failed")
        log.warning(
            "拒绝请求 %s: imgs=%d (上限 %d 张 / %d KB)",
            bad_images,
            len(images),
            settings.max_images,
            settings.max_image_kb,
        )
        return _JSON(_failure_response(title, qtype, bad_images), status_code=200)

    log.info(
        "solve type=%s opts=%d imgs=%d title=%s",
        qtype,
        len(split_options(options_raw)),
        len(images),
        title[:60].replace("\n", " "),
    )

    result = await _solve(title, options_raw, qtype, images)
    return _JSON(result, status_code=200)


@app.get("/")
def root() -> Response:
    """管理面板。缺少前端文件时退回原来的 JSON 响应，不把服务搞挂。"""
    index = STATIC_DIR / "index.html"
    if index.is_file():
        return FileResponse(index, media_type="text/html; charset=utf-8")
    return _JSON({"service": "OCS AI Tiku", "endpoint": "POST /solve"})


@app.get("/api/dashboard")
def api_dashboard() -> dict[str, Any]:
    """看板数据。

    stats 是跨重启的累计值（持久化在 counters 表），session 是本次进程的，
    命中率等比率一律按累计算——重启后归零的比率没有参考意义。
    """
    cache_stats = cache.stats()
    cumulative, session = _counters()
    requests = cumulative["requests"]

    def rate(n: int) -> float:
        return round(n / requests, 4) if requests else 0.0

    return {
        "ok": True,
        "server_time": time.time(),
        "started_at": START_TS,
        "uptime": round(time.time() - START_TS, 1),
        "model": settings.model,
        "effort": settings.reasoning_effort,
        "stats": cumulative,
        "session": session,
        "derived": {
            "hit_rate": rate(cumulative["cache_hit"]),
            "ai_rate": rate(cumulative["ai_calls"]),
            "fail_rate": rate(cumulative["failed"]),
        },
        "cache": {
            **cache_stats,
            "ttl_days": settings.cache_ttl_days,
            "max_rows": settings.cache_max_rows,
        },
        "admin": {
            # 删除能力只看 OCS_ADMIN_TOKEN，与 /solve 的 OCS_API_TOKEN 无关
            "delete_enabled": bool(settings.admin_token),
        },
        "warnings": settings.validate(),
    }


@app.get("/api/cache")
def api_cache_list(
    page: int = 1,
    size: int = 20,
    q: str = "",
    sort: str = "recent",
) -> dict[str, Any]:
    """缓存分页浏览。q 在题干和答案里做子串匹配，sort 支持 recent / hits。"""
    if sort not in ("recent", "hits"):
        sort = "recent"
    items, total = cache.list_items(page, size, q, sort)
    size = max(1, min(int(size), 200))
    page = max(1, int(page))
    pages = max(1, (total + size - 1) // size)
    return {
        "ok": True,
        "total": total,
        "page": page,
        "size": size,
        "pages": pages,
        "sort": sort,
        "items": items,
    }


@app.delete("/api/cache/{key}")
def api_cache_delete(key: str, request: Request) -> JSONResponse:
    """删除单条缓存。只认 OCS_ADMIN_TOKEN，与 /solve 的鉴权完全独立。"""
    if not settings.admin_token:
        return _JSON(
            {
                "ok": False,
                "reason": "admin_disabled",
                "message": "未配置 OCS_ADMIN_TOKEN，删除接口已关闭",
            },
            status_code=403,
        )
    if not _admin_ok(request):
        return _JSON(
            {"ok": False, "reason": "unauthorized", "message": "管理令牌无效"},
            status_code=401,
        )
    if not _CACHE_KEY_RE.match(key):
        return _JSON(
            {"ok": False, "reason": "bad_key", "message": "key 格式不正确"},
            status_code=400,
        )

    removed = cache.delete(key)
    if not removed:
        return _JSON(
            {"ok": False, "reason": "not_found", "message": "该缓存不存在或已被删除"},
            status_code=404,
        )

    log.info("缓存已删除 key=%s", key[:16])
    return _JSON({"ok": True, "deleted": 1, "key": key})


@app.get("/health")
def health() -> dict[str, Any]:
    # 同步端点：cache.stats() 是阻塞 SQLite，交给 FastAPI 的线程池
    cumulative, session = _counters()
    return {
        "ok": True,
        "uptime": round(time.time() - START_TS, 1),
        "model": settings.model,
        "effort": settings.reasoning_effort,
        "cache": cache.stats(),
        "stats": cumulative,
        "session": session,
        "warnings": settings.validate(),
    }


@app.get("/stats")
def stats_endpoint() -> dict[str, Any]:
    cumulative, session = _counters()
    return {"stats": cumulative, "session": session, "cache": cache.stats()}


if __name__ == "__main__":
    import uvicorn

    for w in settings.validate():
        log.warning(w)

    uvicorn.run(
        "server:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )