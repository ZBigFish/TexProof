"""Block alignment, Word-style inline diffs and move detection."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from functools import lru_cache
import re
from typing import Any

from .document import Block, Document, _plain_tex, norm_ws, strip_comments, tokens_to_plain

TEXT_KINDS = {"paragraph", "abstract", "keywords", "heading", "title", "author", "date"}
CAPTION_KINDS = {"figure", "table"}
CHANGE_TYPES = {"modified", "added", "removed", "moved", "moved_modified"}

MATCH_THRESHOLDS = {
    "paragraph": 0.36,
    "abstract": 0.36,
    "heading": 0.50,
    "title": 0.50,
    "author": 0.50,
    "date": 0.50,
    "figure": 0.25,
    "table": 0.25,
    "equation": 0.55,
    "list": 0.35,
    "algorithm": 0.35,
    "environment": 0.40,
    "bibliography": 0.60,
    "preamble": 0.40,
}
MOVE_THRESHOLDS = {
    "paragraph": 0.68,
    "abstract": 0.68,
    "heading": 0.72,
    "title": 0.72,
    "author": 0.72,
    "date": 0.72,
    "figure": 0.58,
    "table": 0.58,
    "equation": 0.72,
    "list": 0.68,
    "algorithm": 0.68,
    "environment": 0.68,
    "bibliography": 0.75,
    "preamble": 0.72,
}


@lru_cache(maxsize=16384)
def _similarity_normalized(ca: str, cb: str) -> float:
    if not ca and not cb:
        return 1.0
    if not ca or not cb:
        return 0.0
    return SequenceMatcher(None, ca, cb, autojunk=False).ratio()


def similarity(a: Block, b: Block) -> float:
    if a.kind != b.kind:
        return 0.0
    return _similarity_normalized(norm_ws(a.core), norm_ws(b.core))


def _token_key(tok: dict[str, str]) -> tuple[str, str, str]:
    k = tok["k"]
    v = tok["v"]
    if k == "s":
        v = " "
    elif k == "cmd":
        v = norm_ws(v)
    return (k, v, tok.get("c", ""))


def _is_meaningful(tok: dict[str, str]) -> bool:
    return tok["k"] not in ("s", "p")


def _compact_replacement_runs(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn word salad replacements into readable Word-like change runs.

    SequenceMatcher is deliberately minimal: it keeps tiny matching islands
    such as " the " inside a rewritten phrase.  That is technically exact but
    reads poorly in a proof, e.g. "Even The under third control scores ...".
    When deletes and inserts alternate across very short unchanged bridges,
    absorb those bridges into a single replace run.  Standalone deletions or
    insertions are never widened.
    """
    out: list[dict[str, Any]] = []
    i = 0
    n = len(segments)

    def emit(op: str, toks: list[dict[str, str]]) -> None:
        if not toks:
            return
        if out and out[-1]["op"] == op and op != "equal":
            out[-1]["tokens"].extend(toks)
        else:
            out.append({"op": op, "tokens": list(toks)})

    while i < n:
        if segments[i]["op"] == "equal":
            emit("equal", segments[i]["tokens"])
            i += 1
            continue
        j = i
        old_tokens: list[dict[str, str]] = []
        new_tokens: list[dict[str, str]] = []
        has_del = False
        has_ins = False
        while j < n:
            seg = segments[j]
            if seg["op"] == "delete":
                has_del = True
                old_tokens.extend(seg["tokens"])
            elif seg["op"] == "insert":
                has_ins = True
                new_tokens.extend(seg["tokens"])
            else:
                break
            j += 1
            if j < n and segments[j]["op"] != "equal":
                continue
            # A bridge is absorbed only if it is genuinely tiny and another
            # change immediately follows it.
            if (
                j < n - 1
                and segments[j]["op"] == "equal"
                and segments[j + 1]["op"] != "equal"
                and _is_short_bridge(segments[j])
            ):
                old_tokens.extend(segments[j]["tokens"])
                new_tokens.extend(segments[j]["tokens"])
                j += 1
                continue
            break
        if has_del and has_ins:
            emit("delete", old_tokens)
            emit("insert", new_tokens)
        elif has_del:
            emit("delete", old_tokens)
        elif has_ins:
            emit("insert", new_tokens)
        i = j
    return out


