import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderApp } from '../test/render';
import { Markdown, safeHref } from './markdown';
import { highlight } from './highlight';
import { firstLines } from '../pages/conversation/rows';
import { coalesce } from '../api/sessionLive';
import { turnsOf } from '../pages/conversation/turns';

describe('safe Markdown', () => {
  it('renders raw HTML as text and injects no element', () => {
    const { container } = renderApp(<Markdown source={'<img src=x onerror=alert(1)><script>alert(2)</script>'} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('decodes entities in prose to text nodes, so an encoded tag stays inert text and creates no element', () => {
    const { container } = renderApp(<Markdown source={'Use &lt;img src=x onerror=alert(1)&gt; and &amp; &#60;b&#62;.'} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror=alert(1)> and & <b>.');
  });

  it('does not decode entities inside code: the code shows them as written', () => {
    const { container } = renderApp(<Markdown source={'Inline `&lt;b&gt;` here.\n\n```\n&lt;b&gt;\n```'} />);
    expect(container.querySelector('code')?.textContent).toBe('&lt;b&gt;');
    expect(container.querySelector('pre')?.textContent).toBe('&lt;b&gt;');
  });

  it('keeps only http, https and mailto links, opened in a new tab with noopener noreferrer', () => {
    const { container } = renderApp(<Markdown source={'[ok](https://example.com/a) [mail](mailto:a@example.com) [bad](javascript:alert(1)) [data](data:text/html,x)'} />);
    const links = [...container.querySelectorAll('a')];
    expect(links.map((a) => a.getAttribute('href'))).toEqual(['https://example.com/a', 'mailto:a@example.com']);
    for (const link of links) {
      expect(link.getAttribute('target')).toBe('_blank');
      expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    }
    expect(container.textContent).toContain('bad');
  });

  it('a single newline inside prose is a soft break: no <br> element', () => {
    const { container } = renderApp(<Markdown source={'first line\nsecond line'} />);
    expect(container.querySelector('br')).toBeNull();
    expect(container.textContent).toContain('first line');
    expect(container.textContent).toContain('second line');
  });

  it('never loads an image: the alt text stands for it', () => {
    const { container } = renderApp(<Markdown source={'![alt text](https://example.com/p.png)'} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain('alt text');
  });

  it('renders headings, lists and inline code, and a fenced block with a copy button', () => {
    const { container } = renderApp(<Markdown source={'## Summary\n\n- one\n- two\n\nUse `divide` here.\n\n```py\ndef divide(a, b):\n    return a / b\n```'} />);
    expect(container.querySelector('li')?.textContent).toBe('one');
    expect(container.querySelector('code')?.textContent).toBe('divide');
    expect(screen.getByRole('button', { name: 'Copy code' })).toBeTruthy();
    expect(container.querySelectorAll('pre').length).toBe(1);
  });

  it('shows huge input as plain text instead of lexing it', () => {
    const source = 'x'.repeat(200_001);
    const { container } = renderApp(<Markdown source={source} />);
    const shown = container.querySelector('div[class*="plain"]');
    expect(shown?.textContent).toBe(source);
  });
});

describe('safeHref', () => {
  it('rejects javascript, data and relative schemes', () => {
    expect(safeHref('javascript:alert(1)')).toBeNull();
    expect(safeHref('JaVaScRiPt:alert(1)')).toBeNull();
    expect(safeHref('data:text/html,hi')).toBeNull();
    expect(safeHref('/relative/path')).toBeNull();
    expect(safeHref('https://example.com')).toBe('https://example.com');
  });
});

describe('highlight', () => {
  it('splits python into keyword, comment, string and number tokens that rejoin to the input', () => {
    const code = 'def f(a):  # note\n    return "x" + 12';
    const tokens = highlight(code, 'py');
    expect(tokens.map((t) => t.text).join('')).toBe(code);
    expect(tokens.find((t) => t.text === 'def')?.kind).toBe('keyword');
    expect(tokens.find((t) => t.text === '# note')?.kind).toBe('comment');
    expect(tokens.find((t) => t.text === '"x"')?.kind).toBe('string');
    expect(tokens.find((t) => t.text === '12')?.kind).toBe('number');
  });

  it('a fence language named like an inherited key (constructor, __proto__, toString) is plain, not a crash', () => {
    for (const language of ['constructor', '__proto__', 'toString', 'hasOwnProperty']) {
      expect(highlight('let x', language)).toEqual([{ kind: 'plain', text: 'let x' }]);
    }
    const { container } = renderApp(<Markdown source={'```constructor\nconst a = 1\n```'} />);
    expect(container.querySelector('pre')?.textContent).toBe('const a = 1');
  });

  it('keeps an unterminated string to its line end and leaves an unknown language plain', () => {
    expect(highlight('"open\nnext', 'json').map((t) => t.kind)).toEqual(['string', 'plain']);
    expect(highlight('let x', 'cobol')).toEqual([{ kind: 'plain', text: 'let x' }]);
  });
});

describe('long inputs stay bounded', () => {
  it('firstLines shows a prefix and reports more only when lines were cut', () => {
    expect(firstLines('a\nb', 5)).toEqual({ shown: 'a\nb', more: false });
    expect(firstLines('a\nb\nc', 2)).toEqual({ shown: 'a\nb', more: true });
  });
});

describe('turns', () => {
  it('starts a turn at each user message and keeps the assistant steps of a turn in order', () => {
    const items = [
      { id: 'u1', type: 'user' }, { id: 'a1', type: 'assistant' }, { id: 'a2', type: 'assistant' },
      { id: 's1', type: 'agent-switched' }, { id: 'u2', type: 'user' }, { id: 'a3', type: 'assistant' },
    ];
    const turns = turnsOf(items);
    expect(turns).toHaveLength(2);
    expect(turns[0].steps.map((s) => s.id)).toEqual(['a1', 'a2']);
    expect(turns[1].steps.map((s) => s.id)).toEqual(['a3']);
  });
});

describe('coalesce', () => {
  it('never cancels an in-flight read; requests made during it cost one trailing read', async () => {
    let calls = 0;
    const resolvers: (() => void)[] = [];
    const lane = coalesce(() => new Promise<void>((resolve) => {
      calls += 1;
      resolvers.push(resolve);
    }), 0);
    lane.request();
    await vi.waitFor(() => expect(calls).toBe(1));
    // Three notices while the first read is still in flight: none of them cancels it, and they make one trailing read.
    lane.request();
    lane.request();
    lane.request();
    expect(calls).toBe(1);
    resolvers[0]();
    await vi.waitFor(() => expect(calls).toBe(2));
    resolvers[1]();
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(calls).toBe(2);
    lane.dispose();
  });
});
