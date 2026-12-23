"""Local project storage: immutable snapshots, revisions and analyses."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
import uuid
from typing import Any, Iterable
from urllib.parse import urlsplit

from .document import Document, parse_document

_SKIP_PARTS = {".git", ".svn", "__MACOSX", "node_modules", ".texproof", ".DS_Store", "Thumbs.db"}
_SKIP_SUFFIXES = (".aux", ".log", ".out", ".fls", ".fdb_latexmk", ".synctex.gz", ".toc", ".lof", ".lot")
DATA_FORMAT_VERSION = 2
# Once a round is the latest one, a manually uploaded revision can be edited
# in place just like a web working copy.  The untouched baseline and all
# historical rounds stay read-only snapshots.
EDITABLE_ORIGINS = {"upload", "manual_copy"}


class StoreError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_text_file(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def validate_rel_path(rel: str) -> str:
    """Validate an uploaded, browser-supplied POSIX-style relative path."""
    if not isinstance(rel, str):
        raise StoreError("文件路径无效。")
    rel = rel.replace("\\", "/").strip()
    if not rel or "\x00" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise StoreError(f"拒绝不安全的文件路径：{rel[:80]}")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise StoreError(f"拒绝越界路径：{rel[:80]}")
    if any(p in _SKIP_PARTS for p in parts):
        raise StoreError(f"不支持的路径：{rel[:80]}")
    return "/".join(parts)


def _safe_rel_from_disk(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def iter_files(root: Path, *, skip_build: bool = True) -> Iterable[tuple[str, Path]]:
    if not root.exists():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = _safe_rel_from_disk(root, path)
        parts = PurePosixPath(rel).parts
        if any(p in _SKIP_PARTS for p in parts):
            continue
        if skip_build and path.name.lower().endswith(_SKIP_SUFFIXES):
            continue
        yield rel, path


def compute_snapshot_digest(root: Path) -> str:
    h = hashlib.sha256()
    for rel, path in iter_files(root, skip_build=False):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(sha256_bytes(path.read_bytes()).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def detect_main_file(root: Path, preferred: str | None = None) -> str:
    if preferred:
        rel = validate_rel_path(preferred)
        if (root / PurePosixPath(rel)).is_file():
            return rel
        raise StoreError(f"未找到指定的主文件：{rel}")
    top_tex = sorted(p for p in root.glob("*.tex") if p.is_file())
    for p in top_tex:
        if p.name.lower() == "main.tex":
            return p.name
    candidates: list[tuple[int, str]] = []
    for p in top_tex:
        txt = read_text_file(p)
        if "\\documentclass" in txt and "\\begin{document}" in txt:
            candidates.append((p.name.count("_") + p.name.count("-"), p.name))
    if candidates:
        candidates.sort()
        return candidates[0][1]
    if top_tex:
        raise StoreError("找到 .tex 文件，但没有发现包含 \\documentclass 与 \\begin{document} 的主文件。")
    # Nested main.tex is allowed as a last resort.
    nested = sorted(root.rglob("main.tex"))
    if nested:
        return nested[0].relative_to(root).as_posix()
    raise StoreError("所选文件夹里没有找到 LaTeX 主文件（.tex）。")


class Store:
    def __init__(self, data_dir: Path, sample_dir: Path | None = None):
        self.data_dir = Path(data_dir).resolve()
        self.projects_dir = self.data_dir / "projects"
        self.cache_dir = self.data_dir / "cache"
        self.work_dir = self.data_dir / "work"
        self.ai_settings_path = self.data_dir / "ai_settings.json"
        self.registry_path = self.data_dir / "projects.json"
        self.preferences_path = self.data_dir / "preferences.json"
        for d in (self.cache_dir, self.work_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.sample_dir = Path(sample_dir).resolve() if sample_dir else None
        self._lock = threading.RLock()
        self._analysis_cache: "OrderedDict[str, Document]" = OrderedDict()
        self._migrate_storage()
        if not self.list_projects() and self.sample_dir:
            self._seed_sample()

    # ------------------------------------------------------------------ seed
    def _seed_sample(self) -> None:
        original = self.sample_dir / "original"
        revised = self.sample_dir / "revised"
        if not (original / "main.tex").is_file() or not (revised / "main.tex").is_file():
            return
        try:
            files = self._files_from_directory(original)
            project = self.create_project("合成示例：Aurora 阅读小组笔记", files, is_demo=True)
            rev_files = self._files_from_directory(revised)
            self.add_revision(
                project["id"],
                rev_files,
                label="第 1 轮润色",
                note="改写摘要和引言，新增表格项与结论句，并将一段讨论移到附录。",
            )
            # Mark the demo on the revision as well, so a later user-created
            # revision is not presented as part of the bundled sample.
            meta = self._read_project(project["id"])
            meta["rounds"][-1]["is_demo"] = True
            self._write_project(meta)
        except Exception as exc:  # never prevent the app from starting
            print(f"[texproof] 样例初始化失败（可忽略，之后可在界面导入）：{exc}")

    def _files_from_directory(self, root: Path) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        for rel, path in iter_files(root):
            files[rel] = path.read_bytes()
        return files

    # ---------------------------------------------------------- data versions
    @staticmethod
    def _schema_version(raw: dict[str, Any]) -> int:
        value = raw.get("format_version", raw.get("version", 1))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return 1
        return value

    def _migrate_storage(self) -> None:
        """Upgrade metadata additively, always leaving a backup first.

        Snapshots (``rounds/*/files``) are never rewritten by a migration.
        Version 1 (TexProof 1.0.x) had no explicit version field; it is
        normalized to version 2 here without dropping any keys.
        """
        if DATA_FORMAT_VERSION <= 1:
            return
        with self._lock:
            if not self.data_dir.exists():
                return
            pending_global: list[tuple[Path, dict[str, Any], int]] = []
            for path in (self.registry_path, self.ai_settings_path, self.preferences_path):
                if not path.is_file():
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                old = self._schema_version(raw)
                if old < DATA_FORMAT_VERSION:
                    pending_global.append((path, raw, old))
            registry_entries: list[dict[str, Any]] = []
            try:
                registry_for_paths = json.loads(self.registry_path.read_text(encoding="utf-8"))
                if isinstance(registry_for_paths, dict):
                    registry_entries = registry_for_paths.get("projects") or []
            except Exception:
                pass
            state_dirs: set[Path] = set()
            if self.projects_dir.exists():
                state_dirs.update(p for p in self.projects_dir.glob("p-*") if (p / "project.json").is_file())
            for entry in registry_entries:
                if not isinstance(entry, dict) or not entry.get("root"):
                    continue
                pdir = Path(entry["root"]).expanduser().resolve() / ".texproof"
                if (pdir / "project.json").is_file():
                    state_dirs.add(pdir)
            pending_projects: list[tuple[Path, dict[str, Any], int, list[Path]]] = []
            for pdir in sorted(state_dirs):
                project_path = pdir / "project.json"
                try:
                    raw = json.loads(project_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                old = self._schema_version(raw)
                if old >= DATA_FORMAT_VERSION:
                    continue
                changed_paths: list[Path] = []
                for name in ("project.json", "ai_card.json", "ai_ledger.json"):
                    candidate = pdir / name
                    if not candidate.is_file():
                        continue
                    try:
                        data = json.loads(candidate.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if isinstance(data, dict) and self._schema_version(data) < DATA_FORMAT_VERSION:
                        changed_paths.append(candidate)
                pending_projects.append((pdir, raw, old, changed_paths))
            if not pending_global and not pending_projects:
                return
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            old_versions = [x[2] for x in pending_global] + [x[2] for x in pending_projects]
            oldest = min(old_versions) if old_versions else 1
            global_backup_dir = self.data_dir / "backups" / f"pre-v{oldest}-to-v{DATA_FORMAT_VERSION}-{timestamp}"
            if pending_global:
                global_backup_dir.mkdir(parents=True, exist_ok=True)
                for path, _, _ in pending_global:
                    shutil.copy2(path, global_backup_dir / path.name)
            for path, raw, old in pending_global:
                raw = dict(raw)
                raw.pop("version", None)
                raw["format_version"] = DATA_FORMAT_VERSION
                tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.migration.tmp")
                tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
            for pdir, project_raw, old, changed_paths in pending_projects:
                backup_dir = pdir / "backups" / f"pre-v{old}-to-v{DATA_FORMAT_VERSION}-{timestamp}"
                backup_dir.mkdir(parents=True, exist_ok=True)
                for path in changed_paths:
                    shutil.copy2(path, backup_dir / path.name)
                for path in changed_paths:
                    try:
                        raw = json.loads(path.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    raw = dict(raw)
                    raw.pop("version", None)
                    raw["format_version"] = DATA_FORMAT_VERSION
                    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.migration.tmp")
                    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp, path)

    # ------------------------------------------------------------ project CRUD
    def _read_registry(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return {"projects": []}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except Exception:
            return {"projects": []}
        rows = data.get("projects") if isinstance(data, dict) and isinstance(data.get("projects"), list) else []
        clean: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid = row.get("id")
            root = row.get("root")
            if not isinstance(pid, str) or not re.fullmatch(r"p-[0-9a-f]{6,32}", pid):
                continue
            if not isinstance(root, str) or not root.strip():
                continue
            clean.append({**row, "id": pid, "root": str(Path(root).expanduser().resolve())})
        return {"projects": clean}

    def _write_registry(self, registry: dict[str, Any]) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v for k, v in registry.items() if k not in ("version", "format_version")}
        payload["format_version"] = DATA_FORMAT_VERSION
        payload["projects"] = registry.get("projects", [])
        tmp = self.registry_path.with_name(f".projects-{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.registry_path)

    def _registry_entry(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            registry = self._read_registry()
        return next((row for row in registry["projects"] if row.get("id") == pid), None)

    def _register_project(self, entry: dict[str, Any]) -> None:
        with self._lock:
            registry = self._read_registry()
            root = str(Path(entry["root"]).expanduser().resolve())
            previous = next((row for row in registry["projects"] if row.get("id") == entry["id"]), None)
            rows = [
                row for row in registry["projects"]
                if row.get("id") != entry["id"] and str(Path(row["root"]).resolve()) != root
            ]
            merged = {**entry, "root": root}
            if previous and previous.get("created_at"):
                merged.setdefault("created_at", previous["created_at"])
            rows.append(merged)
            self._write_registry({"projects": rows})

    def _unregister_project(self, pid: str) -> None:
        with self._lock:
            registry = self._read_registry()
            rows = [row for row in registry["projects"] if row.get("id") != pid]
            if len(rows) != len(registry["projects"]):
                self._write_registry({"projects": rows})

    def _touch_registry(self, project: dict[str, Any]) -> None:
        root = project.get("root")
        if not root:
            return
        with self._lock:
            registry = self._read_registry()
            changed = False
            for row in registry["projects"]:
                if row.get("id") == project["id"]:
                    row["title"] = project.get("title") or row.get("title", "")
                    row["updated_at"] = project.get("updated_at") or row.get("updated_at")
                    row["root"] = str(Path(root).expanduser().resolve())
                    changed = True
            if changed:
                self._write_registry(registry)

    def _project_dir(self, pid: str) -> Path:
        if not re.fullmatch(r"p-[0-9a-f]{6,32}", pid or ""):
            raise StoreError("论文项目不存在。", 404, "project_not_found")
        entry = self._registry_entry(pid)
        if entry is not None:
            return Path(entry["root"]).expanduser().resolve() / ".texproof"
        return self.projects_dir / pid

    def _read_project(self, pid: str) -> dict[str, Any]:
        path = self._project_dir(pid) / "project.json"
        if not path.is_file():
            raise StoreError("论文项目不存在。", 404, "project_not_found")
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StoreError(f"项目元数据损坏：{exc}", 500, "project_corrupt") from exc
        return self._normalize_editable(project)

    def _write_project(self, project: dict[str, Any]) -> None:
        pdir = self._project_dir(project["id"])
        self._write_project_to(pdir, project)
        self._touch_registry(project)

    @staticmethod
    def _write_project_to(pdir: Path, project: dict[str, Any]) -> None:
        Store._normalize_editable(project)
        project.setdefault("format_version", DATA_FORMAT_VERSION)
        pdir.mkdir(parents=True, exist_ok=True)
        path = pdir / "project.json"
        tmp = pdir / f".project-{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _normalize_editable(project: dict[str, Any]) -> dict[str, Any]:
        """Derive editability from the latest round instead of stale flags.

        Pre-1.3 projects may carry ``editable: false`` on their latest uploaded
        round.  Normalizing on every read makes those projects editable
        immediately without a destructive migration.
        """
        rounds = project.get("rounds")
        if not isinstance(rounds, list):
            return project
        latest_id = rounds[-1].get("id") if rounds else None
        for round_ in rounds:
            if not isinstance(round_, dict):
                continue
            origin = round_.get("origin", "upload")
            round_["editable"] = bool(
                round_.get("id") == latest_id and origin in EDITABLE_ORIGINS
            )
        return project

    @staticmethod
    def _public_round(round_: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": round_["id"],
            "seq": round_["seq"],
            "label": round_["label"],
            "note": round_.get("note", ""),
            "created_at": round_["created_at"],
            "is_demo": bool(round_.get("is_demo", False)),
            "digest": round_["digest"],
            "file_count": round_.get("file_count", 0),
            "bytes": round_.get("bytes", 0),
            "editable": bool(round_.get("editable", False)),
            "origin": round_.get("origin", "upload"),
            "edited_at": round_.get("edited_at"),
        }

    def _public_project(self, project: dict[str, Any]) -> dict[str, Any]:
        self._normalize_editable(project)
        root = project.get("root") or ""
        original_folder = project.get("original_folder") or root
        original_is_project = project.get("original_is_project")
        if original_is_project is None:
            original_is_project = bool(root) and original_folder == root
        return {
            "id": project["id"],
            "title": project["title"],
            "created_at": project["created_at"],
            "updated_at": project["updated_at"],
            "main_file": project["main_file"],
            "is_demo": bool(project.get("is_demo", False)),
            "root": root,
            "original_folder": original_folder,
            "original_is_project": bool(original_is_project),
            "archived": bool(project.get("archived", False)),
            "archived_at": project.get("archived_at"),
            "rounds": [self._public_round(r) for r in project["rounds"]],
        }

    def list_projects(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        with self._lock:
            if self.projects_dir.exists():
                for pdir in sorted(self.projects_dir.glob("p-*")):
                    if not (pdir / "project.json").is_file():
                        continue
                    try:
                        project = json.loads((pdir / "project.json").read_text(encoding="utf-8"))
                        out.append(self._public_project(project))
                        seen.add(project.get("id", ""))
                    except Exception:
                        continue
            for entry in self._read_registry()["projects"]:
                try:
                    pdir = Path(entry["root"]).expanduser().resolve() / ".texproof"
                    data = json.loads((pdir / "project.json").read_text(encoding="utf-8"))
                    pid = data.get("id")
                    if not isinstance(pid, str) or pid in seen:
                        continue
                    data.setdefault("root", entry["root"])
                    out.append(self._public_project(data))
                    seen.add(pid)
                except Exception:
                    continue
        out.sort(key=lambda p: p.get("updated_at", ""), reverse=True)
        return out

    def get_project(self, pid: str) -> dict[str, Any]:
        return self._public_project(self._read_project(pid))

    def set_project_archived(self, pid: str, archived: bool) -> dict[str, Any]:
        """Hide a finished paper from the active library without deleting it."""
        with self._lock:
            project = self._read_project(pid)
            project["archived"] = bool(archived)
            project["archived_at"] = now_iso() if archived else None
            project["updated_at"] = now_iso()
            self._write_project(project)
            return self._public_project(project)

    def snapshot_root(self, pid: str, rid: str) -> Path:
        project = self._read_project(pid)
        round_ = next((r for r in project["rounds"] if r["id"] == rid), None)
        if round_ is None:
            raise StoreError("修订版本不存在。", 404, "round_not_found")
        return self._project_dir(pid) / "rounds" / rid / "files"

    def get_round(self, pid: str, rid: str) -> tuple[dict[str, Any], dict[str, Any]]:
        project = self._read_project(pid)
        round_ = next((r for r in project["rounds"] if r["id"] == rid), None)
        if round_ is None:
            raise StoreError("修订版本不存在。", 404, "round_not_found")
        return project, round_

    def update_round_meta(self, pid: str, rid: str, *, label: str, note: str) -> dict[str, Any]:
        """Edit only a round's display label and note, never its snapshot."""
        if not isinstance(label, str) or not isinstance(note, str):
            raise StoreError("本轮标题和备注必须是文本。", 400, "invalid_round_meta")
        label = label.strip()
        note = note.strip()
        if not label:
            raise StoreError("本轮标题不能为空。", 400, "invalid_round_meta")
        if len(label) > 60 or len(note) > 300:
            raise StoreError("本轮标题最多 60 个字符，备注最多 300 个字符。", 400, "invalid_round_meta")
        with self._lock:
            project = self._read_project(pid)
            round_ = next((r for r in project["rounds"] if r["id"] == rid), None)
            if round_ is None:
                raise StoreError("修订版本不存在。", 404, "round_not_found")
            round_["label"] = label
            round_["note"] = note
            project["updated_at"] = now_iso()
            self._write_project(project)
            return self._public_project(project)

    def _write_files(self, root: Path, files: dict[str, bytes]) -> None:
        root.mkdir(parents=True, exist_ok=True)
        for raw_rel, data in files.items():
            rel = validate_rel_path(raw_rel)
            dest = root / PurePosixPath(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

    def create_project(self, title: str, files: dict[str, bytes], *, is_demo: bool = False) -> dict[str, Any]:
        if not files:
            raise StoreError("没有收到文件。请选择包含论文原稿的文件夹。")
        if len(files) > 5000:
            raise StoreError("文件数量超过 5000 个，请检查是否选择了整个磁盘或依赖目录。")
        total = sum(len(v) for v in files.values())
        if total > 200 * 1024 * 1024:
            raise StoreError("文件总大小超过 200 MB，请只选择论文项目目录。")
        with self._lock:
            pid = new_id("p")
            rid = new_id("r")
            root = self.projects_dir / pid / "rounds" / rid / "files"
            try:
                self._write_files(root, files)
                main_file = detect_main_file(root)
                doc = parse_document(read_text_file(root / PurePosixPath(main_file)))
                clean_title = (title or "").strip() or doc.title or "未命名论文"
                clean_title = clean_title[:120]
                digest = compute_snapshot_digest(root)
                ts = now_iso()
                round_ = {
                    "id": rid,
                    "seq": 0,
                    "label": "原稿",
                    "note": "审阅基准",
                    "created_at": ts,
                    "digest": digest,
                    "file_count": sum(1 for _ in iter_files(root, skip_build=False)),
                    "bytes": sum(p.stat().st_size for _, p in iter_files(root, skip_build=False)),
                    "is_demo": is_demo,
                    "editable": False,
                    "origin": "baseline",
                }
                project = {
                    "id": pid,
                    "title": clean_title,
                    "created_at": ts,
                    "updated_at": ts,
                    "main_file": main_file,
                    "is_demo": is_demo,
                    "rounds": [round_],
                }
                self._write_project(project)
                return self._public_project(project)
            except Exception:
                # remove a half-created project directory
                pdir = self.projects_dir / pid
                if pdir.exists():
                    shutil.rmtree(pdir, ignore_errors=True)
                raise

    def create_project_from_folder(
        self,
        folder: str | Path,
        *,
        original_folder: str | Path | None = None,
        title: str = "",
        is_demo: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Open a project folder, or initialize it from an original folder.

        ``folder`` is the project folder (where ``.texproof`` lives);
        ``original_folder`` is the folder holding the original manuscript.
        Leaving ``original_folder`` as ``None`` means "the project folder is
        the original folder" — a distinct, explicit choice in the UI.  The
        app only reads the original folder and never writes to its outer
        files.  If the project folder already contains a project, it is
        reopened and registered again (useful after moving a project folder).
        """
        folder_path = Path(folder).expanduser().resolve()
        if not folder_path.is_dir():
            raise StoreError("项目文件夹不存在，请检查路径。", 400, "invalid_project_folder")
        if ".texproof" in folder_path.parts:
            raise StoreError("请选择项目根文件夹，而不是其中的 .texproof 隐藏目录。", 400, "invalid_project_folder")
        original_path = folder_path if original_folder is None or str(original_folder).strip() == "" else Path(original_folder).expanduser().resolve()
        if not original_path.is_dir():
            raise StoreError("原稿文件夹不存在，请检查路径。", 400, "invalid_original_folder")
        if ".texproof" in original_path.parts:
            raise StoreError("请选择原稿所在的普通文件夹，而不是其中的 .texproof 隐藏目录。", 400, "invalid_original_folder")
        with self._lock:
            state_dir = folder_path / ".texproof"
            project_path = state_dir / "project.json"
            if project_path.is_file():
                try:
                    project = json.loads(project_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    raise StoreError("项目文件夹中的 .texproof/project.json 无法读取。", 500, "project_corrupt") from exc
                pid = project.get("id")
                if not isinstance(pid, str) or not re.fullmatch(r"p-[0-9a-f]{6,32}", pid):
                    raise StoreError("项目文件夹中的元数据缺少有效的项目 ID。", 500, "project_corrupt")
                project["root"] = str(folder_path)
                if "original_folder" not in project:
                    project["original_folder"] = str(folder_path)
                    project["original_is_project"] = True
                elif project.get("original_is_project"):
                    project["original_folder"] = str(folder_path)
                self._write_project_to(state_dir, project)
                self._register_project(
                    {
                        "id": pid,
                        "title": project.get("title") or folder_path.name,
                        "root": str(folder_path),
                        "created_at": project.get("created_at"),
                        "updated_at": project.get("updated_at"),
                        "is_demo": bool(project.get("is_demo", False)),
                    }
                )
                return self._public_project(project), False
            files = self._files_from_directory(original_path)
            if not files:
                raise StoreError("原稿文件夹里没有可用文件。请选择包含论文原稿的文件夹。", 400, "empty_original_folder")
            if len(files) > 5000:
                raise StoreError("文件数量超过 5000 个，请检查是否选择了整个磁盘或依赖目录。")
            if sum(len(v) for v in files.values()) > 200 * 1024 * 1024:
                raise StoreError("文件总大小超过 200 MB，请只选择论文项目目录。", 413, "payload_too_large")
            pid = new_id("p")
            rid = new_id("r")
            state_existed = state_dir.exists()
            root = state_dir / "rounds" / rid / "files"
            try:
                self._write_files(root, files)
                main_file = detect_main_file(root)
                doc = parse_document(read_text_file(root / PurePosixPath(main_file)))
                clean_title = (title or "").strip() or doc.title or original_path.name or "未命名论文"
                clean_title = clean_title[:120]
                digest = compute_snapshot_digest(root)
                ts = now_iso()
                round_ = {
                    "id": rid,
                    "seq": 0,
                    "label": "原稿",
                    "note": "审阅基准",
                    "created_at": ts,
                    "digest": digest,
                    "file_count": sum(1 for _ in iter_files(root, skip_build=False)),
                    "bytes": sum(p.stat().st_size for _, p in iter_files(root, skip_build=False)),
                    "is_demo": is_demo,
                    "editable": False,
                    "origin": "baseline",
                }
                project = {
                    "id": pid,
                    "title": clean_title,
                    "created_at": ts,
                    "updated_at": ts,
                    "root": str(folder_path),
                    "original_folder": str(original_path),
                    "original_is_project": original_path == folder_path,
                    "archived": False,
                    "main_file": main_file,
                    "is_demo": is_demo,
                    "rounds": [round_],
                }
                self._write_project_to(state_dir, project)
                self._register_project(
                    {
                        "id": pid,
                        "title": clean_title,
                        "root": str(folder_path),
                        "created_at": ts,
                        "updated_at": ts,
                        "is_demo": is_demo,
                    }
                )
                return self._public_project(project), True
            except Exception:
                self._unregister_project(pid)
                if state_existed:
                    shutil.rmtree(state_dir / "rounds" / rid, ignore_errors=True)
                else:
                    shutil.rmtree(state_dir, ignore_errors=True)
                raise

    def add_revision_from_folder(
        self,
        pid: str,
        folder: str | Path,
        *,
        label: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        folder_path = Path(folder).expanduser().resolve()
        if not folder_path.is_dir():
            raise StoreError("修改稿文件夹不存在，请检查路径。", 400, "invalid_revision_folder")
        return self.add_revision(pid, self._files_from_directory(folder_path), label=label, note=note)

    def add_revision(
        self,
        pid: str,
        files: dict[str, bytes],
        *,
        label: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        if not files:
            raise StoreError("没有收到修改稿文件。")
        with self._lock:
            project = self._read_project(pid)
            prev = project["rounds"][-1]
            new_rid = new_id("r")
            prev_root = self._project_dir(pid) / "rounds" / prev["id"] / "files"
            root = self._project_dir(pid) / "rounds" / new_rid / "files"
            try:
                shutil.copytree(prev_root, root)
                # Overlay uploaded files, so uploading only main.tex is enough.
                self._write_files(root, files)
                main_file = project["main_file"]
                if not (root / PurePosixPath(main_file)).is_file():
                    raise StoreError(f"修改稿缺少主文件 {main_file}。", 400, "missing_main")
                digest = compute_snapshot_digest(root)
                if digest == prev["digest"]:
                    shutil.rmtree(root.parent, ignore_errors=True)
                    raise StoreError("修改稿与上一版完全相同，没有添加新版本。", 409, "no_changes")
                ts = now_iso()
                seq = len(project["rounds"])
                round_ = {
                    "id": new_rid,
                    "seq": seq,
                    "label": (label or "").strip()[:60] or f"第 {seq} 轮修订",
                    "note": (note or "").strip()[:300],
                    "created_at": ts,
                    "digest": digest,
                    "file_count": sum(1 for _ in iter_files(root, skip_build=False)),
                    "bytes": sum(p.stat().st_size for _, p in iter_files(root, skip_build=False)),
                    "is_demo": False,
                    "editable": True,
                    "origin": "upload",
                }
                for old_round in project["rounds"]:
                    old_round["editable"] = False
                project["rounds"].append(round_)
                project["updated_at"] = ts
                self._write_project(project)
                return self._public_project(project)
            except Exception:
                if root.parent.exists() and not any(r["id"] == new_rid for r in self._read_project(pid)["rounds"]):
                    shutil.rmtree(root.parent, ignore_errors=True)
                raise

    def clone_latest_revision(self, pid: str, *, label: str = "") -> dict[str, Any]:
        """Create a new editable working copy of the latest snapshot.

        The copy may initially be identical to its parent; the previous latest
        round becomes read-only and only this new latest copy can be edited
        through the source workbench.
        """
        with self._lock:
            project = self._read_project(pid)
            prev = project["rounds"][-1]
            new_rid = new_id("r")
            prev_root = self._project_dir(pid) / "rounds" / prev["id"] / "files"
            root = self._project_dir(pid) / "rounds" / new_rid / "files"
            try:
                shutil.copytree(prev_root, root)
                digest = compute_snapshot_digest(root)
                ts = now_iso()
                seq = len(project["rounds"])
                round_ = {
                    "id": new_rid,
                    "seq": seq,
                    "label": (label or "").strip()[:60] or f"第 {seq} 轮修订",
                    "note": "网页工作副本 · 可在「修订后tex」中直接编辑",
                    "created_at": ts,
                    "digest": digest,
                    "file_count": sum(1 for _ in iter_files(root, skip_build=False)),
                    "bytes": sum(p.stat().st_size for _, p in iter_files(root, skip_build=False)),
                    "is_demo": False,
                    "editable": True,
                    "origin": "manual_copy",
                }
                for old_round in project["rounds"]:
                    old_round["editable"] = False
                project["rounds"].append(round_)
                project["updated_at"] = ts
                self._write_project(project)
                return self._public_project(project)
            except Exception:
                if root.parent.exists() and not any(r["id"] == new_rid for r in self._read_project(pid)["rounds"]):
                    shutil.rmtree(root.parent, ignore_errors=True)
                raise

    def _editable_round(self, project: dict[str, Any], rid: str) -> dict[str, Any]:
        latest = project["rounds"][-1]
        if latest["id"] != rid:
            raise StoreError("只有最新一轮可以编辑；历史版本保持只读。", 409, "round_readonly")
        if not latest.get("editable"):
            raise StoreError("这一轮是原稿基准或只读快照，不能直接改动。请先点「复制最新版继续修订」创建工作副本。", 409, "round_readonly")
        return latest

    def get_main_source(self, pid: str, rid: str) -> dict[str, Any]:
        project, round_ = self.get_round(pid, rid)
        latest = project["rounds"][-1]
        root = self._project_dir(pid) / "rounds" / rid / "files"
        text = read_text_file(root / PurePosixPath(project["main_file"]))
        return {
            "path": project["main_file"],
            "text": text,
            "editable": round_["id"] == latest["id"] and bool(round_.get("editable")),
            "round": self._public_round(round_),
            "project": self._public_project(project),
        }

    def save_main_source(self, pid: str, rid: str, text: str) -> dict[str, Any]:
        """Atomically write edited source into the latest editable round."""
        if not isinstance(text, str):
            raise StoreError("源码内容必须是文本。", 400, "invalid_source")
        data = text.encode("utf-8")
        if len(data) > 20 * 1024 * 1024:
            raise StoreError("主文件内容超过 20 MB，无法在网页编辑器中保存。", 413, "source_too_large")
        with self._lock:
            project, round_ = self.get_round(pid, rid)
            latest = self._editable_round(project, rid)
            root = self._project_dir(pid) / "rounds" / rid / "files"
            main_path = root / PurePosixPath(project["main_file"])
            main_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = main_path.with_name(f".{main_path.name}.{uuid.uuid4().hex}.tmp")
            with tmp.open("wb") as fh:
                fh.write(data)
            os.replace(tmp, main_path)
            ts = now_iso()
            latest["digest"] = compute_snapshot_digest(root)
            latest["edited_at"] = ts
            latest["bytes"] = sum(p.stat().st_size for _, p in iter_files(root, skip_build=False))
            latest["file_count"] = sum(1 for _ in iter_files(root, skip_build=False))
            project["updated_at"] = ts
            self._write_project(project)
            return {
                "ok": True,
                "round": self._public_round(latest),
                "project": self._public_project(project),
                "saved_at": ts,
            }

    # ------------------------------------------------------------------- AI
    def _read_ai_settings_raw(self) -> dict[str, Any]:
        if not self.ai_settings_path.is_file():
            return {}
        try:
            data = json.loads(self.ai_settings_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def get_ai_settings_public(self) -> dict[str, Any]:
        with self._lock:
            raw = self._read_ai_settings_raw()
        key = raw.get("api_key") if isinstance(raw.get("api_key"), str) else ""
        base_url = raw.get("base_url") if isinstance(raw.get("base_url"), str) else ""
        model = raw.get("model") if isinstance(raw.get("model"), str) else ""
        return {
            "configured": bool(base_url.strip() and model.strip() and key.strip()),
            "protocol": raw.get("protocol") if raw.get("protocol") in ("openai", "anthropic") else "openai",
            "base_url": base_url,
            "model": model,
            "reasoning_effort": raw.get("reasoning_effort") if isinstance(raw.get("reasoning_effort"), str) else "",
            "has_api_key": bool(key.strip()),
            "api_key_hint": ("…" + key[-4:]) if len(key) >= 8 else ("••••" if key else ""),
            "updated_at": raw.get("updated_at"),
        }

    def get_ai_settings_private(self) -> dict[str, Any]:
        with self._lock:
            raw = self._read_ai_settings_raw()
        return {
            "protocol": raw.get("protocol") if raw.get("protocol") in ("openai", "anthropic") else "openai",
            "base_url": raw.get("base_url") if isinstance(raw.get("base_url"), str) else "",
            "api_key": raw.get("api_key") if isinstance(raw.get("api_key"), str) else "",
            "model": raw.get("model") if isinstance(raw.get("model"), str) else "",
            "reasoning_effort": raw.get("reasoning_effort") if isinstance(raw.get("reasoning_effort"), str) else "",
        }

    def save_ai_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise StoreError("AI 设置格式无效。", 400, "invalid_ai_settings")
        base_url = data.get("base_url")
        model = data.get("model")
        effort = data.get("reasoning_effort", "")
        protocol = data.get("protocol", "openai")
        if not isinstance(base_url, str) or not isinstance(model, str) or not isinstance(effort, str):
            raise StoreError("API 地址、模型名称和思考档位必须是文本。", 400, "invalid_ai_settings")
        if protocol not in ("openai", "anthropic"):
            raise StoreError("接口协议无效。", 400, "invalid_ai_settings")
        base_url = base_url.strip().rstrip("/")
        model = model.strip()
        effort = effort.strip().lower()
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise StoreError("API 地址需要以 https:// 或 http:// 开头。", 400, "invalid_ai_settings")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise StoreError("远程 API 地址必须使用 HTTPS；只有本机地址可以使用 HTTP。", 400, "invalid_ai_settings")
        if parsed.username or parsed.password:
            raise StoreError("API 地址里不要包含用户名或密码，请填到 API Key 一栏。", 400, "invalid_ai_settings")
        if not model or len(model) > 200:
            raise StoreError("请填写模型名称（最长 200 个字符）。", 400, "invalid_ai_settings")
        if effort not in ("", "off", "low", "medium", "high", "xhigh", "max", "minimal"):
            raise StoreError("思考档位无效。", 400, "invalid_ai_settings")
        with self._lock:
            current = self._read_ai_settings_raw()
            if data.get("clear_api_key"):
                key = ""
            elif isinstance(data.get("api_key"), str) and data["api_key"].strip():
                key = data["api_key"].strip()
            else:
                key = current.get("api_key") if isinstance(current.get("api_key"), str) else ""
            if len(key) > 1000:
                raise StoreError("API Key 过长。", 400, "invalid_ai_settings")
            if "\n" in key or "\r" in key:
                raise StoreError("API Key 不能包含换行。", 400, "invalid_ai_settings")
            settings = dict(current) if isinstance(current, dict) else {}
            settings.update({
                "protocol": protocol,
                "base_url": base_url,
                "api_key": key,
                "model": model,
                "reasoning_effort": effort,
                "updated_at": now_iso(),
                "format_version": DATA_FORMAT_VERSION,
            })
            tmp = self.data_dir / f".ai-settings-{uuid.uuid4().hex}.tmp"
            tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.ai_settings_path)
        return self.get_ai_settings_public()

    def get_preferences(self) -> dict[str, Any]:
        defaults = {"auto_card_on_create": False, "card_update_interval": 1}
        with self._lock:
            if not self.preferences_path.is_file():
                return defaults
            try:
                raw = json.loads(self.preferences_path.read_text(encoding="utf-8"))
            except Exception:
                return defaults
        if not isinstance(raw, dict):
            return defaults
        interval = raw.get("card_update_interval", 1)
        if isinstance(interval, bool) or not isinstance(interval, int) or not (0 <= interval <= 100):
            interval = 1
        return {
            "auto_card_on_create": bool(raw.get("auto_card_on_create", False)),
            "card_update_interval": interval,
        }

    def save_preferences(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise StoreError("设置格式无效。", 400, "invalid_preferences")
        auto = data.get("auto_card_on_create", False)
        interval = data.get("card_update_interval", 1)
        if not isinstance(auto, bool):
            raise StoreError("自动生成论文卡片的设置必须是布尔值。", 400, "invalid_preferences")
        if isinstance(interval, bool) or not isinstance(interval, int) or not (0 <= interval <= 100):
            raise StoreError("论文卡片更新间隔必须是 0–100 的版本数（0 表示关闭）。", 400, "invalid_preferences")
        payload = {"auto_card_on_create": auto, "card_update_interval": interval}
        with self._lock:
            existing: dict[str, Any] = {}
            if self.preferences_path.is_file():
                try:
                    loaded = json.loads(self.preferences_path.read_text(encoding="utf-8"))
                except Exception:
                    loaded = None
                if isinstance(loaded, dict):
                    existing = loaded
            existing.update(payload)
            existing["format_version"] = DATA_FORMAT_VERSION
            tmp = self.data_dir / f".preferences-{uuid.uuid4().hex}.tmp"
            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.preferences_path)
        return payload

    def get_ai_card(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            path = self._project_dir(pid) / "ai_card.json"
            if not path.is_file():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            return data if isinstance(data, dict) else None

    def save_ai_card(self, pid: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise StoreError("论文背景卡格式无效。", 400, "invalid_ai_card")
        payload = dict(payload)
        payload["format_version"] = DATA_FORMAT_VERSION
        with self._lock:
            pdir = self._project_dir(pid)
            tmp = pdir / f".ai-card-{uuid.uuid4().hex}.tmp"
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, pdir / "ai_card.json")
        return payload

    def _ai_ledger_path(self, pid: str) -> Path:
        return self._project_dir(pid) / "ai_ledger.json"

    def _read_ai_ledger(self, pid: str) -> dict[str, Any]:
        path = self._ai_ledger_path(pid)
        if not path.is_file():
            return {"sessions": {}, "usage": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"sessions": {}, "usage": []}
        if not isinstance(data, dict):
            return {"sessions": {}, "usage": []}
        sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else {}
        usage = data.get("usage") if isinstance(data.get("usage"), list) else []
        merged = dict(data)
        merged["sessions"] = sessions
        merged["usage"] = usage
        return merged

    def _write_ai_ledger(self, pid: str, ledger: dict[str, Any]) -> None:
        pdir = self._project_dir(pid)
        ledger = dict(ledger)
        ledger["format_version"] = DATA_FORMAT_VERSION
        tmp = pdir / f".ai-ledger-{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._ai_ledger_path(pid))

    def get_ai_session(self, pid: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            ledger = self._read_ai_ledger(pid)
            record = ledger["sessions"].get(key)
            return record if isinstance(record, dict) else None

    def save_ai_session(self, pid: str, key: str, record: dict[str, Any]) -> None:
        if not isinstance(record, dict):
            raise StoreError("AI 会话格式无效。", 400, "invalid_ai_session")
        with self._lock:
            ledger = self._read_ai_ledger(pid)
            ledger["sessions"][key] = record
            self._write_ai_ledger(pid, ledger)

    def append_ai_usage(self, pid: str, entries: Iterable[dict[str, Any]]) -> None:
        rows = [dict(x) for x in entries if isinstance(x, dict)]
        if not rows:
            return
        with self._lock:
            ledger = self._read_ai_ledger(pid)
            ledger["usage"].extend(rows)
            self._write_ai_ledger(pid, ledger)

    def get_ai_usage(self, pid: str) -> list[dict[str, Any]]:
        with self._lock:
            ledger = self._read_ai_ledger(pid)
            return [row for row in ledger["usage"] if isinstance(row, dict)]

    def get_main_source_normalized(self, pid: str, rid: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        with self._lock:
            project, round_ = self.get_round(pid, rid)
            root = self._project_dir(pid) / "rounds" / rid / "files"
            text = read_text_file(root / PurePosixPath(project["main_file"]))
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text, project, round_

    def delete_latest_working_copy(self, pid: str, rid: str) -> dict[str, Any]:
        """Delete the latest editable round (upload or manual working copy).

        Manually uploaded revisions can be edited after upload, so they also
        need a "discard this pass" action.  Only the latest non-baseline round
        can be deleted; earlier snapshots and the original baseline are never
        deletable here, and the previous editable round becomes latest.
        """
        with self._lock:
            project = self._read_project(pid)
            if not project.get("rounds"):
                raise StoreError("项目没有可删除的版本。", 404, "round_not_found")
            latest = project["rounds"][-1]
            if latest["id"] != rid:
                raise StoreError("只能删除项目的最新一轮；更早的历史版本不可删除。", 409, "round_not_latest")
            if latest.get("origin") not in EDITABLE_ORIGINS or len(project["rounds"]) <= 1:
                raise StoreError("只能删除最新一轮的上传修订或网页工作副本；原稿基准不能删除。", 409, "round_not_deletable")
            project["rounds"].pop()
            if project["rounds"]:
                previous = project["rounds"][-1]
                previous["editable"] = previous.get("origin", "upload") in EDITABLE_ORIGINS
            project["updated_at"] = now_iso()
            self._write_project(project)
            card_path = self._project_dir(pid) / "ai_card.json"
            try:
                if card_path.is_file():
                    card_payload = json.loads(card_path.read_text(encoding="utf-8"))
                    if card_payload.get("generated_from_round") == rid:
                        card_path.unlink()
            except Exception:
                pass
            pdir = self._project_dir(pid).resolve()
            target = (pdir / "rounds" / rid).resolve()
            if target == pdir / "rounds" / rid and target.exists():
                shutil.rmtree(target)
            return self._public_project(project)

    def apply_main_patch(
        self,
        pid: str,
        rid: str,
        start: int,
        end: int,
        expected_text: str,
        replacement: str,
        *,
        base_digest: str | None = None,
    ) -> dict[str, Any]:
        """Replace one exact source range in the latest round.

        The latest uploaded revision or manual working copy is editable
        directly.  If the latest round is still a read-only original baseline,
        a new editable working copy is created atomically before applying the
        patch.  Older history can never be patched.  The base digest and the
        expected text at the range both have to match, preventing stale
        suggestions from landing in a different version of the manuscript.
        """
        if not isinstance(replacement, str):
            raise StoreError("替换内容必须是文本。", 400, "invalid_patch")
        if not isinstance(expected_text, str):
            raise StoreError("缺少选区原文。", 400, "invalid_patch")
        if isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int) or not isinstance(end, int):
            raise StoreError("选区坐标无效。", 400, "invalid_patch")
        if len(replacement.encode("utf-8")) > 2 * 1024 * 1024:
            raise StoreError("替换内容过大。", 413, "patch_too_large")
        with self._lock:
            project, round_ = self.get_round(pid, rid)
            latest = project["rounds"][-1]
            if latest["id"] != rid:
                raise StoreError("只有项目的最新一轮可以使用 AI 修改。请先回到最新版本。", 409, "round_not_latest")
            if base_digest is not None and base_digest != latest["digest"]:
                raise StoreError("这一版内容已经变化，请重新选择要修改的位置。", 409, "source_changed")
            created_copy = False
            if not latest.get("editable"):
                self.clone_latest_revision(pid)
                project, round_ = self.get_round(pid, rid)
                project = self._read_project(pid)
                latest = project["rounds"][-1]
                rid = latest["id"]
                round_ = latest
                created_copy = True
            root = self._project_dir(pid) / "rounds" / rid / "files"
            main_path = root / PurePosixPath(project["main_file"])
            original = read_text_file(main_path).replace("\r\n", "\n").replace("\r", "\n")
            if start < 0 or end <= start or end > len(original):
                raise StoreError("修改范围超出了当前 main.tex 的长度。", 400, "invalid_patch")
            actual = original[start:end]
            if actual != expected_text:
                raise StoreError("要修改的原文已经发生变化，请重新选择。", 409, "source_changed")
            if "\x00" in replacement:
                raise StoreError("替换内容包含无效字符。", 400, "invalid_patch")
            updated = original[:start] + replacement + original[end:]
            encoded = updated.encode("utf-8")
            if len(encoded) > 20 * 1024 * 1024:
                raise StoreError("修改后的主文件超过 20 MB。", 413, "source_too_large")
            main_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = main_path.with_name(f".{main_path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(encoded)
            os.replace(tmp, main_path)
            ts = now_iso()
            latest["digest"] = compute_snapshot_digest(root)
            latest["edited_at"] = ts
            latest["bytes"] = sum(p.stat().st_size for _, p in iter_files(root, skip_build=False))
            latest["file_count"] = sum(1 for _ in iter_files(root, skip_build=False))
            project["updated_at"] = ts
            self._write_project(project)
            return {
                "ok": True,
                "created_copy": created_copy,
                "round": self._public_round(latest),
                "project": self._public_project(project),
                "saved_at": ts,
                "applied": {"start": start, "end": end, "replacement": replacement},
            }

    def create_project_with_revision(
        self,
        title: str,
        original_files: dict[str, bytes],
        revised_files: dict[str, bytes],
        *,
        label: str = "",
        note: str = "",
        is_demo: bool = False,
    ) -> dict[str, Any]:
        """Create a project from an original + revised pair as one operation.

        If the second snapshot cannot be created (for example it is identical
        to the original), remove the half-created project so the library does
        not keep an orphaned baseline.
        """
        project = self.create_project(title, original_files, is_demo=is_demo)
        try:
            return self.add_revision(project["id"], revised_files, label=label, note=note)
        except Exception:
            shutil.rmtree(self._project_dir(project["id"]), ignore_errors=True)
            raise

    # ------------------------------------------------------------ snapshots
    def file_manifest(self, pid: str, rid: str) -> dict[str, str]:
        root = self.snapshot_root(pid, rid)
        return {rel: sha256_bytes(path.read_bytes()) for rel, path in iter_files(root, skip_build=False)}

    def changed_assets(self, pid: str, old_rid: str, new_rid: str) -> list[dict[str, Any]]:
        if old_rid == new_rid:
            return []
        project = self._read_project(pid)
        main_file = project["main_file"]
        a = self.file_manifest(pid, old_rid)
        b = self.file_manifest(pid, new_rid)
        out: list[dict[str, Any]] = []
        for rel in sorted(set(a) | set(b)):
            if rel == main_file or a.get(rel) == b.get(rel):
                continue
            root_new = self.snapshot_root(pid, new_rid)
            root_old = self.snapshot_root(pid, old_rid)
            size_new = (root_new / PurePosixPath(rel)).stat().st_size if (root_new / PurePosixPath(rel)).is_file() else 0
            size_old = (root_old / PurePosixPath(rel)).stat().st_size if (root_old / PurePosixPath(rel)).is_file() else 0
            status = "added" if rel not in a else ("removed" if rel not in b else "modified")
            out.append(
                {
                    "path": rel,
                    "status": status,
                    "size_before": size_old,
                    "size_after": size_new,
                    "is_image": PurePosixPath(rel).suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".eps"},
                    "is_tex": PurePosixPath(rel).suffix.lower() == ".tex",
                }
            )
        return out

    # -------------------------------------------------------------- analysis
    def get_analysis(self, pid: str, round_: dict[str, Any]) -> Document:
        key = f"{pid}:{round_['digest']}"
        with self._lock:
            cached = self._analysis_cache.get(key)
            if cached is not None:
                self._analysis_cache.move_to_end(key)
                return cached
        project = self._read_project(pid)
        root = self._project_dir(pid) / "rounds" / round_["id"] / "files"
        text = read_text_file(root / PurePosixPath(project["main_file"]))
        doc = parse_document(text)
        with self._lock:
            self._analysis_cache[key] = doc
            while len(self._analysis_cache) > 24:
                self._analysis_cache.popitem(last=False)
        return doc

    def resolve_snapshot_file(self, pid: str, rid: str, rel: str) -> Path | None:
        root = self.snapshot_root(pid, rid).resolve()
        try:
            cleaned = validate_rel_path(rel)
            candidate = (root / PurePosixPath(cleaned)).resolve()
            candidate.relative_to(root)
        except (ValueError, StoreError):
            return None
        return candidate if candidate.is_file() else None

    def resolve_image(self, pid: str, rid: str, image: str) -> tuple[str, Path] | None:
        """Resolve an \\includegraphics path, trying common extensions."""
        if not image:
            return None
        root = self.snapshot_root(pid, rid).resolve()
        raw = image.replace("\\", "/")
        candidates = [raw]
        if not PurePosixPath(raw).suffix:
            candidates.extend(raw + ext for ext in (".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg"))
        for cand in candidates:
            try:
                rel = validate_rel_path(cand)
                path = (root / PurePosixPath(rel)).resolve()
                path.relative_to(root)
            except (ValueError, StoreError):
                continue
            if path.is_file():
                return rel, path
        return None

    def snapshot_zip(self, pid: str, rid: str) -> Path:
        """Create (or reuse) a zip of a snapshot; used by the export menu."""
        project, round_ = self.get_round(pid, rid)
        out_dir = self.cache_dir / "exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_title = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", project["title"]).strip("_")[:42] or "paper"
        suffix = round_["digest"][:8]
        dest = out_dir / f"{safe_title}_{round_['label'].replace(' ', '_')}_{suffix}.zip"
        if dest.is_file():
            return dest
        root = self.snapshot_root(pid, rid)
        import zipfile

        tmp = dest.with_suffix(".tmp.zip")
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, path in iter_files(root, skip_build=False):
                zf.write(path, arcname=rel)
        os.replace(tmp, dest)
        return dest
