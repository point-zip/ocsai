"""OpenAI Responses API 客户端，只用 function calling。

协议要点：
  POST {base}/responses
  body: {model, reasoning:{effort}, tools:[...], tool_choice:{...}, input:[...]}
  响应: output[] 里的 {type:"function_call", name, arguments}，arguments 是 JSON 字符串

失败会带着错误说明重试：把上一轮模型的原始输出 + 一句「哪里不对」追加进
input 再问一次。模型能看到自己刚才交了什么、为什么被拒，第二遍通常就能改对。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from config import settings
from normalize import strip_prefix

log = logging.getLogger("ai")

# 限流 / 网关抖动只该浪费一次退避，不该让整道题判死。
# 脚本侧有 60s 硬超时，一次 0.6s 重试完全放得下。
_RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_RETRY_DELAY = 0.6

SYSTEM_PROMPT = """你是网课题库的答题引擎。用户会给你一道题，你必须调用工具提交答案。

严格遵守以下规则：
1. 只依据题目和选项本身作答，不要解释，不要输出思考过程。
2. 必须通过工具提交结果，不要用文字回答。
3. 如果题目信息不足以判断，confidence 设为 0。
4. 答案必须完全来自给定的选项，不要改写、不要意译。

题型与工具：
- 单选：调用 answer_choice，letters 里只放 1 个正确选项的字母
- 多选：调用 answer_choice，letters 里放全部正确选项的字母
- 判断：调用 answer_choice，letters 放代表「正确/错误」那个选项的字母
- 填空：调用 answer_blank，blanks 按顺序放每个空的答案

letters 使用大写字母，选项按 A、B、C、D... 顺序编号。
"""

# ---- function calling ----
# 用工具而不是把三个字段打包成一个 schema：选择题和填空题的参数本就不同，
# 分开定义后 schema 里能用 enum 把字母卡死在页面真实存在的选项上，
# 模型再也没法幻觉出 "E"（以前只能靠 index_out_of_range 事后拦截）。
CHOICE_TOOL = "answer_choice"
BLANK_TOOL = "answer_blank"

# function_call 没带 confidence 时的兜底值（协议要求必填，正常不会走到）。
DEFAULT_CONFIDENCE = 0.8

# 反馈重试时允许回填给模型的输出类型。reasoning 之类的内部条目不回填。
_ECHO_TYPES = frozenset({"function_call", "message"})


def _letter_enum(options: list[str]) -> list[str]:
    """页面真实存在的选项字母。

    letters_to_indices 只认 A-Z，超过 26 个选项的题本来就处理不了，
    这里同样只枚举到 Z，不制造假枚举值。
    """
    return [chr(65 + i) for i in range(min(len(options), 26))]


def build_tools(qtype: str, options: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按题型给出工具定义和强制选择，返回 (tools, tool_choice)。

    强制指定而不是 auto：题型是服务端已知的，没必要让模型猜；
    也避免它只吐一段文本、一个工具都不调用。
    """
    confidence = {
        "type": "number",
        "description": "0 到 1 的置信度，0 表示完全无法判断",
    }

    if qtype == "completion":
        return (
            [
                {
                    "type": "function",
                    "name": BLANK_TOOL,
                    "description": "提交填空题答案：按空位顺序给出每个空的答案",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "blanks": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "每个空的答案，按题干中空位出现的顺序；数量必须等于空位数",
                            },
                            "confidence": confidence,
                        },
                        "required": ["blanks", "confidence"],
                        "additionalProperties": False,
                    },
                    "strict": True,
                }
            ],
            {"type": "function", "name": BLANK_TOOL},
        )

    enum = _letter_enum(options)
    letters_items: dict[str, Any] = {"type": "string"}
    if enum:
        letters_items["enum"] = enum

    many = qtype in ("multiple", "judgement")
    desc = (
        "正确选项的字母，可多个，如 ['A','C']"
        if many
        else "唯一正确选项的字母，只能放 1 个"
    )
    return (
        [
            {
                "type": "function",
                "name": CHOICE_TOOL,
                "description": (
                    "提交选择题答案：给出正确选项的字母"
                    + ("（多选题/判断题）" if many else "（单选题）")
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "letters": {
                            "type": "array",
                            "items": letters_items,
                            "description": desc,
                        },
                        "confidence": confidence,
                    },
                    "required": ["letters", "confidence"],
                    "additionalProperties": False,
                },
                "strict": True,
            }
        ],
        {"type": "function", "name": CHOICE_TOOL},
    )


