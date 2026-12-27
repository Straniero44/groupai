#!/usr/bin/env python3
"""General-purpose Collaboration DAG Store, generic block extractor, and template renderer.

Completely decoupled from any specific skill protocol:
  - Supports three collaboration config types:
      * "main"     : arbitrary stage-ordered DAG (serial, parallel, or hybrid)
      * "backup"   : strictly serial chain (1 node per stage, linear edges)
      * "parallel" : parallel-exempt prompt & output config (no node graph)
  - Generic per-node output processing:
      * "full_text"     : pass full reply to downstream nodes
      * "extract_block" : extract block via configurable start_tag (+ optional end_tag),
                          optionally strip from user-visible text and parse key:value fields
      * "final_only"    : terminal node (show to user, do not pass downstream)
  - Ships with generic built-in default main / backup (FIRST -> MIDDLE -> LAST)
    and parallel templates, independent of any specific skill.
"""
import json
import os
import pathlib
import re
import threading
import time
import uuid
from collections import defaultdict

VALID_COLLAB_TYPES = ("main", "backup", "parallel")
VALID_OUTPUT_MODES = ("full_text", "extract_block", "final_only")
VALID_MISSING_POLICIES = ("fallback_full", "retry_once", "fail")
VALID_FAIL_POLICIES = ("skip", "abort", "takeover")

DEFAULT_FIRST_PROMPT = (
    "[多人群聊协作]\n"
    "participants: [{participants}]\n"
    "role: {role} (FIRST)\n"
    "queue: {queue}\n"
    "user_msg: {user_msg}\n"
    "{fault_note}\n"
    "\n"
    "请作为首位成员先回应用户请求。\n"
    "回复末尾请另起一行，按以下格式附交接区块（仅传给下一位成员，不会展示给用户）：\n"
    "[HANDOFF]\n"
    "summary: 一句话概括你本轮回复的要点\n"
    "handoff: 给下一位成员的衔接提示或待补充事项\n"
    "[/HANDOFF]"
)

DEFAULT_MIDDLE_PROMPT = (
    "[多人群聊协作]\n"
    "participants: [{participants}]\n"
    "role: {role} (MIDDLE)\n"
    "queue: {queue}\n"
    "user_msg: {user_msg}\n"
    "{upstream_fields}\n"
    "{fault_note}\n"
    "\n"
    "请承接前序交接信息继续回应用户请求。\n"
    "回复末尾请另起一行，按以下格式附交接区块（仅传给下一位成员，不会展示给用户）：\n"
    "[HANDOFF]\n"
    "summary: 一句话概括你本轮回复的要点\n"
    "handoff: 给下一位成员的衔接提示或待补充事项\n"
    "[/HANDOFF]"
)

DEFAULT_LAST_PROMPT = (
    "[多人群聊协作]\n"
    "participants: [{participants}]\n"
    "role: {role} (LAST)\n"
    "queue: NONE\n"
    "user_msg: {user_msg}\n"
    "{upstream_fields}\n"
    "{fault_note}\n"
    "\n"
    "请作为末位成员承接前序内容并完成本轮收口回复（无需再附 [HANDOFF] 区块）。"
)

DEFAULT_PARALLEL_PROMPT = (
    "[多人群聊并行]\n"
    "participants: [{participants}]\n"
    "role: {role} (各自独立回复，不进行接力)\n"
    "user_msg: {user_msg}"
)

GROUPAI_FIRST_PROMPT = (
    "[多人群聊] 形态A（支持媒体）\n"
    "participants: [{participants}]\n"
    "role: {role} (FIRST)\n"
    "queue: {queue}\n"
    "user_msg: {user_msg}\n"
    "{fault_note}\n"
    "\n"
    "按 groupai skill 执行\n"
    "回复末尾按 §3.2 附 [GROUPAI_HANDOFF]（queue 填 {next_queue}）"
)

GROUPAI_LAST_PROMPT = (
    "[多人群聊] 形态A（支持媒体）\n"
    "participants: [{participants}]\n"
    "role: {role} (LAST/image_owner)\n"
    "queue: NONE\n"
    "user_msg: {user_msg}\n"
    "{upstream_fields}\n"
    "{fault_note}\n"
    "\n"
    "按 groupai skill 执行"
)

GROUPAI_PARALLEL_PROMPT = (
    "[多人群聊] 并行豁免\n"
    "role: {role} (全员退出串行接力，各自独立执行，不共享 image_owner)\n"
    "user_msg: {user_msg}"
)

LIST_KV_FIELDS = frozenset({"prev_turns", "prompt_parts"})
SINGLE_LINE_KV_FIELDS = frozenset({"participants", "queue", "shared_snapshot"})
PREFERRED_KV_ORDER = ("summary", "task_plan", "prev_turns", "handoff", "prompt_parts", "shared_snapshot")


