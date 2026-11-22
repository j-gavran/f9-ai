// Math in LaTeX on the website, on the board and in the knowledge base, typeset by KaTeX, which the daemon serves.
const mathEsc = (text) => String(text ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

// Math in LaTeX, as arXiv writes titles and abstracts: between $ and $, $$ and $$, \( and \) or \[ and \]. A $ opens
// only before what is not a space, and closes only after what is not one and not before a digit, so that "$2000 each"
// and "$5 and $10" stay prices; \$ is a dollar sign, and what is between backticks is code. Each part of `text` is
// [math?, its text, display?, as written].
function mathParts(text) {
  const s = String(text || "");
  const parts = [];
  let plain = "", i = 0;
  while (i < s.length) {
    const c = s[i];
    if (c === "\\" && s[i + 1] === "$") { plain += "\\$"; i += 2; continue; }
    if (c === "`" && s.indexOf("`", i + 1) > i) { const end = s.indexOf("`", i + 1); plain += s.slice(i, end + 1); i = end + 1; continue; }
    let open = 0, close = -1, display = false;
    if (c === "\\" && (s[i + 1] === "(" || s[i + 1] === "[")) {
      display = s[i + 1] === "[";
      open = 2;
      close = s.indexOf(display ? "\\]" : "\\)", i + 2);
    } else if (c === "$" && s[i + 1] === "$") {
      display = true;
      open = 2;
      close = s.indexOf("$$", i + 2);
    } else if (c === "$" && s[i + 1] && !/\s/.test(s[i + 1])) {
      open = 1;
      for (let j = i + 1; j < s.length && s[j] !== "\n"; j++) {
        if (s[j] === "\\") { j++; continue; }
        if (s[j] === "$" && !/\s/.test(s[j - 1]) && !/[0-9]/.test(s[j + 1] || "")) { close = j; break; }
      }
    }
    if (open && close > i + open) {
      if (plain) parts.push([false, plain]);
      parts.push([true, s.slice(i + open, close), display, s.slice(i, close + open)]);
      plain = "";
      i = close + open;
    } else {
      plain += c;
      i += 1;
    }
  }
  if (plain) parts.push([false, plain]);
  return parts;
}

// Math as HTML, typeset by KaTeX, which the daemon serves; as written when the page has no KaTeX or it cannot read it.
function mathTex(tex, display, written) {
  if (typeof katex !== "undefined") {
    try { return katex.renderToString(tex, {displayMode: Boolean(display), throwOnError: true, output: "html", strict: "ignore"}); } catch (error) {}
  }
  return mathEsc(written);
}

// `text` as HTML, its math typeset.
function mathHtml(text) {
  return mathParts(text).map(([math, part, display, written]) => (math ? mathTex(part, display, written) : mathEsc(part.replace(/\\\$/g, "$")))).join("");
}

// `text` with its math in plain Unicode, for the titles that the graph's canvas draws: $t\bar{t}$ as tt̄, $\sqrt{s}$ as
// √s, $W^+W^-$ as W⁺W⁻; a command it does not know, by its name.
const KB_TEX = {alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ε", zeta: "ζ", eta: "η", theta: "θ",
  kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", rho: "ρ", sigma: "σ", tau: "τ", upsilon: "υ", phi: "φ",
  varphi: "φ", chi: "χ", psi: "ψ", omega: "ω", Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π", Sigma: "Σ",
  Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω", ell: "ℓ", hbar: "ħ", to: "→", rightarrow: "→", leftarrow: "←",
  leftrightarrow: "↔", times: "×", pm: "±", mp: "∓", sim: "∼", simeq: "≃", approx: "≈", propto: "∝", le: "≤", leq: "≤", ge: "≥",
  geq: "≥", ne: "≠", neq: "≠", ll: "≪", gg: "≫", infty: "∞", partial: "∂", nabla: "∇", cdot: "·", circ: "∘", prime: "′",
  ast: "∗", star: "⋆", dagger: "†", in: "∈", sum: "Σ", prod: "Π", int: "∫", langle: "⟨", rangle: "⟩", cdots: "⋯", ldots: "…", dots: "…"};
const KB_SUP = {0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹", "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽",
  ")": "⁾", n: "ⁿ", i: "ⁱ", "*": "*", "′": "′"};
const KB_SUB = {0: "₀", 1: "₁", 2: "₂", 3: "₃", 4: "₄", 5: "₅", 6: "₆", 7: "₇", 8: "₈", 9: "₉", "+": "₊", "-": "₋", "=": "₌", "(": "₍",
  ")": "₎", a: "ₐ", e: "ₑ", h: "ₕ", i: "ᵢ", j: "ⱼ", k: "ₖ", l: "ₗ", m: "ₘ", n: "ₙ", o: "ₒ", p: "ₚ", r: "ᵣ", s: "ₛ", t: "ₜ", u: "ᵤ",
  v: "ᵥ", x: "ₓ"};
function mathPlain(text) {
  const script = (part, table, mark) => ([...part].every((ch) => table[ch]) ? [...part].map((ch) => table[ch]).join("") : mark + part);
  const accent = (letters, mark) => [...letters].map((ch) => ch + mark).join("");
  return mathParts(text).map(([math, part]) => {
    if (!math) return part.replace(/\\\$/g, "$");
    return part
      .replace(/\\(?:mathrm|mathbf|mathit|mathcal|mathsf|boldsymbol|operatorname|text|textrm|textit|rm|bf|it)\s*\{([^{}]*)\}/g, "$1")
      .replace(/\\(?:bar|overline)\s*\{([^{}]*)\}|\\bar\s*([A-Za-z])/g, (m, a, b) => accent(a || b, "̄"))
      .replace(/\\hat\s*\{([^{}]*)\}|\\hat\s*([A-Za-z])/g, (m, a, b) => accent(a || b, "̂"))
      .replace(/\\tilde\s*\{([^{}]*)\}|\\tilde\s*([A-Za-z])/g, (m, a, b) => accent(a || b, "̃"))
      .replace(/\\sqrt\s*\{([^{}]*)\}/g, "√$1")
      .replace(/\\([A-Za-z]+)\s?/g, (m, name) => KB_TEX[name] ?? name)
      .replace(/\^\{([^{}]*)\}|\^(.)/g, (m, a, b) => script(a ?? b, KB_SUP, "^"))
      .replace(/_\{([^{}]*)\}|_(.)/g, (m, a, b) => script(a ?? b, KB_SUB, "_"))
      .replace(/\\[,;:! ]|~/g, " ")
      .replace(/[{}\\]/g, "");
  }).join("");
}

// An equation on lines of its own, from line `index` of `lines`: $$ ... $$ or \[ ... \], on one line or several, with
// nothing after it on its last; {tex, written, next}, next the line after it, or null when there is none.
function mathBlock(lines, index) {
  const first = lines[index].trim();
  const open = first.startsWith("$$") ? "$$" : first.startsWith("\\[") ? "\\[" : "";
  if (!open) return null;
  const close = open === "$$" ? "$$" : "\\]";
  const found = [first.slice(2)];
  for (let i = index; i < lines.length; i++) {
    const line = i === index ? first.slice(2) : lines[i];
    if (i > index && !line.trim()) return null;  // a blank line first: no equation
    const at = line.indexOf(close);
    if (at < 0) {
      if (i > index) found.push(line);
      continue;
    }
    if (line.slice(at + 2).trim()) return null;  // text after it: math within a paragraph
    if (i > index) found.push(line.slice(0, at));
    else found[0] = line.slice(0, at);
    return {tex: found.join("\n").trim(), written: lines.slice(index, i + 1).join("\n"), next: i + 1};
  }
  return null;
}
