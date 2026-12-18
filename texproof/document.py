"""LaTeX source understanding for review rendering.

This module deliberately has no heavyweight LaTeX parser dependency.  It
understands the block structure that matters to a human reviewer (sections,
paragraphs, captions, figures, tables, display equations and so on), keeps
complete source ranges for source-level inspection, and tokenises prose while
keeping math, citations and references atomic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Iterable

_HEADING_RE = re.compile(
    r"^\s*\\(section|subsection|subsubsection|paragraph)(\*?)\s*(?:\[[^\]]*\]\s*)?\{"
)
_ENV_BEGIN_RE = re.compile(r"^\s*\\begin\s*\{([^{}]+)\}")
_CITE_RE = re.compile(r"\\cite[a-zA-Z]*\*?(?:\s*\[[^\]]*\])*\s*\{([^{}]*)\}")
_REF_COMMANDS = {
    "ref",
    "eqref",
    "pageref",
    "autoref",
    "nameref",
    "cref",
    "Cref",
    "vref",
}
_CITE_COMMANDS = {"cite", "citep", "citet", "citealp", "citealt", "citeauthor", "citeyear", "Citep", "Citet"}
_FORMAT_COMMANDS = {
    "textbf",
    "textit",
    "textsl",
    "textsc",
    "textsf",
    "textrm",
    "texttt",
    "textnormal",
    "textup",
    "emph",
    "underline",
    "uline",
    "mbox",
    "hbox",
    "text",
    "mathbf",
    "mathrm",
    "mathit",
    "mathsf",
    "mathtt",
    "mathcal",
    "mathbb",
    "boldsymbol",
    "operatorname",
}
_LAYOUT_COMMANDS = {
    "maketitle",
    "vfill",
    "vspace",
    "hspace",
    "newpage",
    "clearpage",
    "cleardoublepage",
    "pagebreak",
    "FloatBarrier",
    "balance",
    "centering",
    "small",
    "footnotesize",
    "scriptsize",
    "tiny",
    "normalsize",
    "large",
    "Large",
    "LARGE",
    "huge",
    "Huge",
    "noindent",
    "indent",
}
_MATH_ENVS = {"equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*", "displaymath", "math"}
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


@dataclass
class Block:
    index: int
    kind: str
    line: int
    end_line: int
    raw: str
    source: str
    canonical: str
    core: str
    tokens: list[dict[str, Any]] = field(default_factory=list)
    caption: str | None = None
    caption_tokens: list[dict[str, Any]] = field(default_factory=list)
    caption_canonical: str = ""
    label: str | None = None
    env: str | None = None
    image: str | None = None
    level: int | None = None
    starred: bool = False
    number: str | None = None
    env_number: str | None = None
    section: str = "Front matter"
    title: str | None = None
    inner: str | None = None
    formula: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    raw_start: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "line": self.line,
            "end_line": self.end_line,
            "raw": self.raw,
            "tokens": self.tokens,
            "caption": self.caption,
            "caption_tokens": self.caption_tokens,
            "label": self.label,
            "env": self.env,
            "image": self.image,
            "level": self.level,
            "number": self.number,
            "env_number": self.env_number,
            "section": self.section,
            "title": self.title,
            "formula": self.formula,
            "items": self.items,
            "canonical": self.canonical,
            "core": self.core,
            "raw_start": self.raw_start,
        }


@dataclass
class Document:
    blocks: list[Block]
    macros: dict[str, str]
    citations: dict[str, int]
    labels: dict[str, dict[str, str]]
    title: str | None
    begin_line: int | None
    end_line: int | None
    macro_defs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_cache(self) -> dict[str, Any]:
        return {
            "blocks": [b.to_dict() for b in self.blocks],
            "macros": self.macros,
            "macro_defs": self.macro_defs,
            "citations": self.citations,
            "labels": self.labels,
            "title": self.title,
            "begin_line": self.begin_line,
            "end_line": self.end_line,
        }

    @classmethod
    def from_cache(cls, data: dict[str, Any]) -> "Document":
        blocks = []
        for raw in data["blocks"]:
            b = Block(**{k: raw.get(k) for k in Block.__dataclass_fields__ if k != "index"} | {"index": raw["index"]})
            blocks.append(b)
        return cls(
            blocks=blocks,
            macros=data["macros"],
            macro_defs=data.get("macro_defs", {}),
            citations=data["citations"],
            labels=data["labels"],
            title=data["title"],
            begin_line=data["begin_line"],
            end_line=data["end_line"],
        )


def strip_comments_line(line: str) -> str:
    """Return the part of one TeX line before an unescaped percent sign."""
    for i, ch in enumerate(line):
        if ch != "%":
            continue
        backslashes = 0
        j = i - 1
        while j >= 0 and line[j] == "\\":
            backslashes += 1
            j -= 1
        if backslashes % 2 == 0:
            return line[:i]
    return line


def strip_comments(text: str) -> str:
    return "\n".join(strip_comments_line(line) for line in text.splitlines())


def mask_comments(text: str) -> str:
    """Replace comment characters by spaces while preserving every offset."""
    out: list[str] = []
    for line in text.split("\n"):
        kept = strip_comments_line(line)
        out.append(kept + (" " * (len(line) - len(kept))))
    return "\n".join(out)


def _brace_arg_span(text: str, pattern: str, start: int = 0) -> tuple[int, int] | None:
    """Return the content span of a command's braced argument in masked text."""
    m = re.search(pattern, text[start:])
    if not m:
        return None
    op = start + m.end() - 1
    if op >= len(text) or text[op] != "{":
        return None
    close = _matching_brace(text, op)
    return (op + 1, close) if close >= 0 else None


def norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _matching_brace(text: str, open_index: int) -> int:
    depth = 0
    i = open_index
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _extract_braced_after(text: str, start: int, *, optional: bool = False) -> tuple[str, int] | None:
    """Extract an optionally optional-argument followed by a braced argument."""
    i = start
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    if i < n and text[i] == "*":
        i += 1
    while i < n and text[i].isspace():
        i += 1
    if optional and i < n and text[i] == "[":
        j = text.find("]", i + 1)
        if j >= 0:
            i = j + 1
            while i < n and text[i].isspace():
                i += 1
    if i >= n or text[i] != "{":
        return None
    close = _matching_brace(text, i)
    if close < 0:
        return None
    return text[i + 1 : close], close + 1


def _extract_caption(raw: str) -> str | None:
    m = re.search(r"\\caption\s*(?:\[[^\]]*\]\s*)?\{", raw)
    if not m:
        return None
    got = _extract_braced_after(raw, m.end() - 1)
    return got[0] if got else None


def _extract_label(raw: str) -> str | None:
    m = re.search(r"\\label\s*\{([^{}]+)\}", raw)
    return m.group(1).strip() if m else None


def _extract_image(raw: str) -> str | None:
    m = re.search(r"\\includegraphics\s*(?:\[[^\]]*\]\s*)?\{", raw)
    if not m:
        return None
    got = _extract_braced_after(raw, m.end() - 1)
    return got[0].strip() if got else None


def _env_spans(raw: str, env: str) -> tuple[int, int] | None:
    """Return the inner span of the outermost environment in *raw*."""
    pat = re.compile(r"\\(begin|end)\s*\{" + re.escape(env) + r"\}")
    depth = 0
    start = None
    end = None
    for m in pat.finditer(raw):
        if m.group(1) == "begin":
            depth += 1
            if depth == 1:
                start = m.end()
        else:
            if depth == 1:
                end = m.start()
            depth -= 1
    if start is None or end is None:
        return None
    return start, end


def _find_env_end(lines: list[str], start: int, end_limit: int, env: str) -> int:
    pat = re.compile(r"\\(begin|end)\s*\{" + re.escape(env) + r"\}")
    depth = 0
    for k in range(start, end_limit):
        clean = strip_comments_line(lines[k])
        for m in pat.finditer(clean):
            if m.group(1) == "begin":
                depth += 1
            else:
                depth -= 1
                if depth <= 0:
                    return k
    return min(start, end_limit - 1)


def _line_count_consumed(text: str, end_offset: int) -> int:
    return text[:end_offset].count("\n") + 1


def _extract_first_arg(raw: str) -> str | None:
    """Extract the first braced argument of the leading command in *raw*."""
    m = re.match(r"\s*\\[A-Za-z@]+\*?\s*(?:\[[^\]]*\]\s*)?\{", raw)
    if not m:
        return None
    close = _matching_brace(raw, m.end() - 1)
    return raw[m.end() : close] if close >= 0 else None