def default_node_output(mode="full_text", start_tag="", end_tag="", parse_kv=False,
                        show_to_user=True, strip_tag=True, missing_policy="fallback_full",
                        fail_policy="skip", format_hint=""):
    return {
        "show_to_user": bool(show_to_user),
        "mode": mode if mode in VALID_OUTPUT_MODES else "full_text",
        "start_tag": str(start_tag or ""),
        "end_tag": str(end_tag or ""),
        "strip_tag": bool(strip_tag),
        "parse_kv": bool(parse_kv),
        "missing_policy": missing_policy if missing_policy in VALID_MISSING_POLICIES else "fallback_full",
        "fail_policy": fail_policy if fail_policy in VALID_FAIL_POLICIES else "skip",
        "format_hint": str(format_hint or ""),
    }


def make_builtin_collabs():
    """Return generic built-in default Main, Backup (FIRST -> MIDDLE -> LAST), and Parallel configs."""
    handoff_out = default_node_output(
        mode="extract_block",
        start_tag="[HANDOFF]",
        end_tag="[/HANDOFF]",
        parse_kv=True,
        show_to_user=True,
        strip_tag=True,
        missing_policy="fallback_full",
        fail_policy="skip",
    )
    last_out = default_node_output(
        mode="final_only",
        start_tag="[HANDOFF]",
        end_tag="[/HANDOFF]",
        parse_kv=False,
        show_to_user=True,
        strip_tag=True,
        missing_policy="fallback_full",
        fail_policy="takeover",
    )
    return {
        "builtin_main": {
            "id": "builtin_main",
            "name": "默认主要协作（FIRST → MIDDLE → LAST）",
            "type": "main",
            "builtin": True,
            "description": "通用的 FIRST → MIDDLE → LAST 三阶段主要协作模板，可自由增删节点与连线改为并行或串并混合。",
            "nodes": [
                {
                    "id": "n_first",
                    "name": "FIRST",
                    "stage": 1,
                    "prompt_template": DEFAULT_FIRST_PROMPT,
                    "output": dict(handoff_out),
                },
                {
                    "id": "n_middle",
                    "name": "MIDDLE",
                    "stage": 2,
                    "prompt_template": DEFAULT_MIDDLE_PROMPT,
                    "output": dict(handoff_out),
                },
                {
                    "id": "n_last",
                    "name": "LAST",
                    "stage": 3,
                    "prompt_template": DEFAULT_LAST_PROMPT,
                    "output": dict(last_out),
                },
            ],
            "edges": [
                {"from": "n_first", "to": "n_middle"},
                {"from": "n_middle", "to": "n_last"},
            ],
        },
        "builtin_backup": {
            "id": "builtin_backup",
            "name": "默认备用协作（FIRST → MIDDLE → LAST）",
            "type": "backup",
            "builtin": True,
            "description": "当无主要协作或手动 @ 与主要协作不完全匹配时使用的默认串行备用协作模板。",
            "nodes": [
                {
                    "id": "b_first",
                    "name": "FIRST",
                    "stage": 1,
                    "prompt_template": DEFAULT_FIRST_PROMPT,
                    "output": dict(handoff_out),
                },
                {
                    "id": "b_middle",
                    "name": "MIDDLE",
                    "stage": 2,
                    "prompt_template": DEFAULT_MIDDLE_PROMPT,
                    "output": dict(handoff_out),
                },
                {
                    "id": "b_last",
                    "name": "LAST",
                    "stage": 3,
                    "prompt_template": DEFAULT_LAST_PROMPT,
                    "output": dict(last_out),
                },
            ],
            "edges": [
                {"from": "b_first", "to": "b_middle"},
                {"from": "b_middle", "to": "b_last"},
            ],
        },
        "builtin_parallel": {
            "id": "builtin_parallel",
            "name": "默认并行豁免（标记）",
            "type": "parallel",
            "builtin": True,
            "description": "用于带 #并行 / 【并行】 / #parallel 标记的请求，全员独立并发执行。",
            "prompt_template": DEFAULT_PARALLEL_PROMPT,
            "output": default_node_output(
                mode="final_only",
                start_tag="[HANDOFF]",
                end_tag="[/HANDOFF]",
                parse_kv=False,
                show_to_user=True,
                strip_tag=True,
                missing_policy="fallback_full",
                fail_policy="skip",
            ),
            "nodes": [],
            "edges": [],
        },
    }


