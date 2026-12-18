/* Safe, DOM-based rendering of review tokens.
 * Plain text always goes through textContent; KaTeX is used only for math.
 */

let reviewCtx = null;
const mathCache = new Map();
let macroCache = new Map();

export function configureRenderer(review) {
  reviewCtx = review;
  mathCache.clear();
  macroCache = new Map();
}

function context(side) {
  const s = side === "old" ? "old" : "new";
  return {
    side: s,
    macros: (reviewCtx && reviewCtx.macros && reviewCtx.macros[s]) || {},
    citations: (reviewCtx && reviewCtx.citations && reviewCtx.citations[s]) || {},
    labels: (reviewCtx && reviewCtx.labels && reviewCtx.labels[s]) || {},
  };
}

function katexMacros(side) {
  if (macroCache.has(side)) return macroCache.get(side);
  const out = {};
  const src = context(side).macros;
  for (const [name, value] of Object.entries(src)) out["\\" + name] = value;
  const defs = (reviewCtx && reviewCtx.macro_defs && reviewCtx.macro_defs[side]) || {};
  for (const [name, def] of Object.entries(defs)) {
    if (def && typeof def.body === "string") out["\\" + name] = def.body;
  }
  macroCache.set(side, out);
  return out;
}

export function renderMathHTML(tex, side, { display = false, env = null } = {}) {
  let source = String(tex == null ? "" : tex);
  if (display && env) {
    if (/^(?:align\*?|flalign\*?|eqnarray\*?)$/.test(env) && !/^\\begin\{/.test(source.trim())) {
      source = "\\begin{aligned}" + source + "\\end{aligned}";
    } else if (/^(?:gather\*?|multline\*?)$/.test(env) && !/^\\begin\{/.test(source.trim())) {
      source = "\\begin{gathered}" + source + "\\end{gathered}";
    }
  }
  const key = (side === "old" ? "o" : "n") + (display ? "D" : "I") + "|" + source;
  if (mathCache.has(key)) return mathCache.get(key);
  let result;
  if (!window.katex || typeof window.katex.renderToString !== "function") {
    result = { ok: false, html: "" };
  } else {
    try {
      const html = window.katex.renderToString(source, {
        displayMode: display,
        throwOnError: true,
        strict: "ignore",
        trust: false,
        macros: { ...katexMacros(side) },
      });
      result = { ok: true, html };
    } catch (err) {
      result = { ok: false, html: "", message: String((err && err.message) || err) };
    }
  }
  mathCache.set(key, result);
  return result;
}

function makeMath(tex, side, { display = false, env = null } = {}) {
  const span = document.createElement("span");
  span.className = "math-fragment" + (display ? " math-display" : "");
  const r = renderMathHTML(tex, side, { display, env });
  if (r.ok) {
    span.innerHTML = r.html;
    span.title = String(tex);
  } else {
    span.className += " tex-raw math-fallback";
    span.textContent = display ? "\\[" + tex + "\\]" : "$" + tex + "$";
    if (r.message) span.title = "公式原样显示：" + r.message;
  }
  return span;
}

export function renderDisplayMath(container, tex, side, env = null) {
  container.replaceChildren();
  const r = renderMathHTML(tex, side, { display: true, env });
  if (r.ok) container.innerHTML = r.html;
  else {
    const code = document.createElement("span");
    code.className = "tex-raw math-fallback";
    code.textContent = tex;
    container.appendChild(code);
  }
}

function readGroup(raw, start, open = "{", close = "}") {
  if (raw[start] !== open) return null;
  let depth = 0;
  for (let i = start; i < raw.length; i += 1) {
    if (raw[i] === "\\") { i += 1; continue; }
    if (raw[i] === open) depth += 1;
    else if (raw[i] === close) {
      depth -= 1;
      if (depth === 0) return { content: raw.slice(start + 1, i), end: i + 1 };
    }
  }
  return null;
}

function parseCommand(raw) {
  if (!raw.startsWith("\\")) return { name: "", args: [], opts: [], raw };
  let i = 1;
  let name = "";
  if (i < raw.length && /[A-Za-z@]/.test(raw[i])) {
    while (i < raw.length && /[A-Za-z@]/.test(raw[i])) { name += raw[i]; i += 1; }
  } else if (i < raw.length) {
    name = raw[i]; i += 1;
  }
  if (raw[i] === "*") i += 1;
  const args = [];
  const opts = [];
  while (i < raw.length) {
    while (i < raw.length && /\s/.test(raw[i])) i += 1;
    if (raw[i] === "[") {
      const g = readGroup(raw, i, "[", "]");
      if (!g) break;
      opts.push(g.content); i = g.end; continue;
    }
    if (raw[i] === "{") {
      const g = readGroup(raw, i);
      if (!g) break;
      args.push(g.content); i = g.end; continue;
    }
    break;
  }
  return { name, star: raw[1 + name.length] === "*", args, opts, raw };
}

const EMPTY_COMMANDS = new Set([
  "noindent", "indent", "centering", "small", "footnotesize", "scriptsize", "tiny", "normalsize",
  "large", "Large", "LARGE", "huge", "Huge", "protect", "relax", "par", "medskip", "smallskip",
  "bigskip", "null", "hfill", "hfil", "vfil", "vfill", "nobreak", "allowbreak", "leavevmode",
  "ignorespaces", "unskip", "kern", "vskip", "hskip", "lower", "raise", "phantom", "vphantom",
  "hphantom", "smash", "begin", "end", "label", "index", "nocite", "IEEEoverridecommandlockouts",
]);

function appendMiniTeX(parent, text, side, ctx) {
  // Handles $...$ math and simple escaped characters inside formatting args.
  let buf = "";
  const flush = () => { if (buf) { parent.appendChild(document.createTextNode(buf)); buf = ""; } };
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "$") {
      const dbl = text[i + 1] === "$";
      const delim = dbl ? "$$" : "$";
      const end = text.indexOf(delim, i + delim.length);
      if (end > i) {
        flush();
        parent.appendChild(makeMath(text.slice(i + delim.length, end), side));
        i = end + delim.length - 1;
        continue;
      }
    }
    if (ch === "\\" && i + 1 < text.length) {
      const nxt = text[i + 1];
      if ("%&_#{}".includes(nxt)) { buf += nxt; i += 1; continue; }
      if (nxt === " ") { buf += " "; i += 1; continue; }
      if (nxt === "," || nxt === ";" || nxt === ":") { buf += " "; i += 1; continue; }
      const m = text.slice(i).match(/^\\[A-Za-z@]+\*?/);
      if (m) {
        const word = m[0];
        const nm = word.slice(1).replace(/\*$/, "");
        if (Object.prototype.hasOwnProperty.call(ctx.macros, nm)) {
          const val = ctx.macros[nm].replace(/\\[A-Za-z@]+\*?/g, "").replace(/[{}]/g, "").trim();
          buf += val;
          i += word.length - 1;
          while (text[i + 1] === "{" && text[i + 2] === "}") i += 2;
          continue;
        }
        const map = { LaTeX: "LaTeX", TeX: "TeX", ldots: "…", dots: "…", textellipsis: "…", quad: " ", qquad: "  ", textbackslash: "\\", textasciitilde: "~" };
        if (map[nm] !== undefined) { buf += map[nm]; i += word.length - 1; continue; }
        // Drop an unknown command name, keep its argument text if one follows.
        i += word.length - 1;
        while (text[i + 1] === "{") {
          const g = readGroup(text, i + 1);
          if (!g) break;
          appendMiniTeX(parent, g.content, side, ctx);
          i = g.end - 1;
        }
        continue;
      }
      buf += nxt; i += 1; continue;
    }
    buf += ch;
  }
  flush();
}