def _is_short_bridge(seg: dict[str, Any]) -> bool:
    tokens = seg.get("tokens", [])
    meaningful = sum(1 for t in tokens if _is_meaningful(t))
    chars = sum(len(t.get("v", "")) for t in tokens if t["k"] not in ("s", "p"))
    return meaningful <= 2 and chars <= 26


def diff_tokens(
    old_tokens: list[dict[str, str]], new_tokens: list[dict[str, str]]
) -> tuple[list[dict[str, Any]], int, int]:
    """Return segments with ops equal / delete / insert and token counts."""
    a = [_token_key(t) for t in old_tokens]
    b = [_token_key(t) for t in new_tokens]
    sm = SequenceMatcher(None, a, b, autojunk=False)
    segments: list[dict[str, Any]] = []
    inserted = 0
    deleted = 0

    def add(op: str, toks: list[dict[str, str]]) -> None:
        if not toks:
            return
        if segments and segments[-1]["op"] == op:
            segments[-1]["tokens"].extend(toks)
        else:
            segments.append({"op": op, "tokens": list(toks)})

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            add("equal", new_tokens[j1:j2])
        elif tag == "delete":
            chunk = old_tokens[i1:i2]
            deleted += sum(1 for t in chunk if _is_meaningful(t))
            add("delete", chunk)
        elif tag == "insert":
            chunk = new_tokens[j1:j2]
            inserted += sum(1 for t in chunk if _is_meaningful(t))
            add("insert", chunk)
        else:  # replace
            old_chunk = old_tokens[i1:i2]
            new_chunk = new_tokens[j1:j2]
            deleted += sum(1 for t in old_chunk if _is_meaningful(t))
            inserted += sum(1 for t in new_chunk if _is_meaningful(t))
            add("delete", old_chunk)
            add("insert", new_chunk)
    compacted = _compact_replacement_runs(segments)
    inserted = sum(1 for seg in compacted if seg["op"] == "insert" for t in seg["tokens"] if _is_meaningful(t))
    deleted = sum(1 for seg in compacted if seg["op"] == "delete" for t in seg["tokens"] if _is_meaningful(t))
    return compacted, inserted, deleted


def _has_changes(segments: list[dict[str, Any]] | None) -> bool:
    return bool(segments and any(s["op"] != "equal" for s in segments))


def _line_diff(old_raw: str, new_raw: str, old_line: int, new_line: int) -> list[dict[str, Any]]:
    a = old_raw.split("\n")
    b = new_raw.split("\n")
    sm = SequenceMatcher(None, a, b, autojunk=False)
    out: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            count = i2 - i1
            if count <= 6:
                for off in range(count):
                    out.append({"op": "equal", "old_line": old_line + i1 + off, "new_line": new_line + j1 + off, "text": a[i1 + off]})
            else:
                for off in range(2):
                    out.append({"op": "equal", "old_line": old_line + i1 + off, "new_line": new_line + j1 + off, "text": a[i1 + off]})
                out.append({"op": "skip", "count": count - 4})
                for off in range(count - 2, count):
                    out.append({"op": "equal", "old_line": old_line + i1 + off, "new_line": new_line + j1 + off, "text": a[i1 + off]})
        else:
            if tag in ("replace", "delete"):
                for off in range(i2 - i1):
                    out.append({"op": "delete", "old_line": old_line + i1 + off, "new_line": None, "text": a[i1 + off]})
            if tag in ("replace", "insert"):
                for off in range(j2 - j1):
                    out.append({"op": "insert", "old_line": None, "new_line": new_line + j1 + off, "text": b[j1 + off]})
    return out


def _without_caption(block: Block) -> str:
    raw = block.raw
    if block.caption:
        m = re.search(r"\\caption\s*(?:\[[^\]]*\]\s*)?\{", raw)
        if m:
            close = m.end() - 1
            depth = 0
            k = close
            while k < len(raw):
                if raw[k] == "\\":
                    k += 2
                    continue
                if raw[k] == "{":
                    depth += 1
                elif raw[k] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            raw = raw[: m.start()] + "\\caption{}" + raw[k + 1 :] if k < len(raw) else raw
    return norm_ws(strip_comments(raw))