def make_groupai_starter_collabs():
    """Return non-builtin (editable & deletable) groupai Form A starter presets seeded only on first init."""
    groupai_handoff_out = default_node_output(
        mode="extract_block",
        start_tag="[GROUPAI_HANDOFF]",
        end_tag="",
        parse_kv=True,
        show_to_user=True,
        strip_tag=True,
        missing_policy="fallback_full",
        fail_policy="skip",
    )
    groupai_last_out = default_node_output(
        mode="final_only",
        start_tag="[GROUPAI_HANDOFF]",
        end_tag="",
        parse_kv=False,
        show_to_user=True,
        strip_tag=True,
        missing_policy="fallback_full",
        fail_policy="takeover",
    )
    return {
        "groupai_main": {
            "id": "groupai_main",
            "name": "groupai 主要协作（双人串行）",
            "type": "main",
            "builtin": False,
            "description": "按 groupai skill 形态 A 预置的双人串行主要协作模板（FIRST → LAST/image_owner），可自由修改或删除。",
            "nodes": [
                {
                    "id": "ga_first",
                    "name": "FIRST",
                    "stage": 1,
                    "prompt_template": GROUPAI_FIRST_PROMPT,
                    "output": dict(groupai_handoff_out),
                },
                {
                    "id": "ga_last",
                    "name": "LAST",
                    "stage": 2,
                    "prompt_template": GROUPAI_LAST_PROMPT,
                    "output": dict(groupai_last_out),
                },
            ],
            "edges": [
                {"from": "ga_first", "to": "ga_last"},
            ],
        },
        "groupai_backup": {
            "id": "groupai_backup",
            "name": "groupai 备用协作（双人串行）",
            "type": "backup",
            "builtin": False,
            "description": "按 groupai skill 形态 A 预置的双人串行备用协作模板（FIRST → LAST/image_owner），可自由修改或删除。",
            "nodes": [
                {
                    "id": "gab_first",
                    "name": "FIRST",
                    "stage": 1,
                    "prompt_template": GROUPAI_FIRST_PROMPT,
                    "output": dict(groupai_handoff_out),
                },
                {
                    "id": "gab_last",
                    "name": "LAST",
                    "stage": 2,
                    "prompt_template": GROUPAI_LAST_PROMPT,
                    "output": dict(groupai_last_out),
                },
            ],
            "edges": [
                {"from": "gab_first", "to": "gab_last"},
            ],
        },
        "groupai_parallel": {
            "id": "groupai_parallel",
            "name": "groupai 并行豁免（标记）",
            "type": "parallel",
            "builtin": False,
            "description": "按 groupai skill 并行豁免规则预置的独立并行模板，可自由修改或删除。",
            "prompt_template": GROUPAI_PARALLEL_PROMPT,
            "output": default_node_output(
                mode="final_only",
                start_tag="[GROUPAI_HANDOFF]",
                end_tag="",
                parse_kv=False,
                show_to_user=True,
                strip_tag=True,
                missing_policy="fallback_full",
                fail_policy="skip",
            ),
            "nodes": [],
            "edges": [],
        },
    }


def _normalize_output(raw):
    d = raw if isinstance(raw, dict) else {}
    return default_node_output(
        mode=str(d.get("mode") or "full_text").strip(),
        start_tag=str(d.get("start_tag") or ""),
        end_tag=str(d.get("end_tag") or ""),
        parse_kv=bool(d.get("parse_kv", False)),
        show_to_user=bool(d.get("show_to_user", True)),
        strip_tag=bool(d.get("strip_tag", True)),
        missing_policy=str(d.get("missing_policy") or "fallback_full").strip(),
        fail_policy=str(d.get("fail_policy") or "skip").strip(),
        format_hint=str(d.get("format_hint") or ""),
    )