function renderCommand(raw, side, ctx) {
  const frag = document.createDocumentFragment();
  const cmd = parseCommand(raw);
  const name = cmd.name;
  if (!name) { frag.appendChild(document.createTextNode(raw)); return frag; }

  if (Object.prototype.hasOwnProperty.call(ctx.macros, name)) {
    const val = ctx.macros[name];
    const plain = val.replace(/\\[A-Za-z@]+\*?/g, "").replace(/[{}]/g, "").replace(/\^/g, "").replace(/_/g, "").trim();
    if (cmd.args.length === 0 || cmd.args.every((a) => !a || !a.trim())) {
      frag.appendChild(document.createTextNode(plain || raw));
      return frag;
    }
  }
  if (name === "IEEEPARstart" && cmd.args.length >= 2) {
    const letter = document.createElement("span");
    letter.className = "drop-cap-letter";
    letter.textContent = cmd.args[0];
    frag.appendChild(letter);
    frag.appendChild(document.createTextNode(cmd.args[1]));
    return frag;
  }
  if (name === "href" && cmd.args.length >= 2) {
    const href = cmd.args[0].trim();
    if (/^(https?:|mailto:|#)/i.test(href)) {
      const a = document.createElement("a");
      a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer";
      appendMiniTeX(a, cmd.args[1], side, ctx);
      frag.appendChild(a);
    } else appendMiniTeX(frag, cmd.args[1], side, ctx);
    return frag;
  }
  if (name === "url" && cmd.args.length) {
    const code = document.createElement("code");
    code.textContent = cmd.args[0];
    frag.appendChild(code);
    return frag;
  }
  if (name === "textbackslash") { frag.appendChild(document.createTextNode("\\")); return frag; }
  if (name === "LaTeX" || name === "TeX") { frag.appendChild(document.createTextNode(name)); return frag; }
  if (name === "ldots" || name === "dots" || name === "textellipsis") { frag.appendChild(document.createTextNode("…")); return frag; }
  if (name === "quad") { frag.appendChild(document.createTextNode("\u2003")); return frag; }
  if (name === "qquad") { frag.appendChild(document.createTextNode("\u2003\u2003")); return frag; }
  if (name === "\\") { const br = document.createElement("span"); br.className = "line-break"; frag.appendChild(br); return frag; }
  if (EMPTY_COMMANDS.has(name)) return frag;

  if (["textbf", "textit", "emph", "textsl", "textsc", "textsf", "textrm", "texttt", "textnormal", "textup", "underline", "uline", "mathbf", "mathrm", "mathit", "mathsf", "mathtt", "mathcal", "mathbb", "boldsymbol", "operatorname"].includes(name)) {
    const k = renderMathHTML(raw, side, { display: false });
    if (k.ok) {
      const span = document.createElement("span");
      span.className = "math-fragment formatted-tex";
      span.innerHTML = k.html;
      frag.appendChild(span);
      return frag;
    }
    if (cmd.args.length) {
      const span = document.createElement("span");
      span.className = "formatted-tex formatted-" + name;
      appendMiniTeX(span, cmd.args[cmd.args.length - 1], side, ctx);
      frag.appendChild(span);
      return frag;
    }
  }

  const k = renderMathHTML(raw, side, { display: false });
  if (k.ok) {
    const span = document.createElement("span");
    span.className = "math-fragment formatted-tex";
    span.innerHTML = k.html;
    frag.appendChild(span);
    return frag;
  }
  const rawSpan = document.createElement("span");
  rawSpan.className = "tex-raw";
  rawSpan.title = "未识别的 LaTeX 命令，按源码原样显示";
  rawSpan.textContent = raw;
  frag.appendChild(rawSpan);
  return frag;
}

function appendCite(parent, tok, ctx) {
  const keys = tok.v.split(",").map((k) => k.trim()).filter(Boolean);
  const nums = [];
  let allKnown = keys.length > 0;
  for (const key of keys) {
    if (Object.prototype.hasOwnProperty.call(ctx.citations, key)) nums.push(ctx.citations[key]);
    else allKnown = false;
  }
  let text;
  if (allKnown) {
    nums.sort((a, b) => a - b);
    const parts = [];
    for (let i = 0; i < nums.length; i += 1) {
      let j = i;
      while (j + 1 < nums.length && nums[j + 1] === nums[j] + 1) j += 1;
      if (j - i >= 2) { parts.push(nums[i] + "–" + nums[j]); i = j; }
      else if (j - i === 1) { parts.push(String(nums[i]), String(nums[j])); i = j; }
      else parts.push(String(nums[i]));
    }
    text = "[" + parts.join(", ") + "]";
  } else text = "[" + keys.join("; ") + "]";
  const span = document.createElement("span");
  span.className = "cite-token";
  span.textContent = text;
  span.title = "\\cite{" + keys.join(", ") + "}";
  parent.appendChild(span);
}

const REF_PREFIX = { fig: "Fig. ", tab: "Table ", sec: "Sec. ", subsec: "Sec. ", subsubsec: "Sec. ", eq: "Eq. ", alg: "Alg. ", para: "" };
const AUTOREF_PREFIX = { fig: "Figure ", tab: "Table ", sec: "Section ", subsec: "Section ", subsubsec: "Section ", eq: "Equation ", alg: "Algorithm ", para: "" };

function appendRef(parent, tok, ctx, side) {
  const info = ctx.labels[tok.v];
  const span = document.createElement("span");
  span.className = "ref-token";
  span.title = "\\" + (tok.c || "ref") + "{" + tok.v + "}";
  if (!info) {
    span.textContent = "⟨" + tok.v + "⟩";
  } else if (tok.c === "eqref") {
    span.textContent = "(" + info.number + ")";
  } else if (tok.c === "autoref" || tok.c === "cref" || tok.c === "Cref") {
    const prefix = AUTOREF_PREFIX[info.kind] || "";
    span.textContent = prefix + (info.number || "");
    if (!span.textContent) span.textContent = "⟨" + tok.v + "⟩";
  } else {
    // \ref expands to just the counter value in LaTeX.  Papers usually write
    // "Table~\ref{...}", so adding another prefix here would duplicate it.
    span.textContent = info.number || "⟨" + tok.v + "⟩";
  }
  parent.appendChild(span);
}

export function renderTokens(container, tokens, side = "new") {
  const ctx = context(side);
  for (const tok of tokens || []) {
    let host = container;
    if (
      side === "new" &&
      tok.k !== "s" &&
      Number.isInteger(tok.s) &&
      Number.isInteger(tok.e) &&
      tok.e > tok.s
    ) {
      host = document.createElement("span");
      host.className = "ai-tok";
      host.dataset.aiStart = String(tok.s);
      host.dataset.aiEnd = String(tok.e);
      host.dataset.aiKind = tok.k;
      container.appendChild(host);
    }
    switch (tok.k) {
      case "s": container.appendChild(document.createTextNode(" ")); break;
      case "w":
      case "p": host.appendChild(document.createTextNode(tok.v)); break;
      case "m": host.appendChild(makeMath(tok.v, side)); break;
      case "cite": appendCite(host, tok, ctx); break;
      case "ref": appendRef(host, tok, ctx, side); break;
      case "cmd": host.appendChild(renderCommand(tok.v, side, ctx)); break;
      default: host.appendChild(document.createTextNode(tok.v || ""));
    }
  }
  return container;
}

export function renderSegments(container, segments, newSide = "new") {
  for (const seg of segments || []) {
    let target = container;
    if (seg.op === "insert") {
      target = document.createElement("ins");
      target.className = "diff-ins";
      target.setAttribute("aria-label", "新增：");
      container.appendChild(target);
    } else if (seg.op === "delete") {
      target = document.createElement("del");
      target.className = "diff-del";
      target.setAttribute("aria-label", "删去：");
      container.appendChild(target);
    }
    renderTokens(target, seg.tokens || [], seg.op === "delete" ? "old" : newSide);
  }
  return container;
}

export function buildSourceBlock(sourceDiff) {
  const wrap = document.createElement("div");
  wrap.className = "source-diff-wrap";
  const pre = document.createElement("pre");
  pre.className = "source-diff";
  const frag = document.createDocumentFragment();
  for (const row of sourceDiff || []) {
    if (row.op === "skip") {
      const skip = document.createElement("div");
      skip.className = "src-skip";
      skip.textContent = "⋯ 中间 " + row.count + " 行未变化 ⋯";
      frag.appendChild(skip);
      continue;
    }
    const div = document.createElement("div");
    div.className = "src-line" + (row.op === "delete" ? " is-del" : row.op === "insert" ? " is-ins" : "");
    const ln = document.createElement("span");
    ln.className = "src-ln";
    ln.textContent = row.op === "insert" ? String(row.new_line ?? "") : String(row.old_line ?? row.new_line ?? "");
    const sign = document.createElement("span");
    sign.className = "src-sign";
    sign.textContent = row.op === "delete" ? "−" : row.op === "insert" ? "+" : " ";
    const txt = document.createElement("span");
    txt.className = "src-text";
    txt.textContent = row.text === "" ? " " : row.text;
    div.append(ln, sign, txt);
    frag.appendChild(div);
  }
  pre.appendChild(frag);
  wrap.appendChild(pre);
  return wrap;
}

// Exported for tests and other modules.
export function _parseCommandForTest(raw) { return parseCommand(raw); }