def _view(block: Block) -> dict[str, Any]:
    return {
        "raw_start": block.raw_start,
        "line": block.line,
        "end_line": block.end_line,
        "raw": block.raw,
        "tokens": block.tokens,
        "caption": block.caption,
        "caption_tokens": block.caption_tokens,
        "label": block.label,
        "env": block.env,
        "image": block.image,
        "level": block.level,
        "starred": block.starred,
        "number": block.number,
        "env_number": block.env_number,
        "section": block.section,
        "title": block.title,
        "formula": block.formula,
        "items": block.items,
    }


def _count_tokens(tokens: list[dict[str, str]]) -> int:
    return sum(1 for t in tokens if _is_meaningful(t) or t["k"] == "w")


def _base_counts() -> dict[str, int]:
    return {"inserted": 0, "deleted": 0}


def _entry_for_new(
    old: Block | None,
    new: Block,
    status: str,
    old_index: int | None,
    new_index: int,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": new.kind,
        "status": status,
        "is_origin": False,
        "old": _view(old) if old is not None and status not in ("unchanged",) else None,
        "new": _view(new),
        "diff_kind": "none",
        "segments": None,
        "caption_segments": None,
        "caption_changed": False,
        "source_changed": False,
        "source_diff": None,
        "counts": _base_counts(),
        "_old_index": old_index,
        "_new_index": new_index,
    }
    if status in ("unchanged", "moved", "moved_modified") and old is None:
        entry["old"] = None
    if status == "modified" and old is not None:
        entry["old"] = _view(old)

    if status == "added":
        if new.kind in TEXT_KINDS:
            entry["counts"]["inserted"] = _count_tokens(new.tokens)
        elif new.kind in CAPTION_KINDS:
            entry["counts"]["inserted"] = _count_tokens(new.caption_tokens)
        elif new.kind == "equation":
            entry["counts"]["inserted"] = 1 if new.formula else 0
        return entry

    if status == "removed":
        # Removed blocks are constructed as anchors, not through this helper.
        return entry

    if old is None:
        return entry

    if status in ("modified", "moved_modified"):
        entry["source_changed"] = old.canonical != new.canonical
        if entry["source_changed"]:
            entry["source_diff"] = _line_diff(old.raw, new.raw, old.line, new.line)
        if new.kind in TEXT_KINDS:
            segs, ins, dele = diff_tokens(old.tokens, new.tokens)
            entry["counts"] = {"inserted": ins, "deleted": dele}
            if _has_changes(segs):
                entry["segments"] = segs
                entry["diff_kind"] = "inline"
            elif entry["source_changed"]:
                entry["diff_kind"] = "source"
        elif new.kind in CAPTION_KINDS:
            segs, ins, dele = diff_tokens(old.caption_tokens, new.caption_tokens)
            entry["caption_changed"] = _has_changes(segs)
            if entry["caption_changed"]:
                entry["caption_segments"] = segs
                entry["diff_kind"] = "caption"
            else:
                entry["diff_kind"] = "source"
            entry["counts"] = {"inserted": ins, "deleted": dele}
            entry["source_changed"] = _without_caption(old) != _without_caption(new)
        elif new.kind == "equation":
            entry["diff_kind"] = "equation"
            entry["counts"] = {"inserted": 1 if old.formula != new.formula else 0, "deleted": 1 if old.formula != new.formula else 0}
        else:
            entry["diff_kind"] = "source"
    return entry


def _anchor_for_old(old: Block, old_index: int, status: str, target_new_index: int | None = None) -> dict[str, Any]:
    return {
        "kind": old.kind,
        "status": status,
        "is_origin": status == "move_origin",
        "old": _view(old),
        "new": None,
        "diff_kind": "none",
        "segments": None,
        "caption_segments": None,
        "caption_changed": False,
        "source_changed": False,
        "source_diff": None,
        "counts": {"inserted": 0, "deleted": _count_tokens(old.tokens) if old.kind in TEXT_KINDS else 0},
        "_old_index": old_index,
        "_new_index": None,
        "_target_new_index": target_new_index,
    }