def tool_name_for(qtype: str) -> str:
    return BLANK_TOOL if qtype == "completion" else CHOICE_TOOL


def extract_function_call(data: dict[str, Any]) -> dict[str, Any] | None:
    """取 function_call 输出并归一成 {letters, blanks, confidence}。

    Responses API 的 function_call item 是扁平结构
    {type, name, call_id, arguments}，其中 **arguments 是 JSON 字符串**，
    不是对象——这点和 Chat Completions 一致，别忘了 json.loads。
    """
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        name = item.get("name")
        if name not in (CHOICE_TOOL, BLANK_TOOL):
            continue

        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, ValueError):
                log.warning("function_call arguments 不是合法 JSON: %s", str(args)[:200])
                continue
        if not isinstance(args, dict):
            log.warning("function_call arguments 不是对象: %r", type(args))
            continue

        payload = dict(args)
        payload.setdefault("confidence", DEFAULT_CONFIDENCE)
        # 工具已经区分了题型，把对方不用的那个字段置空，下游逻辑无需分支
        if name == CHOICE_TOOL:
            payload["letters"] = payload.get("letters") or []
            payload["blanks"] = []
        else:
            payload["blanks"] = payload.get("blanks") or []
            payload["letters"] = []
        return payload

    return None


def extract_output_text(data: dict[str, Any]) -> str:
    """取响应里的纯文本，仅用于给模型写错误反馈（不再拿它当答案）。"""
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    texts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                t = c.get("text")
                if isinstance(t, str) and t.strip():
                    texts.append(t.strip())
    return "\n".join(texts).strip()


def echo_items(output_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """挑出可以回填给模型的输出条目。

    Responses API 允许把上一轮的 output item 原样放回 input，
    但 reasoning 这类内部条目回填会报错，所以只留 function_call 和 message。
    """
    out: list[dict[str, Any]] = []
    for item in output_items or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in _ECHO_TYPES:
            continue
        # 只保留协议要求的最小字段，避免把 id/status 之类的后端字段塞回去
        if item["type"] == "function_call":
            out.append(
                {
                    "type": "function_call",
                    "name": item.get("name"),
                    "arguments": item.get("arguments") or "{}",
                    "call_id": item.get("call_id") or "call_0",
                }
            )
        else:
            out.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": item.get("content") or [],
                }
            )
    return out


def build_feedback(
    output_items: list[dict[str, Any]],
    hint: str,
    tool_name: str,
) -> list[dict[str, Any]]:
    """把上一轮的失败拼成下一轮的 input。

    模型调用过工具：错误信息作为 **function_call_output** 回传——这是工具调用
    协议里表达「这次调用没拿到可用结果」的标准方式。凭空塞一条 user 消息而不给
    工具结果，严格的 API 会报 "no tool output found for function call"。
    模型没调工具（只回了文本）：没有工具结果可回，用一条 user 消息说明并要求重来。
    """
    items: list[dict[str, Any]] = []
    has_call = False

    for item in echo_items(output_items):
        items.append(item)
        if item["type"] != "function_call":
            continue
        has_call = True
        items.append(
            {
                "type": "function_call_output",
                "call_id": item["call_id"],
                "output": f"错误：{hint}。请重新调用 {tool_name} 提交正确答案。",
            }
        )

    if not has_call:
        items.append(
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            f"{hint}。\n\n"
                            f"请重新作答，并且必须调用工具 {tool_name} 提交结果。"
                        ),
                    }
                ],
            }
        )

    return items