def _plain_tex(text: str, macros: dict[str, str] | None = None) -> str:
    """A light plain-text rendering used for headings, outlines and tooltips."""
    macros = macros or {}

    def repl_macro(m: re.Match[str]) -> str:
        name = m.group(1)
        return macros.get(name, "")

    s = re.sub(r"\\([A-Za-z@]+)\s*\{\}", repl_macro, text)
    s = re.sub(r"\\([A-Za-z@]+)", repl_macro, s)
    s = re.sub(r"\$([^$]*)\$", lambda m: m.group(1), s)
    s = re.sub(r"\\([%&_#{}])", r"\1", s)
    s = re.sub(r"\\[,;:! ]", " ", s)
    s = s.replace("~", " ")
    s = re.sub(r"[{}]", "", s)
    return norm_ws(s)


def _parse_list_items(inner: str, *, base_offset: int | None = None) -> list[dict[str, Any]]:
    """Split the contents of an itemize/enumerate environment into items."""
    markers = list(re.finditer(r"\\item\b(?:\s*\[[^\]]*\])?", inner))
    items: list[dict[str, Any]] = []
    for n, m in enumerate(markers):
        end = markers[n + 1].start() if n + 1 < len(markers) else len(inner)
        raw_chunk = inner[m.end() : end]
        chunk = raw_chunk.strip()
        if not chunk:
            continue
        leading = len(raw_chunk) - len(raw_chunk.lstrip())
        token_offset = (base_offset + m.end() + leading) if base_offset is not None else None
        items.append({"raw": chunk, "tokens": tokenize_tex(chunk, offset=token_offset)})
    return items