def _exact_pairs(A: list[Block], B: list[Block]) -> list[tuple[int, int]]:
    buckets: dict[tuple[str, str], tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for i, a in enumerate(A):
        buckets[(a.kind, a.canonical)][0].append(i)
    for j, b in enumerate(B):
        buckets[(b.kind, b.canonical)][1].append(j)
    pairs: list[tuple[int, int]] = []
    for ai, bj in buckets.values():
        pairs.extend(zip(ai, bj))
    pairs.sort()
    return pairs


def _lis_members(pairs: list[tuple[int, int]]) -> set[int]:
    """Indices of pairs in a longest strictly increasing subsequence of new indices."""
    if not pairs:
        return set()
    pairs = sorted(pairs)
    tails: list[int] = []
    tail_pair: list[int] = []
    previous = [-1] * len(pairs)
    for idx, (_, j) in enumerate(pairs):
        pos = bisect_left(tails, j)
        if pos == len(tails):
            tails.append(j)
            tail_pair.append(idx)
        else:
            tails[pos] = j
            tail_pair[pos] = idx
        if pos:
            previous[idx] = tail_pair[pos - 1]
    result: set[int] = set()
    cur = tail_pair[-1]
    while cur >= 0:
        result.add(cur)
        cur = previous[cur]
    return result


def _nw_align(A: list[Block], B: list[Block], ai: list[int], bj: list[int]) -> list[tuple[int, int]]:
    n, m = len(ai), len(bj)
    if not n or not m:
        return []
    neg_inf = -10**9
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    choice = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0] = -float(i)
        choice[i][0] = 2
    for j in range(1, m + 1):
        dp[0][j] = -float(j)
        choice[0][j] = 3
    sim_cache: dict[tuple[int, int], float] = {}
    for i in range(1, n + 1):
        a = A[ai[i - 1]]
        for j in range(1, m + 1):
            b = B[bj[j - 1]]
            best = dp[i - 1][j] - 1.0
            ch = 2
            cand = dp[i][j - 1] - 1.0
            if cand > best + 1e-12:
                best = cand
                ch = 3
            if a.kind == b.kind:
                sim = similarity(a, b)
                sim_cache[(i, j)] = sim
                if sim >= MATCH_THRESHOLDS.get(a.kind, 0.4):
                    cand = dp[i - 1][j - 1] + 2.0 + 2.0 * sim
                    if cand >= best - 1e-12:
                        best = cand
                        ch = 1
            dp[i][j] = best
            choice[i][j] = ch
    pairs: list[tuple[int, int]] = []
    i, j = n, m
    while i > 0 or j > 0:
        ch = choice[i][j]
        if i > 0 and j > 0 and ch == 1:
            pairs.append((ai[i - 1], bj[j - 1]))
            i -= 1
            j -= 1
        elif i > 0 and (j == 0 or ch == 2):
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    return pairs


def _pair_blocks(old: Document, new: Document) -> dict[str, Any]:
    A = [b for b in old.blocks if b.kind != "layout"]
    B = [b for b in new.blocks if b.kind != "layout"]
    # Work with original indices via explicit lists.
    exact = _exact_pairs(A, B)
    exact_old = {i for i, _ in exact}
    exact_new = {j for _, j in exact}

    # Near-identical blocks are candidate anchors too.  This catches a block
    # that was moved AND lightly edited before the local alignment can claim it
    # as a normal in-place modification.
    cands: list[tuple[float, int, int]] = []
    for i, a in enumerate(A):
        if i in exact_old:
            continue
        for j, b in enumerate(B):
            if j in exact_new or a.kind != b.kind:
                continue
            sim = similarity(a, b)
            if sim >= MOVE_THRESHOLDS.get(a.kind, 0.68):
                cands.append((sim, i, j))
    cands.sort(key=lambda x: (-x[0], abs(x[1] - x[2])))
    used_i = set(exact_old)
    used_j = set(exact_new)
    near: list[tuple[int, int]] = []
    for sim, i, j in cands:
        if i not in used_i and j not in used_j:
            near.append((i, j))
            used_i.add(i)
            used_j.add(j)

    anchors = sorted(set(exact) | set(near))
    lis = _lis_members(anchors)
    statuses: dict[tuple[int, int], str] = {}
    for idx, (i, j) in enumerate(anchors):
        same = A[i].canonical == B[j].canonical
        if idx in lis:
            statuses[(i, j)] = "unchanged" if same else "modified"
        else:
            statuses[(i, j)] = "moved" if same else "moved_modified"

    rem_i = [i for i in range(len(A)) if i not in used_i]
    rem_j = [j for j in range(len(B)) if j not in used_j]
    local = _nw_align(A, B, rem_i, rem_j)
    for i, j in local:
        statuses[(i, j)] = "unchanged" if A[i].canonical == B[j].canonical else "modified"
        used_i.add(i)
        used_j.add(j)
    return {
        "A": A,
        "B": B,
        "pairs": [(i, j, statuses[(i, j)]) for (i, j) in sorted(statuses, key=lambda p: p[1])],
        "pair_by_old": {i: (j, st) for (i, j), st in statuses.items()},
        "pair_by_new": {j: (i, st) for (i, j), st in statuses.items()},
    }


