"""Assemble the API payload consumed by the review workspace."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from pathlib import Path
import re

from .diffing import compare_documents
from .document import Document
from .store import Store, StoreError


def _select_rounds(project: dict[str, Any], to_rid: str, scope: str) -> tuple[dict[str, Any], dict[str, Any]]:
    rounds = project["rounds"]
    to_round = next((r for r in rounds if r["id"] == to_rid), None)
    if to_round is None:
        raise StoreError("修订版本不存在。", 404, "round_not_found")
    to_index = rounds.index(to_round)
    if scope == "previous":
        return rounds[max(0, to_index - 1)], to_round
    if scope == "cumulative":
        return rounds[0], to_round
    if not isinstance(scope, str) or not scope:
        raise StoreError("请选择要对比的历史版本。", 400, "invalid_scope")
    from_index = next((i for i, r in enumerate(rounds) if r["id"] == scope), None)
    if from_index is None:
        raise StoreError("要对比的历史版本不存在。", 404, "round_not_found")
    if from_index >= to_index:
        raise StoreError("只能与当前版本之前的版本比较。请选择更早的版本。", 400, "invalid_scope")
    return rounds[from_index], to_round


def _pdf_content_rect(page: Any) -> Any:
    """Return the visible drawing/text bounds of a PDF figure page.

    Many authors export a figure as a full letter/A4 page with the actual
    graphic occupying only a strip of it.  Cropping to the drawn content keeps
    previews useful and, more importantly, makes the reserved aspect ratio
    describe the figure instead of a mostly blank page.
    """
    page_rect = page.rect
    try:
        import fitz

        rects = [item[1] for item in page.get_bboxlog()]
        if not rects:
            return page_rect
        union = fitz.Rect(rects[0])
        for rect in rects[1:]:
            union |= rect
        union = union & page_rect
        if union.is_empty or union.is_infinite:
            return page_rect
        # Already tightly exported (the common case for paper figures).
        if page_rect.get_area() > 0 and union.get_area() > page_rect.get_area() * 0.94:
            return page_rect
        pad_x = max(1.0, union.width * 0.012)
        pad_y = max(1.0, union.height * 0.012)
        padded = fitz.Rect(union.x0 - pad_x, union.y0 - pad_y, union.x1 + pad_x, union.y1 + pad_y)
        padded = padded & page_rect
        return page_rect if padded.is_empty or padded.is_infinite else padded
    except Exception:
        return page_rect


def _image_size(path: Path) -> tuple[int, int] | None:
    """Best-effort natural dimensions, used to prevent layout shift in the reader."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            import fitz  # PyMuPDF

            doc = fitz.open(str(path))
            try:
                content = _pdf_content_rect(doc.load_page(0))
                return max(1, int(content.width * 2)), max(1, int(content.height * 2))
            finally:
                doc.close()
        if suffix == ".svg":
            head = path.read_text(encoding="utf-8", errors="ignore")[:2000]
            m = re.search(r"viewBox=['\"]\s*[-\d.]+\s+[-\d.]+\s+([\d.]+)\s+([\d.]+)", head)
            if m:
                return max(1, int(float(m.group(1)))), max(1, int(float(m.group(2))))
            return None
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None


def _attach_images(store: Store, pid: str, round_id: str, view: dict[str, Any] | None, kind: str, version: str) -> None:
    if view is None:
        return
    view["image_url"] = None
    view["image_width"] = None
    view["image_height"] = None
    if kind != "figure":
        return
    image = view.get("image")
    resolved = store.resolve_image(pid, round_id, image or "")
    if resolved:
        rel, image_path = resolved
        view["image_url"] = (
            f"/api/projects/{quote(pid)}/rounds/{quote(round_id)}/file"
            f"?path={quote(rel, safe='')}&preview=1&v={version[:10]}"
        )
        size = _image_size(image_path)
        if size:
            view["image_width"], view["image_height"] = size


def build_review(store: Store, pid: str, to_rid: str, scope: str = "previous") -> dict[str, Any]:
    project = store.get_project(pid)
    raw_project = store._read_project(pid)
    from_round, to_round = _select_rounds(raw_project, to_rid, scope)
    old_doc: Document = store.get_analysis(pid, from_round)
    new_doc: Document = store.get_analysis(pid, to_round)
    cmp = compare_documents(old_doc, new_doc)

    for block in cmp["blocks"]:
        _attach_images(store, pid, from_round["id"], block.get("old"), block["kind"], from_round["digest"])
        _attach_images(store, pid, to_round["id"], block.get("new"), block["kind"], to_round["digest"])

    assets = store.changed_assets(pid, from_round["id"], to_round["id"])
    same = from_round["id"] == to_round["id"]
    return {
        "project": {"id": project["id"], "title": project["title"]},
        "paper_title": new_doc.title or old_doc.title or project["title"],
        "from_round": store._public_round(from_round),
        "to_round": store._public_round(to_round),
        "scope": scope,
        "is_same": same,
        "is_baseline": to_round["seq"] == 0,
        "main_file": raw_project["main_file"],
        "blocks": cmp["blocks"],
        "changes": cmp["changes"],
        "outline": cmp["outline"],
        "stats": cmp["stats"],
        "assets": assets,
        "macros": {"old": old_doc.macros, "new": new_doc.macros},
        "macro_defs": {"old": old_doc.macro_defs, "new": new_doc.macro_defs},
        "citations": {"old": old_doc.citations, "new": new_doc.citations},
        "labels": {"old": old_doc.labels, "new": new_doc.labels},
    }
