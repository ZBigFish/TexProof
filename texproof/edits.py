"""Small local edits that do not need a model: word deletion and block revert."""

from __future__ import annotations

from typing import Any

from .diffing import _pair_blocks
from .store import Store, StoreError


def _delete_span(source: str, start: int, end: int) -> tuple[int, int]:
    """Remove one word plus one adjacent horizontal whitespace run."""
    del_start, del_end = start, end
    if del_end < len(source) and source[del_end] in " \t":
        while del_end < len(source) and source[del_end] in " \t":
            del_end += 1
    elif del_start > 0 and source[del_start - 1] in " \t":
        while del_start > 0 and source[del_start - 1] in " \t":
            del_start -= 1
    return del_start, del_end


def delete_word(store: Store, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    rid = data.get("round_id")
    base_digest = data.get("base_digest")
    start, end = data.get("start"), data.get("end")
    expected = data.get("expected_text")
    if not isinstance(rid, str) or not isinstance(base_digest, str):
        raise StoreError("缺少版本信息，请刷新页面后重试。", 400, "edit_bad_request")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (start, end)) or not isinstance(expected, str):
        raise StoreError("缺少要删除的文字范围。", 400, "edit_bad_request")
    if len(expected) > 80 or not expected or any(ch.isspace() for ch in expected) or any(ch in expected for ch in "\\{}$%&#^_~"):
        raise StoreError("「删除该词」只适用于一个普通单词，不能删除公式、命令或标点。", 400, "invalid_word_delete")
    text, project, latest = store.get_main_source_normalized(pid, rid)
    if project["rounds"][-1]["id"] != rid:
        raise StoreError("只有最新一轮可以删除文字。请先切回最新版。", 409, "round_not_latest")
    if start < 0 or end <= start or end > len(text) or text[start:end] != expected:
        raise StoreError("要删除的词已经发生变化，请重新选择。", 409, "source_changed")
    del_start, del_end = _delete_span(text, start, end)
    result = store.apply_main_patch(
        pid,
        rid,
        del_start,
        del_end,
        text[del_start:del_end],
        "",
        base_digest=base_digest,
    )
    result["removed_text"] = text[del_start:del_end]
    result["edit_kind"] = "delete_word"
    return result


def _block_at(doc: Any, offset: int) -> Any | None:
    for block in getattr(doc, "blocks", []):
        start = getattr(block, "raw_start", None)
        if not isinstance(start, int):
            continue
        if start <= offset < start + len(block.raw):
            return block
    return None


def _source_block_for(source_doc: Any, current_doc: Any, current_block: Any) -> Any | None:
    paired = _pair_blocks(source_doc, current_doc)
    blocks = paired.get("B", [])
    index = next((i for i, block in enumerate(blocks) if block is current_block), None)
    if index is None:
        return None
    match = paired.get("pair_by_new", {}).get(index)
    if not match:
        return None
    source_index, _status = match
    return paired.get("A", [])[source_index] if 0 <= source_index < len(paired.get("A", [])) else None


def _current_context(store: Store, pid: str, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str, Any, Any]:
    rid = data.get("round_id")
    start = data.get("start")
    if not isinstance(rid, str) or isinstance(start, bool) or not isinstance(start, int):
        raise StoreError("缺少要回退的位置。", 400, "revert_bad_request")
    project = store.get_project(pid)
    latest = project["rounds"][-1]
    if latest["id"] != rid:
        raise StoreError("只能在最新一轮上回退修改。请先切回最新版。", 409, "round_not_latest")
    text, _raw_project, _raw_round = store.get_main_source_normalized(pid, rid)
    doc = store.get_analysis(pid, latest)
    block = _block_at(doc, start)
    if block is None:
        raise StoreError("这个位置没有可回退的正文段落。", 400, "revert_unavailable")
    return project, latest, text, doc, block


def revert_options(store: Store, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    project, latest, _text, current_doc, current_block = _current_context(store, pid, data)
    options: list[dict[str, Any]] = []
    for other in reversed(project["rounds"][:-1]):
        option: dict[str, Any] = {
            "round_id": other["id"],
            "label": other["label"],
            "note": other.get("note", ""),
            "seq": other["seq"],
            "created_at": other["created_at"],
        }
        if other.get("digest") == latest.get("digest"):
            option.update({"available": False, "changed": False, "reason": "该版本与当前版本内容相同"})
            options.append(option)
            continue
        try:
            source_doc = store.get_analysis(pid, other)
            source_block = _source_block_for(source_doc, current_doc, current_block)
        except Exception:
            source_block = None
        if source_block is None:
            option.update({"available": False, "changed": False, "reason": "该版本中找不到对应的段落"})
        else:
            option.update({
                "available": True,
                "changed": source_block.raw != current_block.raw,
                "preview": source_block.raw[:900],
                "line": source_block.line,
            })
            if not option["changed"]:
                option["reason"] = "该版本中的对应段落与当前内容一致"
        options.append(option)
    return {
        "block_uid": None,
        "kind": current_block.kind,
        "section": current_block.section or "",
        "line": current_block.line,
        "current_preview": current_block.raw[:900],
        "options": options,
    }


def revert_to_round(store: Store, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    base_digest = data.get("base_digest")
    source_rid = data.get("source_round_id")
    if not isinstance(base_digest, str) or not isinstance(source_rid, str) or not source_rid:
        raise StoreError("缺少要回退到的版本。", 400, "revert_bad_request")
    project, latest, text, current_doc, current_block = _current_context(store, pid, data)
    if base_digest != latest.get("digest"):
        raise StoreError("这一版的内容已经变化，请重新选择要回退的位置。", 409, "source_changed")
    if source_rid == latest["id"]:
        raise StoreError("不能回退到当前版本。", 400, "revert_bad_request")
    other = next((r for r in project["rounds"][:-1] if r["id"] == source_rid), None)
    if other is None:
        raise StoreError("找不到指定的历史版本。", 404, "round_not_found")
    source_doc = store.get_analysis(pid, other)
    source_block = _source_block_for(source_doc, current_doc, current_block)
    if source_block is None:
        raise StoreError("所选历史版本中找不到对应的段落，无法回退。", 409, "revert_unavailable")
    if source_block.raw == current_block.raw:
        raise StoreError("这个位置已经与所选版本一致，不需要回退。", 409, "no_changes")
    start = int(current_block.raw_start)
    end = start + len(current_block.raw)
    if text[start:end] != current_block.raw:
        raise StoreError("当前段落的位置与内容不一致，请刷新后重试。", 500, "revert_internal")
    result = store.apply_main_patch(
        pid,
        latest["id"],
        start,
        end,
        current_block.raw,
        source_block.raw,
        base_digest=base_digest,
    )
    result["edit_kind"] = "revert_block"
    result["reverted_from"] = {
        "round_id": other["id"],
        "label": other["label"],
        "seq": other["seq"],
        "line": source_block.line,
        "preview": source_block.raw[:900],
    }
    return result
