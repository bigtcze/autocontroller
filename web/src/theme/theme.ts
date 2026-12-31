import {
  Alert, Anchor, AppShell, Badge, createTheme, Drawer, Modal, MultiSelect, NumberInput, Paper, PasswordInput, Select, Table,
  TextInput,
  type CSSVariablesResolver,
} from '@mantine/core';
import classes from './console.module.css';

// AutoController's blue accent on neutral surfaces. Hierarchy comes from type and spacing; dividers stay soft, and
// strong colour is kept for states that show current work or need attention. No gradients or decorative motion.
const FONT = 'Inter, system-ui, sans-serif';
const field = { classNames: { root: classes.field } };
const overlay = { styles: { title: { fontWeight: 600 } } };

export const theme = createTheme({
  primaryColor: 'blue',
  primaryShade: { light: 6, dark: 6 },
  defaultRadius: 'sm',
  radius: { sm: '0.375rem', md: '0.5rem' },
  fontFamily: FONT,
  fontFamilyMonospace: '"JetBrains Mono", ui-monospace, monospace',
  // Compact console scale: the page title (h2) is the largest text on a signed-in screen.
  headings: {
    fontFamily: FONT,
    fontWeight: '600',
    sizes: {
      h1: { fontSize: '1.5rem', lineHeight: '1.3' },
      h2: { fontSize: '1.25rem', lineHeight: '1.35' },
      h3: { fontSize: '0.9375rem', lineHeight: '1.45' },
      h4: { fontSize: '0.875rem', lineHeight: '1.45' },
    },
  },
  focusClassName: classes.focus,
  colors: {
    blue: ['#e8f1ff', '#cde0ff', '#9fc6ff', '#71abff', '#58a6ff', '#3d8ae6', '#2f6fbf', '#245a99', '#1b4477', '#122f55'],
    // Mantine's dark scheme reads this palette: [7] is the page background, [6] surfaces, [4] borders, [0] text.
    dark: ['#c9d1d9', '#b1bac4', '#8b949e', '#6e7681', '#30363d', '#2a313c', '#161b22', '#0d1117', '#010409', '#010409'],
  },
  components: {
    // Notices stack above the page title, so they stay compact; their text is never shortened, and a long name or key
    // wraps instead of being cut off on a phone.
    Alert: Alert.extend({ styles: { root: { padding: '0.5rem 0.75rem', overflowWrap: 'anywhere' } } }),
    // A link on its own line in a column keeps its text width, so its focus ring and click target do not span the row.
    Anchor: Anchor.extend({ styles: { root: { width: 'fit-content' } } }),
    AppShell: AppShell.extend({ styles: { root: { '--app-shell-border-color': 'var(--ac-divider)' } } }),
    Badge: Badge.extend({
      defaultProps: { variant: 'light', radius: 'sm' },
      styles: { root: { textTransform: 'none', fontWeight: 600, fontSize: '0.75rem', letterSpacing: 0 } },
    }),
    Drawer: Drawer.extend(overlay),
    Modal: Modal.extend(overlay),
    MultiSelect: MultiSelect.extend(field),
    NumberInput: NumberInput.extend(field),
    Paper: Paper.extend({ styles: { root: { '--paper-border-color': 'var(--ac-divider)' } } }),
    PasswordInput: PasswordInput.extend(field),
    Select: Select.extend(field),
    Table: Table.extend({
      styles: {
        table: { '--table-border-color': 'var(--ac-divider)' },
        th: { color: 'var(--ac-muted)', fontSize: '0.75rem', fontWeight: 600 },
      },
    }),
    TableScrollContainer: Table.ScrollContainer.extend({
      defaultProps: { type: 'native' },
      classNames: { scrollContainer: classes.scroll },
    }),
    TextInput: TextInput.extend(field),
  },
});

// Text tokens are at least 4.5:1 on the page, chrome, surface, hover and selected backgrounds of their scheme
// (placeholders sit only inside inputs). Mantine's default shades for coloured text and filled buttons are not.
const scheme = (values: {
  chrome: string; surface: string; hover: string; selected: string; divider: string; muted: string; accent: string;
  placeholder: string; ok: string; active: string; activeBg: string; attention: string; attentionBg: string;
  danger: string; dangerBg: string; shadow: string;
}) => ({
  '--ac-chrome': values.chrome,
  '--ac-page': 'var(--mantine-color-body)',
  '--ac-surface': values.surface,
  '--ac-hover': values.hover,
  '--ac-selected': values.selected,
  '--ac-divider': values.divider,
  '--ac-muted': values.muted,
  '--ac-accent': values.accent,
  '--ac-ok': values.ok,
  '--ac-active': values.active,
  '--ac-active-bg': values.activeBg,
  '--ac-attention': values.attention,
  '--ac-attention-bg': values.attentionBg,
  '--ac-danger': values.danger,
  '--ac-danger-bg': values.dangerBg,
  '--ac-shadow': values.shadow,
  '--mantine-color-dimmed': values.muted,
  '--mantine-color-placeholder': values.placeholder,
  '--mantine-color-red-text': values.danger,
  '--mantine-color-error': values.danger,
  '--mantine-color-green-text': values.ok,
  '--mantine-color-yellow-text': values.attention,
  '--mantine-color-orange-text': values.attention,
  // Warning and error notices use the same tints as attention and failure badges.
  '--mantine-color-orange-light': values.attentionBg,
  '--mantine-color-red-light': values.dangerBg,
});

// White button text needs darker fills than Mantine's shade 6.
const filled = {
  '--mantine-color-red-filled': '#c92a2a',
  '--mantine-color-red-filled-hover': '#b02525',
  '--mantine-color-orange-filled': '#a84300',
  '--mantine-color-orange-filled-hover': '#8f3900',
};

export const cssVariablesResolver: CSSVariablesResolver = () => ({
  variables: {},
  light: {
    ...filled,
    // Links on a hovered or selected row, and text on light tinted badges and alerts.
    '--mantine-color-anchor': '#2a64ab',
    '--mantine-color-green-light-color': '#1f7a3a',
    '--mantine-color-yellow-light-color': '#7a4f00',
    '--mantine-color-orange-light-color': '#8f3900',
    '--mantine-color-red-light-color': '#b42318',
    // Outline badge text; Mantine's gray shade is too faint on white.
    '--mantine-color-gray-outline': '#57606a',
    ...scheme({
      chrome: '#f6f7f9', surface: '#f6f7f9', hover: '#eceef1', selected: '#e4edfb', divider: '#e5e7ea',
      muted: '#57606a', accent: '#2f6fbf', placeholder: '#68717c', ok: '#1f7a3a',
      active: '#1b579e', activeBg: '#e3effd', attention: '#7a4f00', attentionBg: '#fcefc7', danger: '#b42318',
      dangerBg: '#fde5e2', shadow: 'rgb(0 0 0 / 0.16)',
    }),
  },
  dark: {
    ...filled,
    ...scheme({
      chrome: '#090c10', surface: '#131820', hover: '#151a22', selected: '#172236', divider: '#21272f',
      muted: '#8b949e', accent: '#58a6ff', placeholder: '#848d97', ok: '#56c271',
      active: '#8cc2ff', activeBg: '#132a4a', attention: '#e8b14a', attentionBg: '#33270c', danger: '#ff8a80',
      dangerBg: '#3d1a18', shadow: 'rgb(255 255 255 / 0.18)',
    }),
  },
});