def normalize_and_validate_collab(raw, allow_builtin=False):
    """Normalize a collaboration config dict and enforce DAG/serial invariants.

    Returns (normalized_dict, error_str). error_str is "" on success.
    """
    if not isinstance(raw, dict):
        return None, "协作配置格式无效"
    cid = str(raw.get("id") or "").strip() or f"col_{uuid.uuid4().hex[:8]}"
    name = str(raw.get("name") or "").strip()
    if not name:
        return None, "协作名称不能为空"
    ctype = str(raw.get("type") or "main").strip().lower()
    if ctype not in VALID_COLLAB_TYPES:
        return None, f"不支持的协作类型：{ctype}"
    desc = str(raw.get("description") or "").strip()
    builtin = bool(raw.get("builtin", False)) if allow_builtin else False

    if ctype == "parallel":
        prompt_tpl = str(raw.get("prompt_template") or "").strip()
        if not prompt_tpl:
            return None, "并行配置的消息模板不能为空"
        return {
            "id": cid,
            "name": name,
            "type": "parallel",
            "builtin": builtin,
            "description": desc,
            "prompt_template": str(raw.get("prompt_template") or ""),
            "output": _normalize_output(raw.get("output")),
            "nodes": [],
            "edges": [],
        }, ""

    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return None, "主要/备用协作至少需要 1 个节点"

    nodes = []
    node_map = {}
    seen_names = set()
    for idx, rn in enumerate(raw_nodes):
        if not isinstance(rn, dict):
            continue
        nid = str(rn.get("id") or "").strip() or f"n_{uuid.uuid4().hex[:6]}"
        if nid in node_map:
            return None, f"存在重复的节点 ID：{nid}"
        nname = str(rn.get("name") or f"节点{idx + 1}").strip() or f"节点{idx + 1}"
        if "." in nname or "}" in nname or "{" in nname:
            return None, f"节点名称「{nname}」不能包含 .、{{ 或 }} 字符（避免破坏上游变量语法）"
        if nname.lower() in seen_names:
            return None, f"节点名称「{nname}」重复，请保持每个节点名称唯一（便于上游模板引用）"
        seen_names.add(nname.lower())
        try:
            stage = int(rn.get("stage", idx + 1))
        except (TypeError, ValueError):
            return None, f"节点「{nname}」的阶段序号必须为正整数"
        if stage < 1:
            return None, f"节点「{nname}」的阶段序号必须从 1 开始"
        ptpl = str(rn.get("prompt_template") or "")
        out_cfg = _normalize_output(rn.get("output"))
        if out_cfg["mode"] == "extract_block" and not out_cfg["start_tag"].strip():
            return None, f"节点「{nname}」选择了「区块提取」模式，但起始标记不能为空"
        node_obj = {
            "id": nid,
            "name": nname,
            "stage": stage,
            "prompt_template": ptpl,
            "output": out_cfg,
        }
        nodes.append(node_obj)
        node_map[nid] = node_obj

    if not nodes:
        return None, "主要/备用协作至少需要 1 个有效节点"

    # Sort nodes deterministically by (stage, original order)
    nodes.sort(key=lambda n: n["stage"])

    if ctype == "backup":
        # Backup collab MUST be strictly serial: 1 node per stage, strictly increasing stages, canonical linear chain
        stages = [n["stage"] for n in nodes]
        if len(set(stages)) != len(stages):
            return None, "备用协作只能是纯串行流程：禁止两个节点使用相同的阶段序号"
        edges = [
            {"from": nodes[i]["id"], "to": nodes[i + 1]["id"]}
            for i in range(len(nodes) - 1)
        ]
    else:
        raw_edges = raw.get("edges") if isinstance(raw.get("edges"), list) else []
        edges = []
        seen_e = set()
        for re_item in raw_edges:
            if not isinstance(re_item, dict):
                continue
            src = str(re_item.get("from") or "").strip()
            dst = str(re_item.get("to") or "").strip()
            if src not in node_map or dst not in node_map:
                return None, f"连线引用了不存在的节点：{src} -> {dst}"
            if src == dst:
                return None, f"节点「{node_map[src]['name']}」不能连向自己"
            if node_map[src]["stage"] >= node_map[dst]["stage"]:
                return None, (
                    f"连线「{node_map[src]['name']}(#{node_map[src]['stage']}) → "
                    f"{node_map[dst]['name']}(#{node_map[dst]['stage']})」非法："
                    "连线必须从较小数字序号指向较大数字序号（同数字为并行阶段，禁止互连）"
                )
            key = (src, dst)
            if key not in seen_e:
                seen_e.add(key)
                edges.append({"from": src, "to": dst})

    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "builtin": builtin,
        "description": desc,
        "nodes": nodes,
        "edges": edges,
    }, ""


# ---------------------------------------------------------------------------
# Generic Block Extraction & Key-Value Parsing (Zero Protocol Hardcoding)
# ---------------------------------------------------------------------------

def _build_flexible_start_re(tag):
    """Build a tolerant regex matching a configured start_tag (handles code fences, bold, headings, line breaks inside brackets)."""
    t = str(tag or "").strip()
    if not t:
        return None
    # Special convenience: if tag looks like [SOME_TAG], tolerate syntax-highlighted newline splits [\nSOME_TAG\n]
    m_br = re.match(r"^\[(.+)\]$", t)
    if m_br:
        inner = re.escape(m_br.group(1).strip())
        core = rf"\[\s*{inner}\s*\]"
    else:
        core = re.escape(t)
    # Match start of line (or start of text), optional heading / bold/italic wrapper
    # (unclosed opening code fences before start_tag are stripped cleanly via parity check in extract_node_output)
    return re.compile(
        r"(?:^|\n)[ \t]*(?:#{1,6}[ \t]+)?(?:\*{1,3}|_{1,2})?"
        + core
        + r"(?:\*{1,3}|_{1,2})?",
        re.IGNORECASE,
    )


def _build_flexible_end_re(tag):
    t = str(tag or "").strip()
    if not t:
        return None
    m_br = re.match(r"^\[(.+)\]$", t)
    if m_br:
        inner = re.escape(m_br.group(1).strip())
        core = rf"\[\s*{inner}\s*\]"
    else:
        core = re.escape(t)
    return re.compile(
        r"(?:\*{1,3}|_{1,2})?" + core + r"(?:\*{1,3}|_{1,2})?[ \t]*(?:\n[ \t]*```[ \t]*)?",
        re.IGNORECASE,
    )


