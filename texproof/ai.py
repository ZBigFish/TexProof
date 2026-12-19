"""AI-assisted polishing on top of a locally configured OpenAI-compatible API.

The service keeps one paper-level "card" (a small, reusable brief) and sends
only the target paragraph plus its neighbours with each new session.  Chat
turns are retained only for the same round/action/target; accepted edits are
written through the normal snapshot workflow.
"""

from __future__ import annotations

import json
import re
import threading
import time
import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .document import Block, Document, tokens_to_plain
from .store import Store, StoreError, now_iso, read_text_file


MAX_TARGET_CHARS = 18000
MAX_PROMPT_CHARS = 2000
_NEIGHBOR_KINDS = {"paragraph", "abstract", "list_item"}

# Official DeepSeek list prices (CNY per one million tokens), fetched from
# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ on 2026-12-18.
# Peak hours are Beijing time, Monday-Friday, excluding Chinese statutory
# holidays.  All other hours are off-peak and cost half of the peak price.
_CN_TZ = timezone(timedelta(hours=8))
_OFFICIAL_DEEPSEEK_HOST = "api.deepseek.com"
_PRICE_TABLE = {
    "flash": {
        "cache_hit": (0.02, 0.04),
        "cache_miss": (1.0, 2.0),
        "output": (4.0, 8.0),
    },
    "pro": {
        "cache_hit": (0.15, 0.30),
        "cache_miss": (4.5, 9.0),
        "output": (13.5, 27.0),
    },
}
_HOLIDAY_RANGES = (
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
    ("2027-01-01", "2027-01-03"),
    ("2027-02-05", "2027-02-13"),
    ("2027-04-03", "2027-04-05"),
    ("2027-05-01", "2027-05-05"),
    ("2027-06-09", "2027-06-09"),
    ("2027-09-15", "2027-09-15"),
    ("2027-10-01", "2027-10-07"),
)


def _date_range(first: str, last: str) -> set[date]:
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    return {start + timedelta(days=offset) for offset in range((end - start).days + 1)}


_HOLIDAY_DATES: set[date] = set()
for _first, _last in _HOLIDAY_RANGES:
    _HOLIDAY_DATES.update(_date_range(_first, _last))
_HOLIDAY_CALENDAR_YEARS = {d.year for d in _HOLIDAY_DATES}


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _price_family(model: str) -> str | None:
    """Map current/legacy official model names to the official price family."""
    name = (model or "").strip().lower()
    if name in {
        "deepseek-flash",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-1214",
        "deepseek-v4-1-flash",
        "deepseek-v4-1-flash-1214",
    } or name.startswith("deepseek-flash-") or name.startswith("deepseek-v4-flash-"):
        return "flash"
    if name in {"deepseek-v4-pro"} or name.startswith("deepseek-v4-pro-"):
        return "pro"
    return None


def _is_peak_time(at: datetime) -> bool:
    bj = at.astimezone(_CN_TZ)
    if bj.weekday() >= 5 or bj.date() in _HOLIDAY_DATES:
        return False
    minutes = bj.hour * 60 + bj.minute
    return (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)


def _normalize_usage(
    raw_usage: Any,
    *,
    protocol: str,
    settings: dict[str, Any],
    served_model: str,
    at: datetime | None = None,
) -> dict[str, Any]:
    """Normalize OpenAI/Anthropic/DeepSeek usage fields without guessing."""
    raw = raw_usage if isinstance(raw_usage, dict) else {}
    reported = bool(raw)
    prompt_tokens = _optional_int(raw.get("prompt_tokens"))
    input_tokens = _optional_int(raw.get("input_tokens"))
    completion_tokens = _optional_int(raw.get("completion_tokens"))
    output_tokens = _optional_int(raw.get("output_tokens"))
    cache_hit = _optional_int(raw.get("prompt_cache_hit_tokens"))
    cache_miss = _optional_int(raw.get("prompt_cache_miss_tokens"))
    cache_read = _optional_int(raw.get("cache_read_input_tokens"))
    cache_creation = _optional_int(raw.get("cache_creation_input_tokens"))
    details = raw.get("prompt_tokens_details")
    cached_detail = _optional_int(details.get("cached_tokens")) if isinstance(details, dict) else None
    cache_reported = False
    input_total = 0
    hit: int | None = None
    miss: int | None = None
    anthropic_shape = input_tokens is not None and prompt_tokens is None
    if anthropic_shape:
        input_total = (input_tokens or 0) + (cache_read or 0) + (cache_creation or 0)
        if cache_read is not None or cache_creation is not None:
            cache_reported = True
            hit = cache_read or 0
            miss = (input_tokens or 0) + (cache_creation or 0)
    else:
        input_total = prompt_tokens if prompt_tokens is not None else (cache_hit or 0) + (cache_miss or 0)
        if cache_hit is not None or cache_miss is not None:
            cache_reported = True
            hit = cache_hit or 0
            miss = cache_miss if cache_miss is not None else max(0, input_total - hit)
        elif cached_detail is not None:
            cache_reported = True
            hit = cached_detail
            miss = max(0, input_total - hit)
        elif cache_read is not None:
            cache_reported = True
            hit = cache_read
            miss = max(0, input_total - hit)
    output_total = completion_tokens if completion_tokens is not None else (output_tokens or 0)
    total_tokens = _optional_int(raw.get("total_tokens"))
    if total_tokens is None:
        total_tokens = input_total + output_total
    reasoning_tokens = None
    for details_key in ("completion_tokens_details", "output_tokens_details"):
        details_obj = raw.get(details_key)
        if isinstance(details_obj, dict):
            reasoning_tokens = _optional_int(details_obj.get("reasoning_tokens"))
            if reasoning_tokens is not None:
                break
    if reasoning_tokens is None:
        reasoning_tokens = _optional_int(raw.get("reasoning_tokens"))

    at = at or datetime.now(timezone.utc)
    record: dict[str, Any] = {
        "usage_reported": reported,
        "prompt_tokens": input_total,
        "completion_tokens": output_total,
        "total_tokens": total_tokens,
        "cache_hit_tokens": hit if cache_reported else None,
        "cache_miss_tokens": miss if cache_reported else None,
        "cache_reported": cache_reported,
        "reasoning_tokens": reasoning_tokens,
        "requested_model": str(settings.get("model") or ""),
        "served_model": served_model or str(settings.get("model") or ""),
        "protocol": protocol,
        "at": now_iso(),
        "priced": False,
        "cost_cny": None,
        "peak": None,
        "price_family": None,
        "pricing_reason": None,
        "cache_assumed_miss": False,
    }
    base_url = str(settings.get("base_url") or "")
    host = (urlsplit(base_url).hostname or "").lower()
    family = _price_family(str(settings.get("model") or "")) or _price_family(served_model)
    if not reported:
        record["pricing_reason"] = "usage_not_reported"
    elif host != _OFFICIAL_DEEPSEEK_HOST:
        record["pricing_reason"] = "non_official_endpoint"
    elif family is None:
        record["pricing_reason"] = "unknown_model"
    else:
        peak = _is_peak_time(at)
        cache_reported_for_price = cache_reported and hit is not None and miss is not None
        hit_for_price = hit if cache_reported_for_price else 0
        miss_for_price = miss if cache_reported_for_price else input_total
        rates = _PRICE_TABLE[family]
        idx = 1 if peak else 0
        cost = (
            hit_for_price * rates["cache_hit"][idx]
            + miss_for_price * rates["cache_miss"][idx]
            + output_total * rates["output"][idx]
        ) / 1_000_000
        record.update(
            {
                "priced": True,
                "cost_cny": cost,
                "peak": peak,
                "price_family": family,
                "cache_assumed_miss": not cache_reported_for_price,
            }
        )
    return record


