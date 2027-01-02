import { useState } from 'react';
import { ActionIcon } from '@mantine/core';
import { Check, Copy } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { highlight } from './highlight';
import classes from '../theme/conversation.module.css';

/**
 * A fenced code block: highlighted text (no HTML injected), one horizontal scroll at most, and a copy button. The copy
 * button writes the exact code, so a copied block is the original text.
 */
export function CodeBlock({ code, language = '', wrap = false }: { code: string; language?: string; wrap?: boolean }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const tokens = highlight(code, language);
  const copy = () => {
    void navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }, () => undefined);
  };
  return (
    <div className={classes.codeBlock}>
      {/* A wrapped block (a shell command) breaks its long lines instead of scrolling them sideways. */}
      <pre className={wrap ? `${classes.pre} ${classes.preWrap}` : classes.pre}><code>{tokens.map((token, index) => (
        token.kind === 'plain' ? <span key={index}>{token.text}</span>
          : <span key={index} className={classes[token.kind]}>{token.text}</span>
      ))}</code></pre>
      <ActionIcon variant="subtle" color="gray" size="sm" className={classes.copy}
        aria-label={copied ? t('sessions.copied') : t('sessions.copyCode')} onClick={copy}>
        {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      </ActionIcon>
    </div>
  );
}