def _strip_surrounding_code_fence(text):
    s = str(text or "").strip()
    m = re.match(r"^```[a-zA-Z0-9_-]*[ \t]*\n(.*?)\n?```$", s, flags=re.S)
    if m:
        return m.group(1).strip()
    # Strip dangling trailing closing fence if opener was stripped before the start tag
    s = re.sub(r"\n?```[ \t]*$", "", s).strip()
    return s


def parse_generic_kv(block_text):
    """Parse generic `key: value` / multiline bullet fields from an extracted block.

    Supports both well-formatted multiline key:value blocks and inline-glued keys
    for known common keys (participants/queue/user_msg/task_plan/prev_turns/handoff/prompt_parts/shared_snapshot).
    """
    body = _strip_surrounding_code_fence(block_text)
    if not body:
        return {}
    known_glued = (
        "summary", "participants", "queue", "user_msg", "task_plan",
        "prev_turns", "handoff", "prompt_parts", "shared_snapshot",
    )
    line_kv_re = re.compile(r"^\s*\*{0,2}([A-Za-z_][A-Za-z0-9_\-]{0,39})\*{0,2}\s*[:：](?!//)\s*(.*)$")
    bullet_re = re.compile(r"^\s*[-*•]\s+")
    line_starts = sum(1 for ln in body.splitlines() if not bullet_re.match(ln) and line_kv_re.match(ln))
    if line_starts < 2:
        glued_re = re.compile(
            r"(?<!\n)(?<!_)(?:[ \t]*\*{0,2})(" + "|".join(known_glued) + r")\*{0,2}\s*[:：](?!//)",
            re.IGNORECASE,
        )
        normalized = glued_re.sub(lambda m: f"\n{m.group(1).lower()}: ", body)
    else:
        normalized = body

    known_glued_set = set(known_glued)
    buckets = {}
    order = []
    cur_key = None
    saw_blank = False
    for raw_line in normalized.splitlines():
        clean_line = raw_line.strip()
        if not clean_line:
            saw_blank = True
            continue
        if clean_line in ("```", "~~~") or re.match(r"^```[a-zA-Z0-9_-]+$", clean_line):
            continue
        is_bullet = bool(bullet_re.match(raw_line))
        is_indented = bool(re.match(r"^(?:[ \t]{2,}|\t)", raw_line))
        m = None if (is_bullet or (is_indented and cur_key is not None)) else line_kv_re.match(raw_line)
        # Inside list fields (e.g. prev_turns / prompt_parts), treat non-blank `Role: text` lines as list items
        if m and cur_key in LIST_KV_FIELDS and not saw_blank and m.group(1).strip().lower() not in known_glued_set:
            m = None
        if m:
            k = m.group(1).strip().lower()
            v = re.sub(r"^\*{1,2}|\*{1,2}$", "", m.group(2).strip()).strip()
            cur_key = k
            saw_blank = False
            if k not in buckets:
                buckets[k] = []
                order.append(k)
            if v:
                buckets[k].append(v)
        elif cur_key is not None:
            saw_blank = False
            if cur_key in SINGLE_LINE_KV_FIELDS and buckets[cur_key]:
                continue
            buckets[cur_key].append(clean_line)

    out = {}
    for k in order:
        val = "\n".join(buckets[k]).strip()
        if val:
            out[k] = val
    return out


def _format_kv_list(val):
    raw_lines = [ln.strip() for ln in str(val).splitlines() if ln.strip()]
    if not raw_lines:
        return []
    if len(raw_lines) == 1 and raw_lines[0].upper() == "NONE":
        return ["NONE"]
    out = []
    for ln in raw_lines:
        if re.match(r"^[-*•]\s+", ln):
            out.append("- " + re.sub(r"^[-*•]\s+", "", ln))
        else:
            out.append(f"- {ln}")
    return out


def format_kv_fields_block(fields_dict):
    """Format parsed KV fields into clean CommonMark-safe text with blank lines after list/handoff blocks."""
    if not fields_dict:
        return ""
    keys = [k for k in PREFERRED_KV_ORDER if fields_dict.get(k)]
    for k in fields_dict:
        if k not in keys and k not in ("participants", "queue", "user_msg") and fields_dict.get(k):
            keys.append(k)
    if not keys:
        return ""
    # Preserve shared_snapshot: NONE only when structured task_plan/prev_turns/prompt_parts fields are used
    if any(k in keys for k in ("task_plan", "prev_turns", "prompt_parts")) and "shared_snapshot" not in keys:
        keys.append("shared_snapshot")
        fields_dict = {**fields_dict, "shared_snapshot": "NONE"}

    lines = []
    for idx, k in enumerate(keys):
        val = str(fields_dict[k])
        if k in LIST_KV_FIELDS:
            items = _format_kv_list(val)
            if len(items) == 1 and items[0] == "NONE":
                lines.append(f"{k}: NONE")
            elif items:
                lines.append(f"{k}:")
                lines.extend(items)
                if idx + 1 < len(keys):
                    lines.append("")
        elif "\n" in val:
            lines.append(f"{k}:\n{val}")
            if k == "handoff" and idx + 1 < len(keys) and keys[idx + 1] == "prompt_parts":
                lines.append("")
        else:
            lines.append(f"{k}: {val}")
            if k == "handoff" and idx + 1 < len(keys) and keys[idx + 1] == "prompt_parts":
                lines.append("")
    return "\n".join(lines).strip()