def _plain_excerpt(tokens: list[dict[str, str]], n: int = 88) -> str:
    s = tokens_to_plain(tokens)
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def compare_documents(old: Document, new: Document) -> dict[str, Any]:
    """Compare two parsed documents and return blocks, changes and outline."""
    paired = _pair_blocks(old, new)
    A: list[Block] = paired["A"]
    B: list[Block] = paired["B"]
    pair_by_old: dict[int, tuple[int, str]] = paired["pair_by_old"]
    pair_by_new: dict[int, tuple[int, str]] = paired["pair_by_new"]

    new_entries: list[dict[str, Any] | None] = [None] * len(B)
    for j, b in enumerate(B):
        if j in pair_by_new:
            i, status = pair_by_new[j]
            e = _entry_for_new(A[i], b, status, i, j)
        else:
            e = _entry_for_new(None, b, "added", None, j)
        new_entries[j] = e

    # Old blocks that have no local destination are shown as their own blocks
    # (deletions), while moved blocks leave a clickable origin marker.
    slots: list[list[dict[str, Any]]] = [[] for _ in range(len(B) + 1)]
    for i, a in enumerate(A):
        if i in pair_by_old:
            j, status = pair_by_old[i]
            if status not in ("moved", "moved_modified"):
                continue
            anchor = _anchor_for_old(a, i, "move_origin", j)
        else:
            anchor = _anchor_for_old(a, i, "removed")
        prev_j = -1
        for k in range(i - 1, -1, -1):
            if k in pair_by_old:
                kj, kstatus = pair_by_old[k]
                if kstatus not in ("moved", "moved_modified"):
                    prev_j = kj
                    break
        slot = max(0, min(len(B), prev_j + 1))
        slots[slot].append(anchor)

    entries: list[dict[str, Any]] = []
    entries.extend(slots[0])
    for j, e in enumerate(new_entries):
        assert e is not None
        entries.append(e)
        entries.extend(slots[j + 1])

    # Assign stable ids in display order.
    for idx, e in enumerate(entries):
        e["uid"] = f"b{idx + 1}"
        e["change_id"] = None
        e["change_seq"] = None
        e["is_primary"] = False

    # Primary entry for each change: the destination/current block, or the
    # deletion anchor itself.  A move origin is only a pointer.
    primary: list[dict[str, Any]] = []
    for e in entries:
        if e["is_origin"]:
            continue
        if e["status"] in CHANGE_TYPES:
            primary.append(e)
    uid_by_new: dict[int, str] = {}
    for e in entries:
        if e["_new_index"] is not None:
            uid_by_new[e["_new_index"]] = e["uid"]

    for seq, e in enumerate(primary, 1):
        e["change_seq"] = seq
        e["change_id"] = f"c{seq}"
        e["is_primary"] = True

    # Link move origins to their destination entries.
    for e in entries:
        if e["is_origin"] and e["_target_new_index"] is not None:
            target = next(x for x in entries if x["_new_index"] == e["_target_new_index"])
            e["change_seq"] = target["change_seq"]
            e["change_id"] = target["change_id"]
            e["target_uid"] = target["uid"]
        elif not e["is_origin"] and e["status"] in ("moved", "moved_modified"):
            target_old = e["_old_index"]
            origin = next((x for x in entries if x["is_origin"] and x["_old_index"] == target_old), None)
            e["origin_uid"] = origin["uid"] if origin else None
        else:
            e["origin_uid"] = None

    changes: list[dict[str, Any]] = []
    for e in entries:
        if not e["is_primary"]:
            continue
        old_v = e.get("old")
        new_v = e.get("new")
        target = new_v or old_v or {}
        changes.append(
            {
                "id": e["change_id"],
                "seq": e["change_seq"],
                "type": e["status"],
                "kind": e["kind"],
                "target_uid": e["uid"],
                "origin_uid": e.get("origin_uid"),
                "section": (new_v or old_v or {}).get("section", ""),
                "from_section": old_v.get("section") if old_v else None,
                "to_section": new_v.get("section") if new_v else None,
                "from_line": old_v.get("line") if old_v else None,
                "to_line": new_v.get("line") if new_v else None,
                "counts": e["counts"],
                "diff_kind": e["diff_kind"],
                "has_inline": bool(e.get("segments") or e.get("caption_segments")),
                "caption_changed": e.get("caption_changed", False),
                "source_changed": e.get("source_changed", False),
                "preview": _change_preview(e),
            }
        )

    # Outline refers to headings in the target version.
    outline: list[dict[str, Any]] = []
    for j, b in enumerate(B):
        if b.kind == "heading" and b.level is not None and b.level <= 3:
            outline.append(
                {
                    "block_uid": uid_by_new.get(j),
                    "level": b.level,
                    "number": b.number or "",
                    "title": _plain_tex(b.title or "", new.macros),
                    "section": b.section,
                    "line": b.line,
                    "changed": B[j].canonical != (A[pair_by_new[j][0]].canonical if j in pair_by_new else None),
                    "status": pair_by_new[j][1] if j in pair_by_new else "added",
                }
            )

    # Public payload: drop private bookkeeping fields.
    clean_entries: list[dict[str, Any]] = []
    for e in entries:
        clean = {k: v for k, v in e.items() if not k.startswith("_")}
        clean_entries.append(clean)

    by_type = Counter(e["type"] for e in changes)
    stats = {
        "changes": len(changes),
        "by_type": dict(by_type),
        "inserted": sum(e["counts"].get("inserted", 0) for e in changes),
        "deleted": sum(e["counts"].get("deleted", 0) for e in changes),
        "blocks": len(clean_entries),
    }
    return {
        "blocks": clean_entries,
        "changes": changes,
        "outline": outline,
        "stats": stats,
    }


