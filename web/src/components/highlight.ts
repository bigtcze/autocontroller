/**
 * A small highlighter for code in session text: comments, strings, numbers and keywords for py, js/ts, sh and json.
 * Each language is a single left-to-right scan, so the cost is linear in the input. Its character tests are one-character
 * checks, not patterns that can backtrack. Any other language (or none) is returned as one plain token.
 */

export type TokenKind = 'plain' | 'comment' | 'string' | 'number' | 'keyword';
export type HighlightToken = { kind: TokenKind; text: string };

type Lang = { lineComment: string[]; quotes: string[]; keywords: Set<string> };

const PY = new Set(['def', 'class', 'return', 'if', 'elif', 'else', 'for', 'while', 'in', 'import', 'from', 'as', 'with',
  'try', 'except', 'finally', 'raise', 'pass', 'lambda', 'yield', 'None', 'True', 'False', 'and', 'or', 'not', 'is']);
const JS = new Set(['function', 'const', 'let', 'var', 'return', 'if', 'else', 'for', 'while', 'class', 'import', 'from',
  'export', 'new', 'throw', 'try', 'catch', 'finally', 'async', 'await', 'interface', 'type', 'null', 'undefined', 'true',
  'false', 'this']);
const SH = new Set(['if', 'then', 'else', 'fi', 'for', 'do', 'done', 'while', 'case', 'esac', 'function', 'export', 'in']);
const JSON_WORDS = new Set(['true', 'false', 'null']);

const LANGS: Record<string, Lang> = {
  py: { lineComment: ['#'], quotes: ['"', "'"], keywords: PY },
  python: { lineComment: ['#'], quotes: ['"', "'"], keywords: PY },
  js: { lineComment: ['//'], quotes: ['"', "'", '`'], keywords: JS },
  javascript: { lineComment: ['//'], quotes: ['"', "'", '`'], keywords: JS },
  ts: { lineComment: ['//'], quotes: ['"', "'", '`'], keywords: JS },
  typescript: { lineComment: ['//'], quotes: ['"', "'", '`'], keywords: JS },
  sh: { lineComment: ['#'], quotes: ['"', "'"], keywords: SH },
  bash: { lineComment: ['#'], quotes: ['"', "'"], keywords: SH },
  shell: { lineComment: ['#'], quotes: ['"', "'"], keywords: SH },
  json: { lineComment: [], quotes: ['"'], keywords: JSON_WORDS },
};

const isWordStart = (ch: string) => /[A-Za-z_]/.test(ch);
const isWord = (ch: string) => /[A-Za-z0-9_]/.test(ch);
const isDigit = (ch: string) => ch >= '0' && ch <= '9';

/** The tokens of `code` for `language` (a fence info word, case-insensitive). Concatenated texts equal the input. */
export function highlight(code: string, language: string): HighlightToken[] {
  // Own keys only: `constructor` or `__proto__` as a fence language must not read an inherited value.
  const key = language.trim().toLowerCase();
  const lang = Object.hasOwn(LANGS, key) ? LANGS[key] : undefined;
  if (!lang) {
    return code === '' ? [] : [{ kind: 'plain', text: code }];
  }
  const out: HighlightToken[] = [];
  const push = (kind: TokenKind, text: string) => {
    const last = out[out.length - 1];
    if (last && last.kind === kind) {
      last.text += text;
    } else {
      out.push({ kind, text });
    }
  };
  let i = 0;
  while (i < code.length) {
    const rest = code.startsWith.bind(code);
    const comment = lang.lineComment.find((marker) => rest(marker, i));
    if (comment !== undefined) {
      const end = code.indexOf('\n', i);
      const stop = end === -1 ? code.length : end;
      push('comment', code.slice(i, stop));
      i = stop;
      continue;
    }
    const ch = code[i];
    if (lang.quotes.includes(ch)) {
      // A string runs to its closing quote on the same line, or to the line end (a backslash escapes the next char).
      let j = i + 1;
      while (j < code.length && code[j] !== ch && code[j] !== '\n') {
        j += code[j] === '\\' ? 2 : 1;
      }
      const stop = Math.min(j + (code[j] === ch ? 1 : 0), code.length);
      push('string', code.slice(i, stop));
      i = stop;
      continue;
    }
    if (isDigit(ch)) {
      let j = i + 1;
      while (j < code.length && (isDigit(code[j]) || code[j] === '.' || code[j] === '_')) {
        j += 1;
      }
      push('number', code.slice(i, j));
      i = j;
      continue;
    }
    if (isWordStart(ch)) {
      let j = i + 1;
      while (j < code.length && isWord(code[j])) {
        j += 1;
      }
      const word = code.slice(i, j);
      push(lang.keywords.has(word) ? 'keyword' : 'plain', word);
      i = j;
      continue;
    }
    push('plain', ch);
    i += 1;
  }
  return out;
}
