import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { Box, Group, Text, Title } from '@mantine/core';
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import classes from '../theme/console.module.css';

/**
 * The top of a screen: what it is, and its actions in one predictable place (top right, the primary action last).
 * `meta` is quiet status beside the actions. Parts without content are not rendered.
 */
export function PageHeader({ title, description, meta, actions }: {
  title: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <Box component="header" className={classes.pageHeader}>
      <Group justify="space-between" gap="sm" mih={32}>
        <Title order={2}>{title}</Title>
        {meta || actions ? (
          <Group gap="sm" ml="auto" justify="flex-end">
            {meta}
            {actions}
          </Group>
        ) : null}
      </Group>
      {description ? <Text size="sm" c="dimmed" maw="42rem" mt={4}>{description}</Text> : null}
    </Box>
  );
}

/** A titled part of a screen, set apart by its heading and a divider rather than a box. */
export function Section({ title, children }: { title: ReactNode; children: ReactNode }) {
  const id = useId();
  return (
    <Box component="section" aria-labelledby={id} miw={0}>
      <Title order={3} id={id} className={classes.sectionTitle}>{title}</Title>
      {children}
    </Box>
  );
}

/** A few short label and value facts on one quiet surface. Children are `Fact`s. */
export function Facts({ children }: { children: ReactNode }) {
  return <dl className={classes.facts}>{children}</dl>;
}

export function Fact({ label, children }: { label: ReactNode; children: ReactNode }) {
  return (
    <div className={classes.fact}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

/** A compact list of `Row`s. */
export function RowList({ children }: { children: ReactNode }) {
  return <ul className={classes.list}>{children}</ul>;
}

/** One row: `main` takes the free width, the children follow. */
export function Row({ main, children }: { main: ReactNode; children?: ReactNode }) {
  return (
    <li className={classes.row}>
      <div className={classes.rowMain}>{main}</div>
      {children}
    </li>
  );
}

/** A long technical value on one line. When it does not fit, a toggle shows all of it, by pointer, touch or keyboard. */
export function LongValue({ children }: { children: string }) {
  const { t } = useTranslation();
  const text = useRef<HTMLSpanElement>(null);
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  useLayoutEffect(() => {
    const element = text.current;
    if (!element || open) {
      return;
    }
    const measure = () => setClipped(element.scrollWidth > element.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [children, open]);

  return (
    <span className={classes.longValue}>
      <span ref={text} className={classes.longText} data-open={open || undefined}>{children}</span>
      {clipped ? (
        <button type="button" className={`${classes.longToggle} ${classes.focus}`} aria-expanded={open}
          aria-label={t(open ? 'value.showLess' : 'value.showFull')} onClick={() => setOpen(!open)}>
          <ChevronDown size={14} aria-hidden="true" />
        </button>
      ) : null}
    </span>
  );
}