def _change_preview(entry: dict[str, Any]) -> dict[str, str]:
    """Small plain-text hints for the change list (the UI renders rich text itself)."""
    old = entry.get("old")
    new = entry.get("new")
    status = entry["status"]
    old_tokens = old.get("tokens", []) if old else []
    new_tokens = new.get("tokens", []) if new else []
    if entry["kind"] in CAPTION_KINDS:
        old_tokens = old.get("caption_tokens", []) if old else []
        new_tokens = new.get("caption_tokens", []) if new else []
    if status == "moved":
        return {
            "lead": "整体移动，内容未改",
            "before": "",
            "after": _plain_excerpt(new_tokens) if new_tokens else "图表 / 源码块",
        }
    if status == "moved_modified":
        return {
            "lead": "移至新位置并改写",
            "before": _plain_excerpt(old_tokens, 66),
            "after": _plain_excerpt(new_tokens, 66),
        }
    if status == "added":
        return {"lead": "新增内容", "before": "", "after": _plain_excerpt(new_tokens) if new_tokens else "新增源码块"}
    if status == "removed":
        return {"lead": "删去内容", "before": _plain_excerpt(old_tokens) if old_tokens else "删去源码块", "after": ""}
    if entry.get("segments") or entry.get("caption_segments"):
        segs = entry.get("segments") or entry.get("caption_segments") or []
        deletes: list[dict[str, str]] = []
        inserts: list[dict[str, str]] = []
        for seg in segs:
            if seg["op"] == "delete":
                deletes.extend(seg["tokens"])
            elif seg["op"] == "insert":
                inserts.extend(seg["tokens"])
        return {
            "lead": "行文改写",
            "before": _plain_excerpt(deletes, 74) if deletes else "",
            "after": _plain_excerpt(inserts, 74) if inserts else "",
        }
    if entry["kind"] in ("figure", "table"):
        return {"lead": "图表排版或源码参数更新", "before": "", "after": ""}
    if entry["kind"] == "equation":
        return {"lead": "公式更新", "before": "", "after": entry.get("new", {}).get("formula", "")[:74] if entry.get("new") else ""}
    if entry["kind"] == "list":
        return {"lead": "列表条目或 \\item 内容有改动；展开正文中的源码差异查看", "before": "", "after": ""}
    if entry["kind"] in ("algorithm", "environment", "preamble"):
        return {"lead": "排版环境或导言区源码有改动", "before": "", "after": ""}
    return {"lead": "源码调整（仅标签、格式或结构）", "before": "", "after": ""}