def _extract_macros(preamble: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Collect simple newcommand definitions for text and KaTeX.

    Zero-argument macros are also used by the readable text renderer.  Macros
    with arguments (for example ``\\newcommand{\\vect}[1]{\\boldsymbol{#1}}``)
    are returned in ``macro_defs`` so they can be installed in KaTeX; this
    keeps math-heavy papers from losing every formula that uses a local macro.
    """
    clean = strip_comments(preamble)
    macros: dict[str, str] = {}
    defs: dict[str, dict[str, Any]] = {}
    pat = re.compile(
        r"\\(?:newcommand|renewcommand|providecommand)\*?\s*"
        r"(?:\{\s*\\([A-Za-z@]+)\s*\}|\\([A-Za-z@]+))\s*"
        r"(?:\[(\d+)\])?\s*(\[[^\]]*\])?\s*\{"
    )
    for m in pat.finditer(clean):
        name = m.group(1) or m.group(2)
        arity = int(m.group(3) or 0)
        has_default = bool(m.group(4))
        close = _matching_brace(clean, m.end() - 1)
        if close < 0:
            continue
        body = clean[m.end() : close].strip()
        if has_default or arity > 9:
            continue  # optional-argument macros are left to TeX packages
        defs[name] = {"arity": arity, "body": body}
        if arity == 0:
            macros[name] = body
    # \DeclareMathOperator{\argmax}{arg\,max} is common in papers.
    op_pat = re.compile(r"\\DeclareMathOperator\*?\s*\{\\([A-Za-z@]+)\}\s*\{")
    for m in op_pat.finditer(clean):
        close = _matching_brace(clean, m.end() - 1)
        if close < 0:
            continue
        name = m.group(1)
        body = clean[m.end() : close].strip()
        defs[name] = {"arity": 0, "body": "\\operatorname{" + body + "}"}
    return macros, defs


def _extract_citations(text: str) -> dict[str, int]:
    citations: dict[str, int] = {}
    clean = strip_comments(text)
    for m in _CITE_RE.finditer(clean):
        for key in m.group(1).split(","):
            key = key.strip()
            if key and key not in citations:
                citations[key] = len(citations) + 1
    return citations


def tokenize_tex(body: str, *, offset: int | None = None) -> list[dict[str, Any]]:
    """Tokenise readable LaTeX into diffable units.

    Math, citations, references and general commands are atomic so a diff can
    never split ``\\cite{...}`` or ``$...$`` in the middle.  Plain prose is split
    into words and punctuation; whitespace is collapsed to one canonical space.
    """
    tokens: list[dict[str, Any]] = []
    s = body
    i = 0
    n = len(s)

    def push(k: str, v: str, start: int, end: int, **extra: Any) -> None:
        tok: dict[str, Any] = {"k": k, "v": v}
        tok.update(extra)
        if offset is not None:
            tok["s"] = offset + start
            tok["e"] = offset + end
        tokens.append(tok)

    while i < n:
        start_i = i
        ch = s[i]
        if ch.isspace():
            while i < n and s[i].isspace():
                i += 1
            if tokens and i < n:
                push("s", " ", start_i, i)
            continue
        if ch == "$":
            delim = "$$" if s.startswith("$$", i) else "$"
            j = i + len(delim)
            close = -1
            while j < n:
                if s[j] == "\\":
                    j += 2
                    continue
                if s.startswith(delim, j):
                    close = j
                    break
                j += 1
            if close >= 0:
                push("m", s[i + len(delim) : close], start_i, close + len(delim))
                i = close + len(delim)
                continue
            push("p", ch, start_i, i + 1)
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n and s[i + 1] in "([":
                opener = s[i + 1]
                closer = "\\)" if opener == "(" else "\\]"
                close = s.find(closer, i + 2)
                if close >= 0:
                    push("m", s[i + 2 : close], start_i, close + 2)
                    i = close + 2
                    continue
            if i + 1 < n and (s[i + 1].isalpha() or s[i + 1] == "@"):
                j = i + 1
                while j < n and (s[j].isalpha() or s[j] == "@"):
                    j += 1
                name = s[i + 1 : j]
                if j < n and s[j] == "*":
                    j += 1
                    starred = True
                else:
                    starred = False
                base = name
                # absorb optional arguments and braced arguments
                k = j
                args: list[tuple[str, int, int]] = []
                while True:
                    p = k
                    while p < n and s[p].isspace():
                        p += 1
                    if p < n and s[p] == "[":
                        close = s.find("]", p + 1)
                        if close >= 0:
                            args.append(("opt", p, close + 1))
                            k = close + 1
                            continue
                    if p < n and s[p] == "{":
                        close = _matching_brace(s, p)
                        if close >= 0:
                            args.append(("arg", p, close + 1))
                            k = close + 1
                            continue
                    break
                raw = s[i:k]
                if base in _CITE_COMMANDS and args:
                    braced = next((a for a in reversed(args) if a[0] == "arg"), None)
                    if braced:
                        push("cite", s[braced[1] + 1 : braced[2] - 1], start_i, k)
                        i = k
                        continue
                if base in _REF_COMMANDS and args:
                    braced = next((a for a in reversed(args) if a[0] == "arg"), None)
                    if braced:
                        push("ref", s[braced[1] + 1 : braced[2] - 1].strip(), start_i, k, c=base)
                        i = k
                        continue
                push("cmd", raw, start_i, k)
                i = k
                continue
            # single-character command or control space
            if i + 1 < n:
                esc = s[i + 1]
                if esc in "%&_#{}":
                    push("p", esc, start_i, i + 2)
                elif esc.isspace():
                    if tokens and i + 2 < n:
                        push("s", " ", start_i, i + 2)
                elif esc in ",;:!":
                    pass  # spacing command: not semantically relevant
                elif esc == "\\":
                    push("cmd", "\\\\", start_i, i + 2)
                else:
                    push("cmd", s[i : i + 2], start_i, i + 2)
                i += 2
                continue
            push("p", ch, start_i, i + 1)
            i += 1
            continue
        if ch == "~":
            if tokens and i + 1 < n:
                push("s", " ", start_i, i + 1)
            i += 1
            continue
        if _CJK_RE.match(ch):
            push("w", ch, start_i, i + 1)
            i += 1
            continue
        if ch.isalnum():
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in "'’-"):
                j += 1
            push("w", s[i:j], start_i, j)
            i = j
            continue
        # punctuation: consume TeX dash ligatures as one unit
        if s.startswith("---", i):
            push("p", "—", start_i, i + 3)
            i += 3
        elif s.startswith("--", i):
            push("p", "–", start_i, i + 2)
            i += 2
        elif s[i] in "{}":
            i += 1  # grouping braces are not printed in the paper
        else:
            push("p", ch, start_i, i + 1)
            i += 1
    return tokens


def tokens_to_plain(tokens: Iterable[dict[str, str]]) -> str:
    out: list[str] = []
    for t in tokens:
        k, v = t["k"], t["v"]
        if k == "s":
            out.append(" ")
        elif k == "m":
            out.append("[" + v + "]")
        elif k == "cite":
            out.append("[引用]")
        elif k == "ref":
            out.append("[交叉引用]")
        elif k == "cmd":
            out.append(" " if v.startswith("\\ ") else v)
        else:
            out.append(v)
    return norm_ws("".join(out))


def tokens_equal(a: list[dict[str, str]], b: list[dict[str, str]]) -> bool:
    if len(a) != len(b):
        return False
    return all(ta["k"] == tb["k"] and norm_ws(ta["v"]) == norm_ws(tb["v"]) for ta, tb in zip(a, b))


def _build_block(
    *,
    index: int,
    kind: str,
    line: int,
    end_line: int,
    raw: str,
    source: str,
    tokens: list[dict[str, Any]] | None = None,
    inner: str | None = None,
    caption: str | None = None,
    caption_tokens: list[dict[str, Any]] | None = None,
    canonical_extra: str = "",
    core_override: str | None = None,
    level: int | None = None,
    starred: bool = False,
    title: str | None = None,
    env: str | None = None,
    formula: str | None = None,
    items: list[dict[str, Any]] | None = None,
    raw_start: int | None = None,
) -> Block:
    canonical = norm_ws(source) + (("\n" + canonical_extra) if canonical_extra else "")
    if core_override is not None:
        core = core_override
    elif caption is not None:
        core = norm_ws(strip_comments(caption))
    elif tokens is not None:
        core = norm_ws("".join(t["v"] for t in tokens if t["k"] not in ("cmd",)))
    else:
        core = norm_ws(source)
    return Block(
        index=index,
        kind=kind,
        line=line,
        end_line=end_line,
        raw=raw,
        source=source,
        canonical=canonical,
        core=core,
        tokens=tokens or [],
        caption=caption,
        caption_tokens=caption_tokens or [],
        caption_canonical=norm_ws(caption) if caption is not None else "",
        level=level,
        starred=starred,
        title=title,
        env=env,
        inner=inner,
        formula=formula,
        items=items or [],
        raw_start=raw_start,
    )


def parse_document(text: str) -> Document:
    """Parse one main ``.tex`` file into ordered semantic blocks."""
    # Normalise line endings only; all source shown to the user stays intact.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    line_starts: list[int] = []
    _pos = 0
    for _line in lines:
        line_starts.append(_pos)
        _pos += len(_line) + 1
    begin_idx = next((i for i, l in enumerate(lines) if _ENV_BEGIN_RE.match(strip_comments_line(l)) and _ENV_BEGIN_RE.match(strip_comments_line(l)).group(1) == "document"), None)
    end_idx = None
    if begin_idx is not None:
        for i in range(len(lines) - 1, begin_idx, -1):
            if re.search(r"\\end\s*\{document\}", strip_comments_line(lines[i])):
                end_idx = i
                break
    else:
        end_idx = len(lines)
    preamble_lines = lines[: begin_idx if begin_idx is not None else 0]
    preamble_raw = "\n".join(preamble_lines).rstrip("\n")
    macros, macro_defs = _extract_macros(preamble_raw)

    blocks: list[Block] = []
    if preamble_raw.strip():
        src = strip_comments(preamble_raw)
        blocks.append(
            _build_block(
                index=0,
                kind="preamble",
                line=1,
                end_line=len(preamble_lines),
                raw=preamble_raw,
                source=src,
                core_override=norm_ws(src),
                raw_start=0,
            )
        )

    body_start = (begin_idx + 1) if begin_idx is not None else 0
    body_limit = end_idx if end_idx is not None else len(lines)

    i = body_start

    def next_index() -> int:
        return len(blocks)

    while i < body_limit:
        original_line = lines[i]
        clean_line = strip_comments_line(original_line)
        stripped = clean_line.strip()
        if not stripped:
            i += 1
            continue

        # Environment at the top level.
        m_env = _ENV_BEGIN_RE.match(clean_line)
        if m_env:
            env = m_env.group(1).strip()
            end_i = _find_env_end(lines, i, body_limit, env)
            raw = "\n".join(lines[i : end_i + 1])
            raw_start = line_starts[i]
            masked = mask_comments(raw)
            source = strip_comments(raw).strip()
            label = _extract_label(source)
            caption = _extract_caption(source)
            image = _extract_image(source)
            if env in ("figure", "figure*"):
                kind = "figure"
            elif env in ("table", "table*"):
                kind = "table"
            elif env == "abstract":
                kind = "abstract"
            elif env == "IEEEkeywords":
                kind = "keywords"
            elif env in _MATH_ENVS:
                kind = "equation"
            elif env in ("itemize", "enumerate"):
                kind = "list"
            elif env in ("algorithm", "algorithmic", "algorithm*"):
                kind = "algorithm"
            else:
                kind = "environment"
            span = _env_spans(source, env)
            inner = source[span[0] : span[1]].strip() if span else source
            masked_span = _env_spans(masked, env)
            formula = None
            if kind == "equation":
                # Keep labels in source, show the mathematical content separately.
                formula = re.sub(r"\\label\s*\{[^{}]*\}", "", inner).strip()
                formula = re.sub(r"\\nonumber\b", "", formula).strip()
            if kind in ("abstract", "keywords"):
                tokens = tokenize_tex(masked[masked_span[0] : masked_span[1]], offset=raw_start + masked_span[0]) if masked_span else []
            elif kind in ("equation", "figure", "table", "list", "algorithm", "environment"):
                tokens = []
            else:
                tokens = tokenize_tex(inner)
            caption_span = _brace_arg_span(masked, r"\\caption\s*(?:\[[^\]]*\]\s*)?\{") if caption is not None else None
            caption_tokens = (
                tokenize_tex(masked[caption_span[0] : caption_span[1]], offset=raw_start + caption_span[0])
                if caption_span
                else []
            )
            b = _build_block(
                index=next_index(),
                kind=kind,
                line=i + 1,
                end_line=end_i + 1,
                raw=raw,
                source=source,
                tokens=tokens,
                inner=inner,
                caption=caption,
                caption_tokens=caption_tokens,
                env=env,
                formula=formula,
                items=_parse_list_items(
                    masked[masked_span[0] : masked_span[1]],
                    base_offset=raw_start + masked_span[0],
                )
                if kind == "list" and masked_span
                else None,
                core_override=(norm_ws(caption) if caption is not None else (norm_ws(formula) if formula is not None else norm_ws(inner))),
                raw_start=raw_start,
            )
            b.label = label
            b.image = image
            blocks.append(b)
            i = end_i + 1
            continue

        # Sectioning command (may span lines).
        m_head = _HEADING_RE.match(clean_line)
        if m_head:
            level_map = {"section": 1, "subsection": 2, "subsubsection": 3, "paragraph": 4}
            level = level_map[m_head.group(1)]
            starred = bool(m_head.group(2))
            joined = "\n".join(strip_comments_line(x) for x in lines[i : min(body_limit, i + 30)])
            brace_open = m_head.end() - 1
            close = _matching_brace(joined, brace_open)
            if close < 0:
                close = len(joined) - 1
            title = joined[brace_open + 1 : close]
            consumed = _line_count_consumed(joined, close)
            consumed = max(1, min(consumed, body_limit - i))
            raw_parts = lines[i : i + consumed]
            trailing = joined[close + 1 :].split("\n", 1)[0]
            # A label on the heading line, or on immediately following lines.
            label = _extract_label(trailing)
            k = i + consumed
            while k < body_limit:
                cl = strip_comments_line(lines[k]).strip()
                if not cl:
                    break
                lm = re.fullmatch(r"\\label\s*\{([^{}]+)\}\s*", cl)
                if lm:
                    if label is None:
                        label = lm.group(1).strip()
                    raw_parts.append(lines[k])
                    k += 1
                    continue
                break
            raw = "\n".join(raw_parts)
            raw = "\n".join(raw_parts)
            raw_start = line_starts[i]
            masked = mask_comments(raw)
            heading_arg_span = _brace_arg_span(masked, r"\\" + re.escape(m_head.group(1)) + r"\*?\s*\{")
            b = _build_block(
                index=next_index(),
                kind="heading",
                line=i + 1,
                end_line=k,
                raw=raw,
                source=norm_ws(strip_comments(raw)),
                tokens=(
                    tokenize_tex(masked[heading_arg_span[0] : heading_arg_span[1]], offset=raw_start + heading_arg_span[0])
                    if heading_arg_span
                    else tokenize_tex(title)
                ),
                level=level,
                starred=starred,
                title=title,
                core_override=norm_ws(title),
                raw_start=raw_start,
            )
            b.label = label
            blocks.append(b)
            # A heading on its own line is followed by an ordinary paragraph,
            # not by "remainder" text.  Skipping the immediate next line here
            # used to drop the first paragraph of a section when it had no
            # blank line after the heading.
            if not re.sub(r"\\label\s*\{[^{}]+\}", "", trailing).strip():
                i = k
                continue
            # If the heading line carries body text after the title, preserve it.
            rem_parts = [trailing]
            rk = i + consumed
            while rk < body_limit:
                cl = strip_comments_line(lines[rk])
                if not cl.strip():
                    break
                if _ENV_BEGIN_RE.match(cl) or _HEADING_RE.match(cl):
                    break
                if rk == k:  # skip lines consumed as labels
                    rk += 1
                    continue
                rem_parts.append(cl)
                rk += 1
            remainder = strip_comments("\n".join(rem_parts)).strip()
            if remainder and not re.fullmatch(r"\\label\s*\{[^{}]+\}", remainder):
                b2 = _build_block(
                    index=next_index(),
                    kind="paragraph",
                    line=i + 1,
                    end_line=max(k, rk),
                    raw="\n".join(rem_parts),
                    source=remainder,
                    tokens=tokenize_tex(remainder),
                )
                blocks.append(b2)
            i = max(k, rk if remainder else k)
            continue

        # Appendix switch: a layout marker, hidden from the reading view.
        if re.match(r"^\s*\{\s*\\appendices\b", clean_line) or re.match(r"^\s*\\appendix\b", clean_line):
            raw = original_line.rstrip()
            blocks.append(
                _build_block(
                    index=next_index(),
                    kind="layout",
                    line=i + 1,
                    end_line=i + 1,
                    raw=raw,
                    source=norm_ws(clean_line),
                    core_override=norm_ws(clean_line),
                    raw_start=line_starts[i],
                )
            )
            i += 1
            continue

        # Bibliography commands.
        if re.match(r"^\s*\\(bibliographystyle|bibliography|addbibresource|printbibliography)\b", clean_line):
            j = i
            raw_parts: list[str] = []
            while j < body_limit and re.match(
                r"^\s*(?:\\bibliographystyle|\\bibliography|\\addbibresource|\\printbibliography)\b",
                strip_comments_line(lines[j]),
            ):
                raw_parts.append(lines[j])
                j += 1
            raw = "\n".join(raw_parts)
            src = strip_comments(raw).strip()
            blocks.append(
                _build_block(
                    index=next_index(),
                    kind="bibliography",
                    line=i + 1,
                    end_line=j,
                    raw=raw,
                    source=src,
                    core_override=norm_ws(src),
                    raw_start=line_starts[i],
                )
            )
            i = j
            continue

        # Pure layout commands.
        if re.match(r"^\s*\\(maketitle|vfill|newpage|clearpage|FloatBarrier|balance)\b\s*$", clean_line):
            i += 1
            continue

        # Titles and authors are metadata blocks we can render prominently.
        if re.match(r"^\s*\\(title|author|date)\s*\{", clean_line):
            cmd = re.match(r"^\s*\\(title|author|date)", clean_line).group(1)
            joined = "\n".join(strip_comments_line(x) for x in lines[i : min(body_limit, i + 20)])
            op = joined.find("{")
            close = _matching_brace(joined, op)
            if close >= 0:
                arg = joined[op + 1 : close]
                consumed = max(1, min(_line_count_consumed(joined, close), body_limit - i))
                raw = "\n".join(lines[i : i + consumed])
                raw_start = line_starts[i]
                masked = mask_comments(raw)
                title_arg_span = _brace_arg_span(masked, r"\\" + cmd + r"\s*\{")
                kind = {"title": "title", "author": "author", "date": "date"}[cmd]
                blocks.append(
                    _build_block(
                        index=next_index(),
                        kind=kind,
                        line=i + 1,
                        end_line=i + consumed,
                        raw=raw,
                        source=norm_ws(joined[: close + 1]),
                        tokens=(
                            tokenize_tex(masked[title_arg_span[0] : title_arg_span[1]], offset=raw_start + title_arg_span[0])
                            if title_arg_span
                            else tokenize_tex(arg)
                        ),
                        core_override=norm_ws(arg),
                        raw_start=raw_start,
                    )
                )
                i += consumed
                continue

        # Ordinary paragraph: accumulate until a blank line or block-level command.
        j = i
        para_parts: list[str] = []
        while j < body_limit:
            cl = strip_comments_line(lines[j])
            if not cl.strip():
                break
            if j > i:
                if (
                    _ENV_BEGIN_RE.match(cl)
                    or _HEADING_RE.match(cl)
                    or re.match(r"^\s*\\(appendix|appendices|bibliographystyle|bibliography|maketitle|vfill)\b", cl)
                    or re.match(r"^\s*\{\s*\\appendices\b", cl)
                ):
                    break
            para_parts.append(lines[j])
            j += 1
        raw = "\n".join(para_parts)
        raw_start = line_starts[i]
        masked = mask_comments(raw)
        src = strip_comments(raw).strip()
        # A paragraph made only of a layout command is hidden by the renderer.
        kind = "paragraph"
        blocks.append(
            _build_block(
                index=next_index(),
                kind=kind,
                line=i + 1,
                end_line=j,
                raw=raw,
                source=src,
                tokens=tokenize_tex(masked, offset=raw_start),
                core_override=norm_ws(src),
                raw_start=raw_start,
            )
        )
        i = j

    # ---- Number sections, figures, tables, equations and collect labels ----
    labels: dict[str, dict[str, str]] = {}
    counters = {"section": 0, "appendix": 0, "subsection": 0, "subsubsection": 0, "figure": 0, "table": 0, "equation": 0}
    in_appendix = False
    section_number = ""
    current_section = "Front matter"
    base_section = "Front matter"
    for b in blocks:
        if b.kind == "layout" and "appendi" in b.source.lower():
            in_appendix = True
            current_section = "Appendix"
            base_section = "Appendix"
            counters["subsection"] = 0
            counters["subsubsection"] = 0
            section_number = ""
            continue
        if b.kind == "heading":
            assert b.level is not None
            if b.level == 1:
                counters["subsection"] = 0
                counters["subsubsection"] = 0
                if b.starred:
                    b.number = ""
                    section_number = ""
                elif in_appendix:
                    counters["appendix"] += 1
                    n = counters["appendix"]
                    letters = ""
                    while n:
                        n, r = divmod(n - 1, 26)
                        letters = chr(65 + r) + letters
                    section_number = letters
                    b.number = section_number
                else:
                    counters["section"] += 1
                    section_number = str(counters["section"])
                    b.number = section_number
            elif b.level == 2:
                counters["subsection"] += 1
                counters["subsubsection"] = 0
                b.number = f"{section_number}.{counters['subsection']}" if section_number and not b.starred else ""
            elif b.level == 3:
                counters["subsubsection"] += 1
                b.number = f"{section_number}.{counters['subsection']}.{counters['subsubsection']}" if section_number and not b.starred else ""
            else:
                b.number = ""
            plain_title = _plain_tex(b.title or "", macros)
            b.title = b.title or ""
            if b.level == 4:
                b.section = f"{base_section} › {plain_title}" if base_section else plain_title
                current_section = b.section
            else:
                display = (b.number + " " if b.number else "") + plain_title
                b.section = display or "Front matter"
                base_section = b.section
                current_section = b.section
            if b.label:
                labels[b.label] = {
                    "kind": "sec" if b.level == 1 else ("subsec" if b.level == 2 else ("subsubsec" if b.level == 3 else "para")),
                    "number": b.number or "",
                    "title": plain_title,
                }
        elif b.kind in ("figure", "table", "equation"):
            counters[b.kind] += 1
            b.env_number = str(counters[b.kind])
            b.section = current_section
            if b.label:
                labels[b.label] = {
                    "kind": {"figure": "fig", "table": "tab", "equation": "eq"}[b.kind],
                    "number": b.env_number,
                    "title": _plain_tex(b.caption or "", macros) if b.caption else "",
                }
        else:
            b.section = current_section

    title_block = next((b for b in blocks if b.kind == "title"), None)
    doc_title = None
    if title_block:
        raw_title = _extract_first_arg(title_block.raw) or ""
        doc_title = _plain_tex(raw_title, macros) or None
    citations = _extract_citations("\n".join(lines[body_start:body_limit]))
    return Document(
        blocks=blocks,
        macros=macros,
        citations=citations,
        labels=labels,
        title=doc_title,
        begin_line=begin_idx + 1 if begin_idx is not None else None,
        end_line=end_idx + 1 if end_idx is not None else None,
        macro_defs=macro_defs,
    )