def build_user_content(
    title: str, options: list[str], qtype: str, images: list[str]
) -> list[dict[str, Any]]:
    """组装 Responses API 的 content 数组。"""
    parts: list[str] = []
    type_label = {
        "single": "单选题",
        "multiple": "多选题",
        "judgement": "判断题",
        "completion": "填空题",
    }.get(qtype, "未知题型")

    parts.append(f"题型：{type_label}")
    parts.append(f"题目：{title}")

    if options:
        parts.append("选项：")
        for i, opt in enumerate(options):
            letter = chr(65 + i) if i < 26 else f"#{i + 1}"
            # options 是页面原文，本身就带 "A. " 前缀。不剥掉的话会拼成
            # "A. A. 线粒体"，白白给模型制造歧义（服务端返回时用的仍是原文）。
            body = strip_prefix(opt) or opt
            parts.append(f"{letter}. {body}")

    if qtype == "completion":
        parts.append("这是填空题，请把每个空的答案按顺序放进 blanks 数组。")
    elif qtype == "judgement":
        parts.append("这是判断题，请选出代表正确或错误的那个选项的字母。")
    elif qtype == "multiple":
        parts.append("这是多选题，请选出所有正确选项。")
    else:
        parts.append("这是单选题，请只选一个最正确的选项。")

    content: list[dict[str, Any]] = [{"type": "input_text", "text": "\n".join(parts)}]

    for img in images:
        if img:
            content.append({"type": "input_image", "image_url": img})

    return content


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> httpx.Response:
    """一次退避重试。

    只重试传输层错误和明确可重试的状态码；其余 4xx 是语义错误，立即返回。
    """
    for attempt in (0, 1):
        try:
            resp = await client.post(url, json=body, headers=headers)
        except httpx.TransportError as e:
            if attempt == 0:
                log.warning("AI 传输层错误，%.1fs 后重试: %s", _RETRY_DELAY, e)
                await asyncio.sleep(_RETRY_DELAY)
                continue
            raise
        if resp.status_code in _RETRY_STATUS and attempt == 0:
            log.warning("AI 返回 %s，%.1fs 后重试", resp.status_code, _RETRY_DELAY)
            await asyncio.sleep(_RETRY_DELAY)
            continue
        return resp
    raise RuntimeError("AI 重试耗尽")  # pragma: no cover


async def ask_ai(
    title: str,
    options: list[str],
    qtype: str,
    images: list[str],
    feedback: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """调用 Responses API，返回 (payload, output_items)。

    payload 为空表示这次没拿到可用答案；output_items 是模型这一轮的原始输出，
    调用方可以连同错误说明一起作为 feedback 传回来，触发带上下文的重新作答。
    """
    if not settings.api_key:
        log.warning("OCS_API_KEY 未设置，跳过 AI 调用")
        return {}, []

    input_items: list[dict[str, Any]] = [
        {"role": "system", "content": [{"type": "input_text", "text": SYSTEM_PROMPT}]},
        {"role": "user", "content": build_user_content(title, options, qtype, images)},
    ]
    if feedback:
        input_items.extend(feedback)

    tools, choice = build_tools(qtype, options)
    body: dict[str, Any] = {
        "model": settings.model,
        "input": input_items,
        "reasoning": {"effort": settings.reasoning_effort},
        "tools": tools,
        "tool_choice": choice,
    }

    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }

    timeout = httpx.Timeout(settings.ai_timeout, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _post_with_retry(client, settings.responses_url, body, headers)

        if resp.status_code >= 400:
            # 4xx 是请求本身被拒，模型根本没看到这道题，没有可回填的内容。
            log.error("AI 请求失败 %s: %s", resp.status_code, resp.text[:300])
            return {}, []

        try:
            data = resp.json()
        except ValueError:
            log.error("AI 返回非 JSON 响应: %s", resp.text[:200])
            return {}, []

    output_items = data.get("output") or []
    payload = extract_function_call(data)
    if not payload:
        log.warning("模型没有调用工具，原始输出: %s", extract_output_text(data)[:200])
        return {}, output_items
    return payload, output_items