def extract_node_output(raw_reply, output_cfg):
    """Process one node's raw reply according to its generic output_cfg.

    Returns dict:
      {
        "visible_text": str,       # text to show to user (if show_to_user is True)
        "extracted_text": str,     # payload passed to downstream nodes (empty for final_only)
        "matched_block": bool,     # whether extract_block found start_tag (+ end_tag)
        "fields": dict,            # parsed key->val dict when parse_kv=True
        "degraded": bool,          # True when block missing and fallback_full used
      }
    """
    raw = str(raw_reply or "").strip()
    cfg = _normalize_output(output_cfg)
    mode = cfg["mode"]
    start_tag = cfg["start_tag"].strip()
    end_tag = cfg["end_tag"].strip()
    strip_tag = cfg["strip_tag"]

    if mode == "full_text":
        return {
            "visible_text": raw,
            "extracted_text": raw,
            "matched_block": True,
            "fields": {},
            "degraded": False,
        }

    def _strip_unclosed_trailing_fence(s):
        if s.count("```") % 2 == 1:
            stripped = re.sub(r"\n?```[a-zA-Z0-9_-]*\s*$", "", s).strip()
            return stripped, (stripped != s.strip())
        return s.strip(), False

    # Helper to locate tag block (used by extract_block, and optionally by final_only when strip_tag + start_tag set)
    matched = False
    visible = raw
    block_body = ""
    if start_tag:
        start_re = _build_flexible_start_re(start_tag)
        matches = list(start_re.finditer(raw)) if start_re else []
        if matches:
            if end_tag:
                end_re = _build_flexible_end_re(end_tag)
                saw_paired_end = False
                for m in reversed(matches):
                    em = end_re.search(raw, m.end()) if end_re else None
                    if em:
                        saw_paired_end = True
                        cand_body = _strip_surrounding_code_fence(raw[m.end():em.start()])
                        if mode == "extract_block" and not cand_body.strip():
                            continue
                        matched = True
                        block_body = cand_body
                        if strip_tag:
                            before, stripped_open = _strip_unclosed_trailing_fence(raw[:m.start()].rstrip())
                            after = raw[em.end():].lstrip()
                            if stripped_open:
                                after = re.sub(r"^```[ \t]*(?:\n|$)", "", after).lstrip()
                            visible = "\n\n".join(p for p in (before, after) if p).strip()
                        break
                if not matched and not saw_paired_end:
                    m = matches[-1]
                    after_start = raw[m.end():]
                    if re.match(r"^[ \t]*(?:\n|$|\*{0,2}[A-Za-z_][A-Za-z0-9_\-]{0,39}\*{0,2}\s*[:：])", after_start):
                        cand_body = _strip_surrounding_code_fence(after_start)
                        if mode != "extract_block" or cand_body.strip():
                            matched = True
                            block_body = cand_body
                            if strip_tag:
                                visible, _ = _strip_unclosed_trailing_fence(raw[:m.start()].rstrip())
            else:
                m = matches[-1]
                after_start = raw[m.end():]
                if re.match(r"^[ \t]*(?:\n|$|\*{0,2}[A-Za-z_][A-Za-z0-9_\-]{0,39}\*{0,2}\s*[:：])", after_start):
                    cand_body = _strip_surrounding_code_fence(after_start)
                    if mode != "extract_block" or cand_body.strip():
                        matched = True
                        block_body = cand_body
                        if strip_tag:
                            visible, _ = _strip_unclosed_trailing_fence(raw[:m.start()].rstrip())

    if mode == "final_only":
        return {
            "visible_text": visible,
            "extracted_text": "",
            "matched_block": matched,
            "fields": {},
            "degraded": False,
        }

    # mode == "extract_block"
    if matched:
        fields = parse_generic_kv(block_body) if cfg["parse_kv"] else {}
        return {
            "visible_text": visible,
            "extracted_text": block_body,
            "matched_block": True,
            "fields": fields,
            "degraded": False,
        }

    # Block was NOT found!
    return {
        "visible_text": raw,
        "extracted_text": raw if cfg["missing_policy"] == "fallback_full" else "",
        "matched_block": False,
        "fields": {},
        "degraded": (cfg["missing_policy"] == "fallback_full"),
    }


