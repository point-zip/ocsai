"""纯文本兜底解析测试。

某些网关会忽略 json_schema，直接返回 "D" / "答案：D" / "对" 这类非 JSON 文本。
不兜底的话整题会被丢弃，日志里只留下「AI 输出无法解析为 JSON」。

分两层：
  1. parse_answer_payload + build_answer_string 的单元级用例
  2. server._solve 的接线验证（确保 payload["text"] 真的被用上）
"""
from __future__ import annotations

import os

# 必须在导入 config/server 之前设置，避免测试写缓存库
os.environ.setdefault("OCS_CACHE_ENABLED", "false")
os.environ.setdefault("OCS_CACHE_PATH", "cache_fallback_test.sqlite3")

import asyncio  # noqa: E402
import json  # noqa: E402
from unittest.mock import patch  # noqa: E402

from ai_client import parse_answer_payload  # noqa: E402
from normalize import (  # noqa: E402
    build_answer_string,
    resolve_judgement,
    split_options,
)

OPTS4 = "A. 提升效率\nB. 降低成本\nC. 精准触达\nD. 增加人工"
OPTS_ABCD = "A. 甲\nB. 乙\nC. 丙\nD. 丁"
OPTS_JUDGE = "A. 正确\nB. 错误"

CASES = [
    # (模型原始输出, 题型, 选项串, 期望答案)
    ("D", "single", OPTS4, "D. 增加人工"),
    ("D.", "single", OPTS_ABCD, "D. 丁"),
    ("D\n", "single", OPTS_ABCD, "D. 丁"),
    ("d", "single", OPTS_ABCD, "D. 丁"),
    ("答案：D", "single", OPTS_ABCD, "D. 丁"),
    ("答案是 D", "single", OPTS_ABCD, "D. 丁"),
    ("正确答案是D", "single", OPTS_ABCD, "D. 丁"),
    ("选项D", "single", OPTS_ABCD, "D. 丁"),
    ("A,C", "multiple", OPTS_ABCD, "A. 甲===C. 丙"),
    ("AC", "multiple", OPTS_ABCD, "A. 甲===C. 丙"),
    ("A、C", "multiple", OPTS_ABCD, "A. 甲===C. 丙"),
    ("增加人工", "single", OPTS4, "D. 增加人工"),
    ("D. 增加人工", "single", OPTS4, "D. 增加人工"),
    ("对", "judgement", OPTS_JUDGE, "对"),
    ("错误", "judgement", OPTS_JUDGE, "错"),
    ("线粒体", "completion", "", '["线粒体"]'),
    # 模型直接回 JSON 数组也要能吃
    ('["D"]', "single", OPTS_ABCD, "D. 丁"),
    ('["线粒体","叶绿体"]', "completion", "", '["线粒体", "叶绿体"]'),
    # 正常 JSON 仍然优先，不能被兜底抢走
    ('{"letters":["B"],"blanks":[],"confidence":0.9}', "single", OPTS_ABCD, "B. 乙"),
    ('```json\n{"letters":["A"],"blanks":[],"confidence":1}\n```', "single", OPTS_ABCD, "A. 甲"),
]


def payload_to_answer(payload: dict, qtype: str, options: list[str]) -> str:
    """复刻 server._solve 里 payload -> answer_text 的转换（含 text 兜底）。"""
    letters = payload.get("letters") or []
    blanks = payload.get("blanks") or []
    text = payload.get("text") or ""

    letter_str = ""
    if isinstance(letters, list):
        letter_str = "".join(str(x).upper().strip() for x in letters if str(x).strip())
    elif isinstance(letters, str):
        letter_str = letters.upper().strip()

    answer = ""

    if qtype == "completion":
        if isinstance(blanks, list) and blanks:
            parts = [str(b).strip() for b in blanks if str(b).strip()]
            if parts:
                return json.dumps(parts, ensure_ascii=False)
        if text:
            return build_answer_string(qtype, text, options)
        return ""

    if letter_str:
        idxs = [ord(c) - 65 for c in letter_str if "A" <= c <= "Z"]
        picked = [options[i] for i in idxs if 0 <= i < len(options)]
        if picked:
            if qtype == "judgement":
                answer = resolve_judgement(picked[0]) or ""
            elif qtype == "multiple":
                answer = "====".join([]) or "===".join(picked)
            else:
                answer = picked[0]

    if not answer and isinstance(blanks, list) and blanks:
        answer = build_answer_string(qtype, str(blanks[0]), options)
    if not answer and text:
        answer = build_answer_string(qtype, text, options)
    return answer


def run_unit() -> tuple[int, int]:
    ok = fail = 0
    for raw, qtype, opts_raw, expect in CASES:
        options = split_options(opts_raw)
        got = payload_to_answer(parse_answer_payload(raw), qtype, options)
        passed = got.replace("===", "#") == expect.replace("===", "#")
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] parse  {raw!r:44} -> {got!r}")
        if not passed:
            print(f"        期望 {expect!r}")
        ok, fail = (ok + 1, fail) if passed else (ok, fail + 1)
    return ok, fail


def run_server_wiring() -> tuple[int, int]:
    """验证 server._solve 真的会消费 payload['text']。"""
    import server as srv

    ok = fail = 0
    cases = [
        ("D", "single", OPTS4, "D. 增加人工"),
        ("答案：D", "single", OPTS4, "D. 增加人工"),
        ("A,C", "multiple", OPTS4, "A. 提升效率===C. 精准触达"),
        ("对", "judgement", OPTS_JUDGE, "对"),
        ("北京", "completion", "", '["北京"]'),
    ]

    for raw, qtype, opts, expect in cases:
        async def fake_ask_ai(title, options, t, images, _raw=raw):
            return parse_answer_payload(_raw)

        with patch.object(srv, "ask_ai", fake_ask_ai):
            res = asyncio.run(srv._solve("测试题干", opts, qtype, []))

        got = res.get("answer", "")
        passed = bool(res.get("ok")) and got.replace("===", "#") == expect.replace("===", "#")
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] solve  {raw!r:44} -> {got!r}")
        if not passed:
            print(f"        期望 {expect!r}  响应={res}")
        ok, fail = (ok + 1, fail) if passed else (ok, fail + 1)
    return ok, fail


def main() -> int:
    a, b = run_unit()
    c, d = run_server_wiring()
    ok, fail = a + c, b + d
    print(f"\n结果: {ok} passed, {fail} failed")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())