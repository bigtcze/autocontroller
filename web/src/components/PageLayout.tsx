import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { Box, Group, Text, Title } from '@mantine/core';
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import classes from '../theme/console.module.css';

/**
 * The top of a screen: what it is, and its actions in one predictable place (top right, the primary action last).
 * `back` leads to the parent list and `meta` is quiet status beside the actions. A page embedded in another has no
 * `title`, so its description takes that place and the actions follow it. Parts without content are not rendered.
 */
export function PageHeader({ back, title, description, meta, actions }: {
  back?: ReactNode;
  title?: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  actions?: ReactNode;
}) {
  const intro = description ? (
    <Text size="sm" c="dimmed" maw="42rem" mt={title ? 4 : 0} flex={title ? undefined : '1 1 16rem'}>{description}</Text>
  ) : null;
  return (
    <Box component="header" className={title ? classes.pageHeader : undefined}>
      {back ? <Box mb={4}>{back}</Box> : null}
      <Group justify="space-between" gap="sm" mih={32}>
        {title ? <Title order={2} miw={0} style={{ overflowWrap: 'anywhere' }}>{title}</Title> : intro}
        {/* At the right edge; on a phone, a wrapped group lines up with the title instead. */}
        {meta || actions ? (
          <Group gap="sm" ml={{ base: 0, xs: 'auto' }}>
            {meta}
            {actions}
          </Group>
        ) : null}
      </Group>
      {title ? intro : null}
    </Box>
  );
}

/** A titled part of a screen, set apart by its heading and a divider rather than a box. */
export function Section({ title, meta, children }: { title: ReactNode; meta?: ReactNode; children: ReactNode }) {
  const id = useId();
  return (
    <Box component="section" aria-labelledby={id} miw={0}>
      <div className={classes.sectionHeader}>
        <Title order={3} id={id}>{title}</Title>
        {meta}
      </div>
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

/** A backend UTC stamp as local time. Anything that does not parse is shown as it is. */
export function localTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

/** `localTime` as an element that keeps the stored value in `dateTime` and the tooltip. */
export function Timestamp({ value }: { value: string }) {
  return <time dateTime={value} title={value}>{localTime(value)}</time>;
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