def merge_upstream_kv_fields(upstream_records):
    """Merge parsed key-value fields from one or more upstream node records.

    Each record: {"node_name": str, "role": str, "extracted_text": str, "fields": dict}.
    """
    if not upstream_records:
        return {}
    if len(upstream_records) == 1:
        return dict(upstream_records[0].get("fields") or {})

    merged = {}
    multi_sources = defaultdict(list)
    for rec in upstream_records:
        label = rec.get("node_name") or rec.get("role") or "上游"
        for k, v in (rec.get("fields") or {}).items():
            if not v:
                continue
            multi_sources[k].append((label, v))

    for k, pairs in multi_sources.items():
        if k in LIST_KV_FIELDS:
            lines = []
            for _, v in pairs:
                items = _format_kv_list(v)
                for it in items:
                    if it != "NONE" and it not in lines:
                        lines.append(it)
            merged[k] = "\n".join(lines) if lines else "NONE"
        elif len(pairs) == 1:
            merged[k] = pairs[0][1]
        else:
            merged[k] = "\n".join(f"[{lbl}] {v}" for lbl, v in pairs)
    return merged


def render_collab_prompt(tpl_text, variables, upstream_by_name=None, format_hint=""):
    """Single-pass template renderer (prevents recursive re-expansion of user/upstream text)."""
    upstream_by_name = upstream_by_name or {}
    optional_whole_line = {"{upstream_fields}", "{upstream_outputs}", "{carried_block}", "{fault_note}"}
    token_re = re.compile(r"\{upstream\.([^.{}\n]+)(?:\.([^.{}\n]+))?\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")

    def _resolve_token(m):
        u_target = m.group(1)
        if u_target is not None:
            target_name = u_target.strip()
            field_name = (m.group(2) or "").strip().lower()
            rec = upstream_by_name.get(target_name)
            if rec is None:
                for k, v in upstream_by_name.items():
                    if k.lower() == target_name.lower():
                        rec = v
                        break
            if rec is None:
                return ""
            if field_name:
                return str((rec.get("fields") or {}).get(field_name) or "")
            return str(rec.get("extracted_text") or "")
        var_name = m.group(3)
        if var_name in variables:
            return str(variables[var_name])
        return m.group(0)

    out_lines = []
    for raw_line in str(tpl_text or "").splitlines():
        stripped = raw_line.strip()
        if stripped in optional_whole_line:
            key = stripped[1:-1]
            val = str(variables.get(key) or "")
            if not val:
                continue
            out_lines.append(val)
            continue
        had_only_ref = bool(re.fullmatch(r"\s*\{upstream\.[^}\n]+\}\s*", raw_line))
        rendered = token_re.sub(_resolve_token, raw_line)
        if had_only_ref and not rendered.strip():
            continue
        out_lines.append(rendered)

    result = "\n".join(out_lines)
    hint = str(format_hint or "").strip()
    if hint and hint not in result:
        result = result.rstrip() + "\n\n" + hint
    return result


# ---------------------------------------------------------------------------
# Persistent Store
# ---------------------------------------------------------------------------

