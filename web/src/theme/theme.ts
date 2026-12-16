import { createTheme } from '@mantine/core';

// Dark palette from the issue reference: #0D1117 background, #161B22 surface, #30363D border, #58A6FF accent.
// Restrained status colours; no gradients or decorative motion.
export const theme = createTheme({
  primaryColor: 'blue',
  defaultRadius: 'sm',
  fontFamily: 'Inter, system-ui, sans-serif',
  fontFamilyMonospace: '"JetBrains Mono", ui-monospace, monospace',
  headings: { fontFamily: 'Inter, system-ui, sans-serif', fontWeight: '600' },
  colors: {
    blue: ['#e8f1ff', '#cde0ff', '#9fc6ff', '#71abff', '#58a6ff', '#3d8ae6', '#2f6fbf', '#245a99', '#1b4477', '#122f55'],
    // Mantine's dark scheme reads this palette: [7] is the page background, [6] surfaces, [4] borders, [0] text.
    dark: ['#c9d1d9', '#b1bac4', '#8b949e', '#6e7681', '#30363d', '#2a313c', '#161b22', '#0d1117', '#010409', '#010409'],
  },
});
