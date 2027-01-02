import { Fragment, useMemo, type ReactNode } from 'react';
import { Lexer, type Token, type Tokens } from 'marked';
import { CodeBlock } from './CodeBlock';
import classes from '../theme/conversation.module.css';

/**
 * Safe Markdown for session text: the `marked` lexer only, with every token rendered to React elements. No HTML is
 * injected (raw HTML is shown as text), no image is loaded, and a link keeps only http, https or mailto. Nesting is
 * bounded, and input past MAX_CHARS (or a lexer failure) is shown as plain text.
 */
export const MAX_CHARS = 200_000;
const MAX_DEPTH = 8;

/** The href when its scheme is http, https or mailto; otherwise null (the text is shown without a link). */
export function safeHref(href: string): string | null {
  const trimmed = href.trim();
  const colon = trimmed.indexOf(':');
  // A scheme is letters, digits, + . - before the first colon; anything else (a path, a fragment) is not a link.
  if (colon > 0 && !/[/?#]/.test(trimmed.slice(0, colon))) {
    const scheme = trimmed.slice(0, colon).toLowerCase();
    return scheme === 'http' || scheme === 'https' || scheme === 'mailto' ? trimmed : null;
  }
  return null;
}

const NAMED_ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0' };

/**
 * The text of a lexer text token with its character references decoded (`&lt;` becomes `<`). The result is only ever a
 * React text node, never markup, so a decoded `<img onerror>` is shown as those characters and nothing more. Unknown
 * names are left as written, and a numeric reference is decoded only within the Unicode code point range.
 */
export function decodeEntities(text: string): string {
  return text.replace(/&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z][a-zA-Z0-9]*);/g, (match, body: string) => {
    if (body.startsWith('#')) {
      const hex = body[1] === 'x' || body[1] === 'X';
      const code = Number.parseInt(body.slice(hex ? 2 : 1), hex ? 16 : 10);
      return Number.isFinite(code) && code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : match;
    }
    return Object.hasOwn(NAMED_ENTITIES, body) ? NAMED_ENTITIES[body] : match;
  });
}

/**
 * The lexer's tokens for one message text, or null when the text is too long or the lexer fails (shown as plain text).
 * Memoised by the text: a re-render of the conversation re-uses the parse of every message it already shows.
 */
function useTokens(source: string): Token[] | null {
  return useMemo(() => {
    if (source.length > MAX_CHARS) {
      return null;
    }
    try {
      return new Lexer({ gfm: true, breaks: false }).lex(source);
    } catch {
      return null;
    }
  }, [source]);
}

export function Markdown({ source }: { source: string }): ReactNode {
  const tokens = useTokens(source);
  if (tokens === null) {
    return <div className={classes.plain}>{source}</div>;
  }
  return <div className={classes.markdown}>{blocks(tokens, 0)}</div>;
}

function blocks(tokens: Token[], depth: number): ReactNode[] {
  if (depth > MAX_DEPTH) {
    return [<span key="deep" className={classes.plain}>{tokens.map((t) => t.raw).join('')}</span>];
  }
  return tokens.map((token, index) => <Fragment key={index}>{block(token, depth)}</Fragment>);
}

function block(token: Token, depth: number): ReactNode {
  switch (token.type) {
    case 'heading': {
      const t = token as Tokens.Heading;
      return <p className={classes.heading}>{inlines(t.tokens, depth)}</p>;
    }
    case 'paragraph':
      return <p className={classes.paragraph}>{inlines((token as Tokens.Paragraph).tokens, depth)}</p>;
    case 'text': {
      const t = token as Tokens.Text;
      return t.tokens ? <>{inlines(t.tokens, depth)}</> : <>{decodeEntities(t.text)}</>;
    }
    case 'code': {
      const t = token as Tokens.Code;
      return <CodeBlock code={t.text} language={t.lang ?? ''} />;
    }
    case 'blockquote':
      return <blockquote className={classes.quote}>{blocks((token as Tokens.Blockquote).tokens, depth + 1)}</blockquote>;
    case 'hr':
      return <hr className={classes.rule} />;
    case 'list': {
      const t = token as Tokens.List;
      const Tag = t.ordered ? 'ol' : 'ul';
      return (
        <Tag className={classes.list} start={t.ordered && t.start !== '' ? t.start : undefined}>
          {t.items.map((item, index) => (
            <li key={index}>{blocks(item.tokens, depth + 1)}</li>
          ))}
        </Tag>
      );
    }
    case 'table': {
      const t = token as Tokens.Table;
      return (
        <div className={classes.tableWrap}>
          <table className={classes.table}>
            <thead>
              <tr>{t.header.map((cell, index) => <th key={index} style={{ textAlign: cell.align ?? undefined }}>{inlines(cell.tokens, depth)}</th>)}</tr>
            </thead>
            <tbody>
              {t.rows.map((row, r) => (
                <tr key={r}>{row.map((cell, index) => <td key={index} style={{ textAlign: cell.align ?? undefined }}>{inlines(cell.tokens, depth)}</td>)}</tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }
    case 'html':
    case 'space':
      // Raw HTML is shown as text (never injected); blank space between blocks is not rendered.
      return token.type === 'html' ? <span className={classes.plain}>{token.raw}</span> : null;
    default:
      return <span className={classes.plain}>{token.raw ?? ''}</span>;
  }
}

function inlines(tokens: Token[] | undefined, depth: number): ReactNode[] {
  if (!tokens) {
    return [];
  }
  if (depth > MAX_DEPTH) {
    return [<span key="deep" className={classes.plain}>{tokens.map((t) => t.raw).join('')}</span>];
  }
  return tokens.map((token, index) => <Fragment key={index}>{inline(token, depth)}</Fragment>);
}

function inline(token: Token, depth: number): ReactNode {
  switch (token.type) {
    case 'text': {
      const t = token as Tokens.Text;
      return t.tokens ? <>{inlines(t.tokens, depth + 1)}</> : <>{decodeEntities(t.text)}</>;
    }
    case 'escape':
      return <>{decodeEntities((token as Tokens.Escape).text)}</>;
    case 'codespan':
      return <code className={classes.inlineCode}>{(token as Tokens.Codespan).text}</code>;
    case 'strong':
      return <strong>{inlines((token as Tokens.Strong).tokens, depth + 1)}</strong>;
    case 'em':
      return <em>{inlines((token as Tokens.Em).tokens, depth + 1)}</em>;
    case 'del':
      return <del>{inlines((token as Tokens.Del).tokens, depth + 1)}</del>;
    case 'br':
      return <br />;
    case 'link': {
      const t = token as Tokens.Link;
      const href = safeHref(t.href);
      const children = inlines(t.tokens, depth + 1);
      return href ? (
        <a href={href} target="_blank" rel="noopener noreferrer" className={classes.link}>{children}</a>
      ) : <>{children}</>;
    }
    case 'image': {
      // No image is loaded: the alt text stands for it.
      const t = token as Tokens.Image;
      return <span className={classes.plain}>{t.text}</span>;
    }
    case 'html':
      return <span className={classes.plain}>{token.raw}</span>;
    default:
      return <span className={classes.plain}>{token.raw ?? ''}</span>;
  }
}