class CollabStore:
    """Thread-safe persistent store for Main / Backup / Parallel collaboration configs."""

    def __init__(self, on_change=None):
        self._lock = threading.RLock()
        self._on_change = on_change
        self.path = None
        items = make_builtin_collabs()
        items.update(make_groupai_starter_collabs())
        self._order = list(items.keys())
        self._items = items

    def set_on_change(self, fn):
        self._on_change = fn

    def configure(self, path):
        self.path = path
        if not path:
            return
        if not os.path.isfile(path):
            with self._lock:
                self._save_locked()
            return
        try:
            data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            builtins = make_builtin_collabs()
            loaded = {}
            order = []
            changed_on_load = False
            for raw in data.get("collabs") or []:
                if not isinstance(raw, dict):
                    continue
                raw_id = str(raw.get("id") or "").strip()
                is_true_builtin = raw_id in builtins
                if bool(raw.get("builtin")) != is_true_builtin:
                    changed_on_load = True
                norm, err = normalize_and_validate_collab(raw, allow_builtin=is_true_builtin)
                if err or not norm:
                    continue
                if norm["id"] in loaded:
                    continue
                norm["builtin"] = is_true_builtin
                loaded[norm["id"]] = norm
                order.append(norm["id"])
            for bid, bobj in builtins.items():
                if bid not in loaded:
                    loaded[bid] = bobj
                    order.insert(0, bid)
                    changed_on_load = True
            with self._lock:
                self._items = loaded
                self._order = order
                if changed_on_load:
                    self._save_locked()
        except Exception:
            pass

    def _save_locked(self):
        path = self.path
        if not path:
            return
        payload = self._snapshot_locked()
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            for attempt in range(4):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.05)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    @staticmethod
    def _deep_copy_item(item):
        return json.loads(json.dumps(item, ensure_ascii=False))

    def _snapshot_locked(self):
        return {
            "collabs": [self._deep_copy_item(self._items[cid]) for cid in self._order if cid in self._items],
        }

    def snapshot(self):
        with self._lock:
            return self._snapshot_locked()

    def get(self, cid):
        cid = str(cid or "").strip()
        if not cid:
            return None
        with self._lock:
            item = self._items.get(cid)
            return self._deep_copy_item(item) if item else None

    def _emit_change(self, snap, event="updated", cid=""):
        if self._on_change:
            try:
                self._on_change(snap, event=event, collab_id=cid)
            except Exception:
                pass

    def create(self, raw):
        payload = dict(raw or {})
        ctype = str(payload.get("type") or "main").strip().lower()
        if ctype not in VALID_COLLAB_TYPES:
            return {"ok": False, "error": f"不支持的协作类型：{ctype}"}
        payload["id"] = f"col_{uuid.uuid4().hex[:8]}"
        payload["builtin"] = False
        if not str(payload.get("name") or "").strip():
            label = {"main": "主要协作", "backup": "备用协作", "parallel": "并行豁免（标记）"}[ctype]
            with self._lock:
                cnt = sum(1 for x in self._items.values() if x["type"] == ctype) + 1
            payload["name"] = f"自定义{label} {cnt}"

        # Populate sensible default starter template if nodes/prompt omitted
        builtins = make_builtin_collabs()
        if ctype == "parallel" and not str(payload.get("prompt_template") or "").strip():
            payload["prompt_template"] = builtins["builtin_parallel"]["prompt_template"]
            payload.setdefault("output", builtins["builtin_parallel"]["output"])
        elif ctype in ("main", "backup") and not payload.get("nodes"):
            src = builtins["builtin_main"] if ctype == "main" else builtins["builtin_backup"]
            payload["nodes"] = self._deep_copy_item(src["nodes"])
            payload["edges"] = self._deep_copy_item(src["edges"])

        norm, err = normalize_and_validate_collab(payload, allow_builtin=False)
        if err:
            return {"ok": False, "error": err}
        with self._lock:
            self._items[norm["id"]] = norm
            self._order.append(norm["id"])
            self._save_locked()
            snap = self._snapshot_locked()
        self._emit_change(snap, event="created", cid=norm["id"])
        return {"ok": True, "collab": self._deep_copy_item(norm), "collabs": snap["collabs"]}

    def save(self, raw):
        if not isinstance(raw, dict):
            return {"ok": False, "error": "配置格式无效"}
        cid = str(raw.get("id") or "").strip()
        with self._lock:
            existing = self._items.get(cid)
            if not existing:
                return {"ok": False, "error": "协作配置不存在"}
            is_builtin = bool(existing.get("builtin"))
            # Disallow changing type of an existing config so bound groups never break type invariants
            if str(raw.get("type") or existing["type"]).strip().lower() != existing["type"]:
                return {"ok": False, "error": "不允许修改已有协作配置的类型（主/备/并行）"}
            merged = dict(raw)
            merged["id"] = cid
            merged["type"] = existing["type"]
            merged["builtin"] = is_builtin
            norm, err = normalize_and_validate_collab(merged, allow_builtin=is_builtin)
            if err:
                return {"ok": False, "error": err}
            self._items[cid] = norm
            self._save_locked()
            snap = self._snapshot_locked()
        self._emit_change(snap, event="updated", cid=cid)
        return {"ok": True, "collab": self._deep_copy_item(norm), "collabs": snap["collabs"]}

    def delete(self, cid):
        cid = str(cid or "").strip()
        with self._lock:
            existing = self._items.get(cid)
            if not existing:
                return {"ok": False, "error": "协作配置不存在"}
            if existing.get("builtin"):
                return {"ok": False, "error": "内置默认模板不可删除（可点击「恢复默认」）"}
            self._items.pop(cid, None)
            if cid in self._order:
                self._order.remove(cid)
            self._save_locked()
            snap = self._snapshot_locked()
        self._emit_change(snap, event="deleted", cid=cid)
        return {"ok": True, "collabs": snap["collabs"]}

    def reset_builtin(self, cid=""):
        builtins = make_builtin_collabs()
        cid = str(cid or "").strip()
        targets = [cid] if cid else list(builtins.keys())
        with self._lock:
            for tid in targets:
                if tid not in builtins:
                    return {"ok": False, "error": "该配置不是内置模板"}
                self._items[tid] = builtins[tid]
                if tid not in self._order:
                    self._order.insert(0, tid)
            self._save_locked()
            snap = self._snapshot_locked()
        self._emit_change(snap, event="updated", cid=cid)
        return {"ok": True, "collabs": snap["collabs"]}