def _aggregate_usage(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(entries)
    cache_rows = [r for r in rows if r.get("cache_reported")]
    priced_rows = [r for r in rows if r.get("priced")]
    all_priced = bool(rows) and len(priced_rows) == len(rows)
    return {
        "calls": len(rows),
        "reported_calls": sum(1 for r in rows if r.get("usage_reported")),
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
        "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
        "cache_hit_tokens": sum(int(r.get("cache_hit_tokens") or 0) for r in cache_rows) if cache_rows else None,
        "cache_reported_calls": len(cache_rows),
        "cache_assumed_miss_calls": sum(1 for r in priced_rows if r.get("cache_assumed_miss")),
        "priced_calls": len(priced_rows),
        "cost_cny": sum(float(r.get("cost_cny") or 0) for r in priced_rows) if all_priced else None,
        "currency": "CNY" if all_priced else None,
    }


def _usage_snapshot(store: Store, pid: str, rid: str, request_entries: list[dict[str, Any]]) -> dict[str, Any]:
    rows = store.get_ai_usage(pid)
    request_usage = _aggregate_usage(request_entries)
    request_usage["card_calls"] = sum(1 for row in request_entries if row.get("kind") == "paper_card")
    return {
        "request": request_usage,
        "round": _aggregate_usage([r for r in rows if r.get("round_id") == rid]),
        "project": _aggregate_usage(rows),
        "pricing_note": "官网价估算；按北京时间谷峰时段（2026–2027 法定节假日表）",
    }


def _usage_entry(record: dict[str, Any], *, round_id: str, action: str, kind: str, session_key: str | None) -> dict[str, Any]:
    entry = dict(record)
    entry.update(
        {
            "round_id": round_id,
            "action": action,
            "kind": kind,
            "session_key": session_key,
        }
    )
    return entry


class AIError(StoreError):
    def __init__(self, message: str, status: int = 502, code: str = "ai_error"):
        super().__init__(message, status, code)


# --------------------------------------------------------------------------
# Local settings and HTTP transport
# --------------------------------------------------------------------------

def _endpoint_url(base_url: str, protocol: str) -> str:
    base = base_url.strip().rstrip("/")
    if protocol == "anthropic":
        if base.endswith("/v1/messages"):
            return base
        if base.endswith("/v1"):
            return base + "/messages"
        return base + "/v1/messages"
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _upstream_detail(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    try:
        obj = json.loads(text)
        err = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return re.sub(r"\s+", " ", err["message"])[:500]
    except Exception:
        pass
    return re.sub(r"\s+", " ", text)[:500] or "没有返回错误详情"


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif isinstance(part.get("content"), str):
                    parts.append(part["content"])
        return "".join(parts)
    return ""


class AIClient:
    def __init__(self, settings: dict[str, Any]):
        self.settings = settings

    def chat(self, messages: list[dict[str, str]], *, max_tokens: int = 4096, timeout: float = 150.0) -> dict[str, Any]:
        base_url = str(self.settings.get("base_url") or "").strip()
        api_key = str(self.settings.get("api_key") or "").strip()
        model = str(self.settings.get("model") or "").strip()
        protocol = str(self.settings.get("protocol") or "openai")
        if not (base_url and api_key and model):
            raise AIError("还没有配置 AI 接口。请先打开「AI 设置」填写 API 地址、API Key 和模型。", 409, "ai_not_configured")
        url = _endpoint_url(base_url, protocol)
        effort = str(self.settings.get("reasoning_effort") or "").strip()
        if protocol == "anthropic":
            system_parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
            dialogue = [
                {"role": m.get("role"), "content": str(m.get("content") or "")}
                for m in messages
                if m.get("role") in ("user", "assistant")
            ]
            payload: dict[str, Any] = {
                "model": model,
                "messages": dialogue,
                "max_tokens": max_tokens,
                "stream": False,
            }
            if system_parts:
                payload["system"] = "\n\n".join(system_parts)
            if effort:
                if effort == "off":
                    payload["thinking"] = {"type": "disabled"}
                elif effort in ("low", "high", "max"):
                    payload["output_config"] = {"effort": effort}
                else:
                    raise AIError(
                        "Anthropic Messages 协议支持 off / low / high / max 思考档位；"
                        "请把档位改为 high（接近「中等」），或切换到 OpenAI 兼容协议。",
                        400,
                        "ai_unsupported_effort",
                    )
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        else:
            protocol = "openai"
            payload = {
                "model": model,
                "messages": messages,
                "stream": False,
                "max_tokens": max_tokens,
            }
            if effort:
                payload["reasoning_effort"] = effort
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }

        def call_once(payload_: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = Request(url, data=json.dumps(payload_, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
            try:
                with urlopen(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    raw = resp.read(10 * 1024 * 1024)
            except HTTPError as exc:
                raw = exc.read() if hasattr(exc, "read") else b""
                detail = _upstream_detail(raw)
                if protocol == "openai" and (
                    exc.code == 400
                    and "reasoning_effort" in payload_
                    and "reasoning_effort" in detail.lower()
                ):
                    payload_ = dict(payload_)
                    payload_.pop("reasoning_effort", None)
                    return call_once(payload_)
                raise AIError(f"AI 接口返回 {exc.code}：{detail}", 502, "ai_upstream_error") from exc
            except (URLError, TimeoutError, OSError) as exc:
                raise AIError(f"无法连接 AI 接口：{getattr(exc, 'reason', exc)}", 502, "ai_upstream_unreachable") from exc
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise AIError("AI 接口返回的不是 JSON。", 502, "ai_invalid_response") from exc
            if not isinstance(data, dict):
                raise AIError("AI 接口返回格式异常。", 502, "ai_invalid_response")
            if status >= 400:
                raise AIError(f"AI 接口返回 {status}。", 502, "ai_upstream_error")
            return status, data

        _, data = call_once(payload)
        if protocol == "anthropic":
            content = _content_text(data.get("content")).strip()
            if not content:
                raise AIError("AI 接口没有返回文本内容。", 502, "ai_invalid_response")
        else:
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise AIError("AI 接口没有返回 choices。", 502, "ai_invalid_response")
            msg = choices[0].get("message")
            content = _content_text(msg.get("content") if isinstance(msg, dict) else None).strip()
        if not content:
            raise AIError("AI 接口返回了空内容，请稍后重试。", 502, "ai_empty_response")
        served_model = str(data.get("model") or model)
        usage_record = _normalize_usage(
            data.get("usage"),
            protocol=protocol,
            settings=self.settings,
            served_model=served_model,
        )
        return {
            "content": content,
            "model": served_model,
            "usage": usage_record,
        }


def _draft_settings(store: Store, draft: dict[str, Any]) -> dict[str, Any]:
    """Merge an unsaved settings form with the stored key for a test call."""
    stored = store.get_ai_settings_private()
    base_url = str(draft.get("base_url") if draft.get("base_url") is not None else stored["base_url"]).strip().rstrip("/")
    model = str(draft.get("model") if draft.get("model") is not None else stored["model"]).strip()
    effort = str(draft.get("reasoning_effort") if draft.get("reasoning_effort") is not None else stored["reasoning_effort"]).strip().lower()
    key = str(draft.get("api_key") or "").strip() or stored["api_key"]
    protocol = str(draft.get("protocol") if draft.get("protocol") is not None else stored.get("protocol", "openai")).strip()
    if protocol not in ("openai", "anthropic"):
        raise AIError("接口协议无效。", 400, "invalid_ai_settings")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AIError("API 地址需要以 https:// 或 http:// 开头。", 400, "invalid_ai_settings")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise AIError("远程 API 地址必须使用 HTTPS；只有本机地址可以使用 HTTP。", 400, "invalid_ai_settings")
    if not model:
        raise AIError("请填写模型名称。", 400, "invalid_ai_settings")
    if not key:
        raise AIError("请填写 API Key。", 400, "invalid_ai_settings")
    return {"protocol": protocol, "base_url": base_url, "api_key": key, "model": model, "reasoning_effort": effort}


def test_ai_connection(store: Store, draft: dict[str, Any]) -> dict[str, Any]:
    settings = _draft_settings(store, draft)
    client = AIClient(settings)
    start = time.perf_counter()
    reply = client.chat(
        [
            {"role": "system", "content": "You are a connection test. Reply with only the word OK."},
            {"role": "user", "content": "Reply OK."},
        ],
        max_tokens=256,
        timeout=45,
    )
    return {
        "ok": True,
        "latency_ms": int((time.perf_counter() - start) * 1000),
        "model": reply.get("model") or settings["model"],
        "reply": reply["content"][:120],
        "message": "连接成功",
    }


def _json_from_content(text: str) -> Any:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    decoder = json.JSONDecoder()
    for i, ch in enumerate(stripped):
        if ch not in "[{":
            continue
        try:
            obj, _ = decoder.raw_decode(stripped[i:])
            return obj
        except json.JSONDecodeError:
            continue
    raise AIError("AI 返回的内容不是有效 JSON，请重试。", 502, "ai_invalid_response")


def _configured(store: Store) -> dict[str, Any]:
    pub = store.get_ai_settings_public()
    if not pub.get("configured"):
        raise AIError("还没有配置 AI 接口。请先在「AI 设置」填写 API 地址、API Key 和模型。", 409, "ai_not_configured")
    return store.get_ai_settings_private()


# --------------------------------------------------------------------------
# Paper card and prompts
# --------------------------------------------------------------------------

_SYSTEM_PROMPT = """你是一名严谨的英文学术论文文字编辑（copy-editor），帮助作者在不改变研究内容与论证强度的前提下，提高论文英文表达的准确、清晰与流畅。

必须遵守：
1. 保留原意、论断强度、不确定性表述、数字、单位、引用与交叉引用。不要新增原稿没有的论断、实验、局限、免责声明或自我批评；也不要夸大贡献。
2. 保留 LaTeX 命令、数学公式、\\cite / \\ref / \\label、环境和必要的排版结构。除非用户明确要求，否则不要改动它们。
3. 遵循论文背景卡中的领域、术语和写作风格；优先使用其列出的术语与不可改动词。
4. 只修改指定范围。范围外的内容一律不得出现在结果里。
5. 只输出题目要求的 JSON 对象，不要输出 Markdown 代码块标记、解释或额外文字。
"""


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _plain_block(block: Block) -> str:
    if block.kind == "list":
        return " ".join(tokens_to_plain(item.get("tokens", [])) for item in block.items)
    if block.caption is not None:
        return block.caption
    if block.tokens:
        return tokens_to_plain(block.tokens)
    return block.core


def _card_source(doc: Document) -> dict[str, Any]:
    title_block = next((b for b in doc.blocks if b.kind == "title"), None)
    abstract_block = next((b for b in doc.blocks if b.kind == "abstract"), None)
    headings = [
        (" ".join(x for x in (b.number, b.title) if x)).strip()
        for b in doc.blocks
        if b.kind == "heading" and (b.title or b.number)
    ]
    intro_parts: list[str] = []
    in_intro = False
    intro_seen = False
    for b in doc.blocks:
        if b.kind == "heading":
            low = (b.title or "").lower()
            if "introduction" in low or low in ("intro", "1 introduction"):
                in_intro = True
                intro_seen = True
                continue
            if in_intro:
                break
        if in_intro and b.kind == "paragraph":
            intro_parts.append(_plain_block(b))
    if not intro_seen:
        for b in doc.blocks:
            if b.kind == "paragraph":
                intro_parts.append(_plain_block(b))
                if sum(map(len, intro_parts)) > 2200:
                    break
    contributions: list[str] = []
    for b in doc.blocks:
        if b.kind == "list":
            for item in b.items:
                txt = tokens_to_plain(item.get("tokens", []))
                if txt and len(contributions) < 10:
                    contributions.append(txt)
            if contributions:
                break
    conclusion_parts: list[str] = []
    in_conclusion = False
    for b in doc.blocks:
        if b.kind == "heading":
            if "conclusion" in (b.title or "").lower():
                in_conclusion = True
                continue
            if in_conclusion:
                break
        if in_conclusion and b.kind == "paragraph":
            conclusion_parts.append(_plain_block(b))
    return {
        "title": doc.title or (_plain_block(title_block) if title_block else ""),
        "abstract": _plain_block(abstract_block) if abstract_block else "",
        "headings": headings[:80],
        "introduction": _clip(" ".join(intro_parts), 3200),
        "contributions": [_clip(x, 240) for x in contributions[:8]],
        "conclusion": _clip(" ".join(conclusion_parts), 1400),
    }


def _card_fingerprint(doc: Document) -> str:
    source = _card_source(doc)
    stable = {
        "title": source["title"],
        "abstract": source["abstract"],
        "headings": source["headings"],
        "contributions": source["contributions"],
    }
    return hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _normalize_card(data: Any, draft: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise AIError("论文背景卡生成格式无效。", 502, "ai_invalid_card")

    def text(key: str, limit: int, fallback: str = "") -> str:
        value = data.get(key)
        return _clip(value, limit) if isinstance(value, str) and value.strip() else fallback

    def text_list(key: str, limit_count: int, limit_item: int) -> list[str]:
        value = data.get(key)
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(_clip(item, limit_item))
            if len(out) >= limit_count:
                break
        return out

    return {
        "field": text("field", 160, "未指定"),
        "research_problem": text("research_problem", 500),
        "approach": text("approach", 500),
        "contributions": text_list("contributions", 8, 260),
        "style": text("style", 400),
        "key_terms": text_list("key_terms", 18, 100),
        "protect": text_list("protect", 20, 100),
    }


def _card_messages(draft: dict[str, Any]) -> list[dict[str, str]]:
    payload = json.dumps(draft, ensure_ascii=False, indent=2)
    user = (
        "[TASK: PAPER_CARD]\n"
        "请根据下面的论文节选，建立一份供后续局部润色反复使用的紧凑论文背景卡。"
        "你只做背景理解，不要改写论文。字段要求：\n"
        "- field: 研究领域/任务（简短）\n"
        "- research_problem: 这篇论文解决的核心问题\n"
        "- approach: 核心方法/思路\n"
        "- contributions: 论文声称的主要贡献（最多 6 条，基于原文，不编造）\n"
        "- style: 写作风格与约定（例如时态、语态、术语用法、目标会议/期刊风格；只写能从文稿判断或应保持一致的事项）\n"
        "- key_terms: 应保持一致的关键术语、方法名、指标名（最多 15 个）\n"
        "- protect: 不应被文字润色改动的专有名词、符号、缩略语（最多 15 个）\n\n"
        "请只返回 JSON：\n"
        '{"field":"…","research_problem":"…","approach":"…","contributions":["…"],"style":"…","key_terms":["…"],"protect":["…"]}\n\n'
        "[PAPER EXCERPT]\n"
        + payload
    )
    return [{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _format_card(card: dict[str, Any]) -> str:
    lines = [
        f"研究领域: {card.get('field') or '未指定'}",
        f"研究问题: {card.get('research_problem') or '未提取'}",
        f"核心方法: {card.get('approach') or '未提取'}",
    ]
    if card.get("contributions"):
        lines.append("主要贡献: " + "；".join(card["contributions"]))
    if card.get("style"):
        lines.append("写作风格: " + card["style"])
    if card.get("key_terms"):
        lines.append("关键术语: " + "；".join(card["key_terms"]))
    if card.get("protect"):
        lines.append("请勿改动: " + "；".join(card["protect"]))
    return "\n".join(lines)


def generate_paper_card(
    store: Store,
    client: AIClient,
    pid: str,
    round_: dict[str, Any],
    doc: Document,
    *,
    force: bool = False,
) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
    fingerprint = _card_fingerprint(doc)
    existing = store.get_ai_card(pid)
    if (
        not force
        and isinstance(existing, dict)
        and existing.get("fingerprint") == fingerprint
        and isinstance(existing.get("card"), dict)
    ):
        return existing["card"], False, None
    draft = _card_source(doc)
    reply = client.chat(_card_messages(draft), max_tokens=2500, timeout=120)
    card = _normalize_card(_json_from_content(reply["content"]), draft)
    payload = {
        "fingerprint": fingerprint,
        "generated_at": now_iso(),
        "generated_from_round": round_["id"],
        "generated_round_seq": round_.get("seq"),
        "source_digest": round_.get("digest"),
        "model": reply.get("model"),
        "card": card,
    }
    store.save_ai_card(pid, payload)
    return card, True, reply.get("usage")


def ai_card_public(store: Store, pid: str) -> dict[str, Any]:
    project = store.get_project(pid)
    latest = project["rounds"][-1]
    source, project_internal, round_ = store.get_main_source_normalized(pid, latest["id"])
    doc = store.get_analysis(pid, round_)
    current_fp = _card_fingerprint(doc)
    saved = store.get_ai_card(pid)
    return {
        "card": saved.get("card") if isinstance(saved, dict) else None,
        "generated_at": saved.get("generated_at") if isinstance(saved, dict) else None,
        "current": bool(saved and saved.get("fingerprint") == current_fp),
        "fingerprint": current_fp,
    }


def refresh_paper_card(store: Store, pid: str) -> dict[str, Any]:
    settings = _configured(store)
    project = store.get_project(pid)
    latest = project["rounds"][-1]
    source, _, round_ = store.get_main_source_normalized(pid, latest["id"])
    doc = store.get_analysis(pid, round_)
    card, generated, usage = generate_paper_card(store, AIClient(settings), pid, round_, doc, force=True)
    usage_entries: list[dict[str, Any]] = []
    if usage:
        entry = _usage_entry(usage, round_id=round_["id"], action="paper_card", kind="paper_card", session_key=None)
        store.append_ai_usage(pid, [entry])
        usage_entries.append(entry)
    result: dict[str, Any] = {"card": card, "generated": generated}
    if usage_entries:
        result["usage"] = _aggregate_usage(usage_entries)
    return result


def card_after_project_created(store: Store, pid: str) -> dict[str, Any]:
    """Run the optional auto-create step.  Never fails the project creation."""
    prefs = store.get_preferences()
    if not prefs.get("auto_card_on_create"):
        return {"status": "skipped", "reason": "disabled"}
    if not store.get_ai_settings_public().get("configured"):
        return {"status": "skipped", "reason": "ai_not_configured"}
    try:
        result = refresh_paper_card(store, pid)
        return {"status": "generated", "usage": result.get("usage")}
    except Exception as exc:
        return {"status": "error", "message": getattr(exc, "message", str(exc))}


def card_after_new_version(store: Store, pid: str) -> dict[str, Any]:
    """Refresh an existing card every N new versions, if content changed."""
    prefs = store.get_preferences()
    interval = int(prefs.get("card_update_interval") or 0)
    if interval <= 0:
        return {"status": "skipped", "reason": "disabled"}
    if not store.get_ai_settings_public().get("configured"):
        return {"status": "skipped", "reason": "ai_not_configured"}
    payload = store.get_ai_card(pid)
    if not isinstance(payload, dict) or not isinstance(payload.get("card"), dict):
        return {"status": "skipped", "reason": "no_card"}
    project = store.get_project(pid)
    latest = project["rounds"][-1]
    generated_seq = payload.get("generated_round_seq")
    if not isinstance(generated_seq, int):
        generated_round = payload.get("generated_from_round")
        generated_seq = next((r["seq"] for r in project["rounds"] if r["id"] == generated_round), -1)
    if int(latest["seq"]) - int(generated_seq) < interval:
        return {"status": "skipped", "reason": "not_due"}
    if payload.get("source_digest") == latest["digest"]:
        return {"status": "skipped", "reason": "unchanged"}
    try:
        result = refresh_paper_card(store, pid)
        return {"status": "generated", "usage": result.get("usage")}
    except Exception as exc:
        return {"status": "error", "message": getattr(exc, "message", str(exc))}


_auto_card_pending: set[str] = set()
_auto_card_guard = threading.Lock()


def schedule_card_after_new_version(store: Store, pid: str) -> dict[str, Any]:
    """Run an auto card refresh in the background after an AI apply.

    The model call can take several seconds; it must not hold up the saved
    patch or the local review refresh.  A pid is only scheduled once at a time.
    """
    with _auto_card_guard:
        if pid in _auto_card_pending:
            return {"status": "scheduled", "already_running": True}
        _auto_card_pending.add(pid)

    def run() -> None:
        try:
            card_after_new_version(store, pid)
        except Exception:
            pass
        finally:
            with _auto_card_guard:
                _auto_card_pending.discard(pid)

    threading.Thread(target=run, name="texproof-auto-card", daemon=True).start()
    return {"status": "scheduled"}


# --------------------------------------------------------------------------
# Source ranges: editable units, sentences, custom selections
# --------------------------------------------------------------------------

def _editable_units(doc: Document, source: str) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []

    def add(uid: str, kind: str, block: Block, tokens: list[dict[str, Any]]) -> None:
        toks = [t for t in tokens if isinstance(t.get("s"), int) and isinstance(t.get("e"), int) and t["e"] > t["s"]]
        toks.sort(key=lambda t: t["s"])
        if not toks:
            return
        if not any(t.get("k") in ("w", "m", "cite", "ref") for t in toks):
            return
        start, end = toks[0]["s"], toks[-1]["e"]
        if start < 0 or end > len(source):
            return
        units.append(
            {
                "uid": uid,
                "kind": kind,
                "block_index": block.index,
                "section": block.section,
                "start": start,
                "end": end,
                "text": source[start:end],
                "tokens": toks,
                "label": block.title or block.kind,
            }
        )

    for b in doc.blocks:
        if b.kind in ("paragraph", "abstract", "keywords", "heading", "title", "author"):
            add(f"b{b.index}", b.kind, b, b.tokens)
        elif b.kind == "list":
            for n, item in enumerate(b.items):
                add(f"b{b.index}:item{n}", "list_item", b, item.get("tokens", []))
        elif b.kind in ("figure", "table", "algorithm") and b.caption_tokens:
            add(f"b{b.index}:caption", "caption", b, b.caption_tokens)
    units.sort(key=lambda u: (u["start"], u["end"]))
    return units


def _unit_at(units: list[dict[str, Any]], start: int, end: int) -> dict[str, Any] | None:
    for u in units:
        if u["start"] <= start and end <= u["end"]:
            return u
    return None


def _snap_range(tokens: list[dict[str, Any]], start: int, end: int) -> tuple[int, int] | None:
    hits = [t for t in tokens if t["s"] < end and t["e"] > start]
    if not hits:
        return None
    return min(t["s"] for t in hits), max(t["e"] for t in hits)


def _overlap_units(units: list[dict[str, Any]], start: int, end: int) -> list[dict[str, Any]]:
    return [u for u in units if any(t["s"] < end and t["e"] > start for t in u["tokens"])]


def _public_scope(start: int, end: int, source: str, *, kind: str) -> dict[str, Any]:
    return {"start": start, "end": end, "text": source[start:end], "kind": kind}


def _word_scope(unit: dict[str, Any], start: int, end: int, source: str) -> tuple[dict[str, Any], dict[str, Any]]:
    token = next((t for t in unit["tokens"] if t["s"] == start and t["e"] == end), None)
    if token is None:
        token = next((t for t in unit["tokens"] if t["s"] <= start < t["e"]), None)
    if token is None or token.get("k") != "w":
        raise AIError("「换词」只适用于正文中的普通单词，不能用于公式、引用、命令或标点。", 400, "ai_unsupported_selection")
    scope = _public_scope(token["s"], token["e"], source, kind="word")
    return scope, token


_CLOSING_PUNCT = set('"\'”’)]}>')
_ABBREV_RE = re.compile(
    r"(?i)(?:\be\.g\.|\bi\.e\.|\bet\s+al\.|\b(?:fig|figs|eq|eqs|sec|secs|sect|tab|tabs|no|nos|vs|cf|al|etc|dr|mr|mrs|ms|prof|st|jr|sr|inc|ltd|approx|resp|min|max|vol|pp|ch|chap|ref|refs)\.)$"
)


def _sentence_boundary(tokens: list[dict[str, Any]], q: int, nsp: list[int], source: str, unit_start: int) -> bool:
    token = tokens[nsp[q]]
    val = token.get("v")
    if token.get("k") != "p" or val not in (".", "?", "!", "。", "？", "！", ":"):
        return False
    next_q = nsp[q + 1] if q + 1 < len(nsp) else None
    if val == ":":
        if next_q is None:
            return True
        nxt = tokens[next_q]
        raw = source[nxt["s"] : nxt["e"]].lstrip()
        return nxt.get("k") == "m" and (raw.startswith("$$") or raw.startswith("\\["))
    if val != ".":
        return True
    nxt = tokens[next_q] if next_q is not None else None
    prev = tokens[nsp[q - 1]] if q > 0 else None
    adjacent_next = nxt is not None and nxt["s"] == token["e"]
    if adjacent_next and nxt is not None:
        if nxt.get("k") == "p" and str(nxt.get("v", "")) in _CLOSING_PUNCT:
            return True
        return False
    if prev is not None and prev["e"] == token["s"]:
        if prev.get("k") == "w" and prev.get("v", "").isdigit() and nxt is not None and nxt.get("v", "").isdigit():
            return False
    probe = source[max(unit_start, token["s"] - 32) : token["e"]]
    if _ABBREV_RE.search(probe):
        if nxt is None:
            return True
        first = str(nxt.get("v", ""))[:1]
        return bool(first and (first.isupper() or first in "([{"))
    if re.search(r"(?:^|[\s(])[A-Z]\.$", source[max(unit_start, token["s"] - 4) : token["e"]]):
        return False
    return True


def _sentence_scope(unit: dict[str, Any], anchor_start: int, anchor_end: int, source: str) -> dict[str, Any]:
    tokens = unit["tokens"]
    nsp = [i for i, t in enumerate(tokens) if t.get("k") != "s"]
    if not nsp:
        raise AIError("这里没有可润色的句子。", 400, "ai_empty_scope")
    anchor_nsp_q = None
    for q, idx in enumerate(nsp):
        t = tokens[idx]
        if t["s"] < anchor_end and t["e"] > anchor_start:
            anchor_nsp_q = q
            break
    if anchor_nsp_q is None:
        raise AIError("没有找到要润色的句子。", 400, "ai_invalid_anchor")
    raw_ends: list[int] = []
    for q in range(len(nsp)):
        if _sentence_boundary(tokens, q, nsp, source, unit["start"]):
            ext = q
            while ext + 1 < len(nsp):
                cur = tokens[nsp[ext]]
                nxt = tokens[nsp[ext + 1]]
                if nxt["s"] == cur["e"] and nxt.get("k") == "p" and str(nxt.get("v", "")) in _CLOSING_PUNCT:
                    ext += 1
                else:
                    break
            raw_ends.append(ext)
    if not raw_ends or raw_ends[-1] < len(nsp) - 1:
        raw_ends.append(len(nsp) - 1)
    end_q = next((q for q in raw_ends if q >= anchor_nsp_q), len(nsp) - 1)
    prev = [q for q in raw_ends if q < anchor_nsp_q]
    start_q = prev[-1] + 1 if prev else 0
    start = tokens[nsp[start_q]]["s"]
    end = tokens[nsp[end_q]]["e"]
    return _public_scope(start, end, source, kind="sentence")


def _custom_scope(units: list[dict[str, Any]], start: int, end: int, source: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if start >= end:
        raise AIError("请先选中要修改的文字。", 400, "ai_unsupported_selection")
    overlapping = _overlap_units(units, start, end)
    if not overlapping:
        raise AIError("选区不在可修改的正文中。", 400, "ai_unsupported_selection")
    all_hits = [t for u in overlapping for t in u["tokens"] if t["s"] < end and t["e"] > start]
    if not all_hits:
        raise AIError("选区不在可修改的正文中。", 400, "ai_unsupported_selection")
    start = min(t["s"] for t in all_hits)
    end = max(t["e"] for t in all_hits)
    overlapping = _overlap_units(units, start, end)
    if len(overlapping) == 1:
        unit = overlapping[0]
        if not (unit["start"] <= start and end <= unit["end"]):
            raise AIError("选区超出了单段正文的范围。", 400, "ai_unsupported_selection")
        kind = "custom:" + unit["kind"]
        return _public_scope(start, end, source, kind=kind), overlapping
    # A cross-paragraph custom rewrite is intentionally limited to adjacent
    # ordinary paragraphs in one section.  It may never swallow headings,
    # equations, tables, captions or other environments.
    if any(u["kind"] != "paragraph" for u in overlapping):
        raise AIError("跨段的自定义修改只支持同一节内相邻的普通正文段落，不能跨标题、公式、图表或列表。", 400, "ai_unsupported_selection")
    if len({u["section"] for u in overlapping}) != 1:
        raise AIError("跨段的自定义修改不能跨越章节。", 400, "ai_unsupported_selection")
    ordered = sorted(overlapping, key=lambda u: u["start"])
    for a, b in zip(ordered, ordered[1:]):
        if source[a["end"] : b["start"]].strip():
            raise AIError("所选范围中间包含标题、公式、图表或其他正文，请缩小选区。", 400, "ai_unsupported_selection")
    if not (ordered[0]["start"] <= start and end <= ordered[-1]["end"]):
        raise AIError("选区超出了所选段落。", 400, "ai_unsupported_selection")
    return _public_scope(start, end, source, kind="custom:paragraphs"), ordered


def _refine_scope(units: list[dict[str, Any]], action: str, start: int, end: int, source: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    overlapping = _overlap_units(units, start, end)
    hits = [t for u in overlapping for t in u["tokens"] if t["s"] < end and t["e"] > start]
    if not hits:
        raise AIError("找不到要继续修改的范围。", 400, "ai_invalid_scope")
    start, end = min(t["s"] for t in hits), max(t["e"] for t in hits)
    if action == "custom":
        scope, chosen = _custom_scope(units, start, end, source)
        return scope, chosen, None
    if len(_overlap_units(units, start, end)) != 1:
        raise AIError("继续修改的范围必须在一段正文内。", 400, "ai_unsupported_selection")
    unit = _overlap_units(units, start, end)[0]
    return _public_scope(start, end, source, kind=action), [unit], None


def _target_context(scope: dict[str, Any], chosen: list[dict[str, Any]], all_units: list[dict[str, Any]], source: str) -> dict[str, Any]:
    chosen_ids = {u["uid"] for u in chosen}
    idxs = [i for i, u in enumerate(all_units) if u["uid"] in chosen_ids]
    first_i, last_i = (min(idxs), max(idxs)) if idxs else (-1, -1)
    before = ""
    after = ""
    if first_i >= 0:
        for i in range(first_i - 1, -1, -1):
            if all_units[i]["kind"] in _NEIGHBOR_KINDS:
                before = all_units[i]["text"]
                break
        for i in range(last_i + 1, len(all_units)):
            if all_units[i]["kind"] in _NEIGHBOR_KINDS:
                after = all_units[i]["text"]
                break
    return {
        "scope": scope,
        "units": chosen,
        "unit": chosen[0] if len(chosen) == 1 else None,
        "section": chosen[0]["section"] if chosen else "Front matter",
        "before": before,
        "after": after,
    }


def _context_text(target: dict[str, Any]) -> str:
    scope = target["scope"]
    lines = [f"所属小节: {target.get('section') or 'Front matter'}"]
    if target.get("before"):
        lines += ["[上一段上下文（只读，不要修改）]", _clip(target["before"], 1600)]
    if target.get("unit") is not None and (
        scope["kind"] == "sentence"
        or (scope["kind"].startswith("custom:") and scope["text"] != target["unit"]["text"])
    ):
        lines += ["[包含目标的文本块（LaTeX）]", _clip(target["unit"]["text"], 6000)]
    elif target.get("unit") is not None and scope["kind"] == "sentence":
        lines += ["[所在段落（LaTeX）]", _clip(target["unit"]["text"], 6000)]
    if len(target.get("units", [])) > 1:
        lines += ["[所选连续段落（LaTeX）]", scope["text"]]
    if target.get("after"):
        lines += ["[下一段上下文（只读，不要修改）]", _clip(target["after"], 1600)]
    return "\n".join(lines)


def _system_for_card(card: dict[str, Any]) -> dict[str, str]:
    return {
        "role": "system",
        "content": _SYSTEM_PROMPT + "\n\n[PAPER CARD — stable project context]\n" + _format_card(card),
    }


def _initial_rewrite_user(action: str, target: dict[str, Any], prompt: str) -> str:
    scope = target["scope"]
    context = _context_text(target)
    if action == "sentence":
        task = "润色 TARGET SENTENCE：让它更清晰、准确、自然、符合学术英语。不要添加新信息。"
        field_name = "TARGET SENTENCE"
    elif action == "paragraph":
        task = "润色 TARGET PARAGRAPH：改善逻辑衔接、清晰度、语法和学术语体，不改变事实、论证顺序和引用。"
        field_name = "TARGET PARAGRAPH"
    elif action == "custom":
        task = "执行用户的 CUSTOM REQUEST，只修改 EXACT SELECTED RANGE。"
        field_name = "EXACT SELECTED RANGE"
    else:
        raise AIError("不支持的润色动作。", 400, "ai_bad_action")
    return (
        f"[TASK: {action.upper()}]\n"
        f"{task}\n\n"
        "[LOCAL CONTEXT]\n" + context + "\n\n"
        f"[{field_name} — replace exactly this LaTeX range]\n" + scope["text"] + "\n\n"
        + (f"[CUSTOM REQUEST]\n{prompt}\n\n" if action == "custom" and prompt else "")
        + "输出 JSON：{\"replacement\":\"完整的替换 LaTeX（只包含目标范围的替换文本）\",\"summary\":\"一句简短中文说明\"}\n"
        + "不要只给省略号、diff、引号包裹或解释；replacement 必须可直接替换上面的目标范围。"
    )


def _initial_word_user(unit: dict[str, Any], scope: dict[str, Any], target: dict[str, Any]) -> str:
    return (
        "[TASK: WORD_CANDIDATES]\n"
        "[LOCAL CONTEXT]\n" + _context_text(target) + "\n\n"
        "[CONTAINING PARAGRAPH (LaTeX)]\n" + _clip(unit["text"], 6000) + "\n\n"
        "[TARGET WORD]\n" + scope["text"] + "\n\n"
        "请给出 5–6 个可以在当前句子中直接替换目标词的英文单词候选。"
        "候选必须语法搭配自然、符合上下文和学术语体，词形和大小写要与直接替换后的句子匹配；不要给短语、多个词、标点、引号或 LaTeX 命令。"
        "每个候选附一条很短的中文说明（≤18 字，说明语义/语域/搭配差别）。"
        '只返回 JSON：{"candidates":[{"word":"…","note":"…"}]}。'
    )


def _refine_user(action: str, prompt: str, current: str) -> str:
    label = {"sentence": "TARGET SENTENCE", "paragraph": "TARGET PARAGRAPH", "custom": "EXACT SELECTED RANGE"}.get(action, "TARGET")
    return (
        "[REFINE — same target, same function]\n"
        f"请继续修改同一 {label}。上面会话中的论文背景、局部上下文、目标原文与此前的要求仍然有效。\n\n"
        "[CURRENT SUGGESTION — to be improved, not final]\n" + current + "\n\n"
        "[ADDITIONAL INSTRUCTION]\n" + prompt + "\n\n"
        "The CURRENT SUGGESTION already covers the exact target range. Apply the additional instruction and return "
        "the complete revised target range; keep everything outside that range out. "
        "输出 JSON：{\"replacement\":\"完整的替换 LaTeX（只包含目标范围的替换文本）\",\"summary\":\"一句简短中文说明\"}"
    )


def _regenerate_user(action: str, prompt: str = "") -> str:
    if action == "word":
        return (
            "[REGENERATE — same word, same function]\n"
            "请基于上面会话中的论文背景、局部上下文、目标词与之前给出的候选，重新给出 5–6 个新的英文单词候选。"
            "请记住并优先遵守我此前在对话里表达的想法与偏好；不要不加变化地重复上一组已经给出的候选。"
            "保持候选为单个可替换的词，并附简短中文说明。"
            '只返回 JSON：{"candidates":[{"word":"…","note":"…"}]}。'
        )
    label = {"sentence": "TARGET SENTENCE", "paragraph": "TARGET PARAGRAPH", "custom": "EXACT SELECTED RANGE"}.get(action, "TARGET")
    new_instruction = (
        "\n[NEW INSTRUCTION]\n" + prompt + "\n" if prompt and action == "custom" else ""
    )
    return (
        "[REGENERATE — same target, same function]\n"
        f"请基于上面会话中的论文背景、局部上下文、{label}原文，以及此前我提出的全部要求、反馈和已给出的建议，"
        "重新考虑并给出一个新的完整替换版本。不是只照抄上一版，也不是只返回 diff；仍须遵守此前仍然有效的偏好。"
        + new_instruction
        + "\n只返回 JSON：{\"replacement\":\"完整的替换 LaTeX（只包含目标范围的替换文本）\",\"summary\":\"一句简短中文说明\"}"
    )


def _clean_history(history: Any) -> list[dict[str, str]]:
    safe_history: list[dict[str, str]] = []
    if not isinstance(history, list):
        return safe_history
    for item in history:
        if not isinstance(item, dict):
            continue
        role, content = item.get("role"), item.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content:
            safe_history.append({"role": role, "content": content})
    return safe_history


def _conversation_messages(card: dict[str, Any], history: list[dict[str, str]], new_user: str) -> list[dict[str, str]]:
    safe_history = _clean_history(history)
    return [_system_for_card(card), *safe_history, {"role": "user", "content": new_user}]


def _ai_session_key(rid: str, action: str, scope: dict[str, Any]) -> str:
    digest = hashlib.sha1(scope["text"].encode("utf-8")).hexdigest()[:12]
    return f"{rid}|{action}|{scope['start']}:{scope['end']}|{digest}"


def _merge_word_candidates(existing: Iterable[dict[str, Any]], new: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """Keep older candidates too; newly generated candidates come first."""
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in [*(new or []), *(existing or [])]:
        if not isinstance(row, dict):
            continue
        word = row.get("word")
        if not isinstance(word, str):
            continue
        word = word.strip()
        key = word.casefold()
        if not word or key in seen:
            continue
        seen.add(key)
        note = row.get("note", "")
        merged.append({"word": word, "note": _clip(note, 80) if isinstance(note, str) else ""})
    return merged


def _session_candidate_pool(session: dict[str, Any] | None, history: list[dict[str, str]], scope: dict[str, Any]) -> list[dict[str, str]]:
    saved = (session or {}).get("candidate_pool")
    if isinstance(saved, list) and saved:
        return _merge_word_candidates([], saved)
    pool: list[dict[str, str]] = []
    # Old ledgers (before candidate_pool existed) still contain every
    # assistant answer. Rebuild the pool from those messages.
    for message in history:
        if message.get("role") != "assistant":
            continue
        try:
            candidates = _extract_word_candidates(message.get("content", ""), target=scope["text"])
        except AIError:
            continue
        pool = _merge_word_candidates(pool, candidates)
    return pool


def _restore_session_result(
    session: dict[str, Any] | None,
    history: list[dict[str, str]],
    action: str,
    scope: dict[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(session, dict):
        return None
    saved = session.get("last_result")
    if action == "word":
        pool = _session_candidate_pool(session, history, scope)
        if not pool and isinstance(saved, dict) and isinstance(saved.get("candidates"), list):
            pool = _merge_word_candidates([], saved["candidates"])
        if pool:
            return {"result": {"candidates": pool}, "warnings": []}
        return None
    if isinstance(saved, dict) and isinstance(saved.get("replacement"), str) and saved["replacement"].strip():
        replacement = saved["replacement"].strip()
        summary = saved.get("summary", "") if isinstance(saved.get("summary"), str) else ""
    else:
        assistants = [m.get("content", "") for m in history if m.get("role") == "assistant"]
        if not assistants:
            return None
        try:
            restored = _extract_replacement(assistants[-1])
        except AIError:
            return None
        replacement, summary = restored["replacement"], restored["summary"]
    return {
        "result": {"replacement": replacement, "summary": summary},
        "warnings": _latex_warnings(scope["text"], replacement),
    }


def _latex_warnings(original: str, replacement: str) -> list[str]:
    warnings: list[str] = []
    if original.count("{") != replacement.count("{") or original.count("}") != replacement.count("}"):
        warnings.append("新文本的 LaTeX 花括号数量与原范围不同，请核对。")

    def keys(text: str, command: str) -> list[str]:
        found = re.findall(r"\\" + command + r"\s*(?:\[[^\]]*\]\s*)?\{([^{}]*)\}", text)
        return sorted({k.strip() for chunk in found for k in chunk.split(",") if k.strip()})

    for command, label in (("cite", "引用"), ("ref", "交叉引用"), ("label", "标签")):
        old_keys, new_keys = keys(original, command), keys(replacement, command)
        missing = [k for k in old_keys if k not in new_keys]
        added = [k for k in new_keys if k not in old_keys]
        if missing:
            warnings.append(f"新文本删除了{label}：" + "、".join(missing[:4]))
        if added:
            warnings.append(f"新文本新增了{label}：" + "、".join(added[:4]))
    if original.count("$") != replacement.count("$"):
        warnings.append("新文本的 $ 数量与原范围不同，请核对数学定界符。")
    return warnings


def _extract_word_candidates(content: str, *, target: str = "") -> list[dict[str, str]]:
    data = _json_from_content(content)
    rows = data.get("candidates") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise AIError("AI 返回的词候选格式无效，请重试。", 502, "ai_invalid_response")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            word = row.get("word")
            note = row.get("note", "")
        elif isinstance(row, str):
            word, note = row, ""
        else:
            continue
        if not isinstance(word, str):
            continue
        word = word.strip()
        if not word or len(word) > 80 or re.search(r"[\s\\{}$%&#^_~]", word) or "\n" in word:
            continue
        if target and word.casefold() == target.casefold():
            continue
        if word.casefold() in seen:
            continue
        seen.add(word.casefold())
        out.append({"word": word, "note": _clip(note, 80) if isinstance(note, str) else ""})
        if len(out) >= 6:
            break
    if not out:
        raise AIError("AI 没有返回可用的单词候选，请重试。", 502, "ai_invalid_response")
    return out


def _extract_replacement(content: str) -> dict[str, str]:
    data = _json_from_content(content)
    if not isinstance(data, dict) or not isinstance(data.get("replacement"), str):
        raise AIError("AI 返回的润色结果格式无效，请重试。", 502, "ai_invalid_response")
    replacement = data["replacement"].strip()
    if not replacement or len(replacement) > 40000:
        raise AIError("AI 返回了空的或过长的替换文本，请重试。", 502, "ai_invalid_response")
    return {"replacement": replacement, "summary": _clip(data.get("summary", ""), 300) if isinstance(data.get("summary"), str) else ""}


def suggest(store: Store, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    settings = _configured(store)
    client = AIClient(settings)
    rid = data.get("round_id")
    if not isinstance(rid, str):
        raise AIError("缺少修订版本。", 400, "ai_bad_request")
    source, project, round_ = store.get_main_source_normalized(pid, rid)
    latest = project["rounds"][-1]
    if latest["id"] != rid:
        raise AIError("只有项目的最新一轮可以使用 AI。请切换到最新版。", 409, "round_not_latest")
    base_digest = data.get("base_digest")
    if not isinstance(base_digest, str) or not base_digest:
        raise AIError("缺少当前版本指纹，请刷新页面后重试。", 400, "ai_bad_request")
    if base_digest != latest["digest"]:
        raise AIError("这一版的内容已经变化，请重新选择要修改的位置。", 409, "source_changed")
    action = data.get("action")
    if action not in ("word", "sentence", "paragraph", "custom"):
        raise AIError("不支持的润色动作。", 400, "ai_bad_action")
    prompt = data.get("prompt") if isinstance(data.get("prompt"), str) else ""
    prompt = prompt.strip()
    reuse = data.get("reuse") is True
    if len(prompt) > MAX_PROMPT_CHARS:
        raise AIError(f"提示词过长（最多 {MAX_PROMPT_CHARS} 字）。", 400, "ai_prompt_too_long")
    current = data.get("current") if isinstance(data.get("current"), str) else ""
    current = current.strip()
    if current and action == "word":
        raise AIError("换词候选不支持继续改写。", 400, "ai_bad_request")
    doc = store.get_analysis(pid, round_)
    units = _editable_units(doc, source)
    anchor_token: dict[str, Any] | None = None
    if current:
        if not prompt:
            raise AIError("请填写要继续修改的提示词。", 400, "ai_prompt_required")
        scope_in = data.get("scope")
        if not isinstance(scope_in, dict) or not isinstance(scope_in.get("start"), int) or not isinstance(scope_in.get("end"), int):
            raise AIError("缺少要继续修改的范围。", 400, "ai_bad_request")
        scope, chosen, _ = _refine_scope(units, action, scope_in["start"], scope_in["end"], source)
        refine = True
    elif action == "custom":
        if not prompt and not reuse:
            raise AIError("请填写自定义修改的提示词。", 400, "ai_prompt_required")
        anchor = data.get("anchor")
        if not isinstance(anchor, dict) or not isinstance(anchor.get("start"), int) or not isinstance(anchor.get("end"), int):
            raise AIError("请先选中要修改的文字。", 400, "ai_bad_request")
        scope, chosen = _custom_scope(units, anchor["start"], anchor["end"], source)
        refine = False
    else:
        anchor = data.get("anchor")
        if not isinstance(anchor, dict) or not isinstance(anchor.get("start"), int) or not isinstance(anchor.get("end"), int):
            raise AIError("缺少点击位置，请重新选择。", 400, "ai_bad_request")
        a_start, a_end = anchor["start"], anchor["end"]
        unit = _unit_at(units, a_start, a_end)
        if unit is None:
            raise AIError("这里没有可润色的正文。", 400, "ai_unsupported_selection")
        if action == "word":
            scope, anchor_token = _word_scope(unit, a_start, a_end, source)
        elif action == "sentence":
            scope = _sentence_scope(unit, a_start, a_end, source)
        else:
            scope = _public_scope(unit["start"], unit["end"], source, kind=unit["kind"])
        chosen = [unit]
        refine = False
    if len(scope["text"]) > MAX_TARGET_CHARS:
        raise AIError(f"所选范围过长（超过 {MAX_TARGET_CHARS} 字符），请缩小范围或分次润色。", 400, "ai_scope_too_large")
    target = _target_context(scope, chosen, units, source)
    session_key = _ai_session_key(rid, action, scope)
    session = store.get_ai_session(pid, session_key)
    history = _clean_history((session or {}).get("messages"))
    if reuse and not current and not prompt:
        cached = _restore_session_result(session, history, action, scope)
        if cached is not None:
            return {
                "ok": True,
                "round_id": rid,
                "base_digest": base_digest,
                "action": action,
                "refine": False,
                "scope": scope,
                "result": cached["result"],
                "warnings": cached["warnings"],
                "model": (session or {}).get("model") or settings["model"],
                "usage": _usage_snapshot(store, pid, rid, []),
                "session_key": session_key,
                "session_turns": len(history) // 2,
                "regenerated": False,
                "restored": True,
                "card_generated": False,
                "initial_prompt": (session or {}).get("initial_prompt", ""),
            }
        if action == "custom":
            return {
                "ok": False,
                "restore_miss": True,
                "round_id": rid,
                "base_digest": base_digest,
                "action": action,
                "scope": scope,
                "session_key": session_key,
            }
    request_entries: list[dict[str, Any]] = []
    new_candidate_count = None
    card, card_generated, card_usage = generate_paper_card(store, client, pid, round_, doc)
    if card_usage:
        card_entry = _usage_entry(
            card_usage,
            round_id=rid,
            action=action,
            kind="paper_card",
            session_key=session_key,
        )
        store.append_ai_usage(pid, [card_entry])
        request_entries.append(card_entry)
    if action == "word":
        unit = target["unit"] or chosen[0]
        if history:
            new_user = _regenerate_user(action)
        else:
            new_user = _initial_word_user(unit, scope, target)
        messages = _conversation_messages(card, history, new_user)
        reply = client.chat(messages, max_tokens=1600, timeout=150)
        fresh_candidates = _extract_word_candidates(reply["content"], target=scope["text"])
        previous_pool = _session_candidate_pool(session, history, scope)
        existing_words = {c["word"].casefold() for c in previous_pool}
        new_candidate_count = sum(1 for c in fresh_candidates if c["word"].casefold() not in existing_words)
        result = {"candidates": _merge_word_candidates(previous_pool, fresh_candidates)}
        warnings: list[str] = []
    else:
        if refine:
            if history:
                new_user = _refine_user(action, prompt, current)
            else:
                # A defensive fallback for a lost ledger: give the model the
                # target context and the current suggestion in one message.
                new_user = (
                    _initial_rewrite_user(action, target, prompt if action == "custom" else "")
                    + "\n\n"
                    + _refine_user(action, prompt, current)
                )
        elif history:
            new_user = _regenerate_user(action, prompt)
        else:
            new_user = _initial_rewrite_user(action, target, prompt)
        messages = _conversation_messages(card, history, new_user)
        reply = client.chat(messages, max_tokens=4096, timeout=180)
        result = _extract_replacement(reply["content"])
        warnings = _latex_warnings(scope["text"], result["replacement"])
    main_entry = _usage_entry(
        reply.get("usage") or {},
        round_id=rid,
        action=action,
        kind=action,
        session_key=session_key,
    )
    store.append_ai_usage(pid, [main_entry])
    request_entries.append(main_entry)
    now = now_iso()
    initial_prompt = (session or {}).get("initial_prompt", "")
    if action == "custom" and prompt and not history:
        initial_prompt = prompt
    session_record = {
        "action": action,
        "round_id": rid,
        "scope": {"start": scope["start"], "end": scope["end"], "kind": scope["kind"]},
        "messages": [
            *history,
            {"role": "user", "content": new_user},
            {"role": "assistant", "content": reply["content"]},
        ],
        "created_at": (session or {}).get("created_at") or now,
        "updated_at": now,
        "model": reply.get("model") or settings["model"],
        "initial_prompt": initial_prompt if isinstance(initial_prompt, str) else "",
        "last_result": result,
        "last_warnings": warnings,
    }
    if action == "word":
        session_record["candidate_pool"] = result["candidates"]
    store.save_ai_session(pid, session_key, session_record)
    return {
        "ok": True,
        "round_id": rid,
        "base_digest": base_digest,
        "action": action,
        "refine": refine,
        "scope": scope,
        "result": result,
        "warnings": warnings,
        "model": reply.get("model") or settings["model"],
        "usage": _usage_snapshot(store, pid, rid, request_entries),
        "session_key": session_key,
        "session_turns": len(session_record["messages"]) // 2,
        "regenerated": bool(history) and not refine,
        "restored": False,
        "card_generated": card_generated,
        "initial_prompt": session_record["initial_prompt"],
        "new_candidate_count": new_candidate_count,
    }


def apply_suggestion(store: Store, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    rid = data.get("round_id")
    base_digest = data.get("base_digest")
    start, end = data.get("start"), data.get("end")
    expected = data.get("expected_text")
    replacement = data.get("replacement")
    if not isinstance(rid, str) or not isinstance(base_digest, str):
        raise AIError("缺少版本信息，请刷新页面后重试。", 400, "ai_bad_request")
    if not isinstance(start, int) or not isinstance(end, int) or not isinstance(expected, str) or not isinstance(replacement, str):
        raise AIError("缺少要应用的修改内容。", 400, "ai_bad_request")
    if not replacement.strip():
        raise AIError("替换内容不能为空。", 400, "ai_bad_request")
    if len(replacement.encode("utf-8")) > 2 * 1024 * 1024:
        raise AIError("替换内容过大。", 413, "patch_too_large")
    return store.apply_main_patch(
        pid,
        rid,
        start,
        end,
        expected,
        replacement,
        base_digest=base_digest,
    )


def describe_prompt_templates() -> dict[str, Any]:
    """Small public summary used by docs/tests (not a model call)."""
    return {
        "system": _SYSTEM_PROMPT,
        "paper_card": "TASK: PAPER_CARD（标题/摘要/章节/引言/贡献/结论 → 研究领域、问题、方法、贡献、风格、术语、保护词）",
        "word": "TASK: WORD_CANDIDATES（论文卡 + 局部上下文 + 含目标词的整段LaTeX + 目标词 → 5–6 个候选词与区别）",
        "sentence": "TASK: SENTENCE（论文卡 + 上下文 + 整段LaTeX + 目标句 → 完整替换句）",
        "paragraph": "TASK: PARAGRAPH（论文卡 + 前后段 + 目标段LaTeX → 完整替换段）",
        "custom": "TASK: CUSTOM（论文卡 + 上下文 + 精确选区LaTeX + 用户要求 → 仅替换选区的完整LaTeX）",
        "refine": "同一会话内追加 CURRENT SUGGESTION 与 ADDITIONAL INSTRUCTION，返回整个目标范围的完整替换文本。",
        "regenerate": "同一会话内追加 REGENERATE 消息，结合此前候选/建议与用户偏好重新生成；其他位置、粒度或版本不共享。",
        "session": "会话键=round_id+action+scope start:end+目标原文 SHA-1；只保存该目标/功能的 user/assistant 对话。",
    }
