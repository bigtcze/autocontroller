import { Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { NAV_ITEMS } from '../components/AppLayout';
import { PageHeader } from '../components/PageLayout';

type LabelKey = (typeof NAV_ITEMS)[number]['labelKey'];

/** Honest placeholder for sections implemented by later tickets. It shows no fake data. */
export function PlaceholderPage({ labelKey }: { labelKey: LabelKey }) {
  const { t } = useTranslation();
  return (
    <Stack gap="xs">
      <PageHeader title={t(labelKey)} />
      <Text fw={500}>{t('placeholder.title')}</Text>
      <Text c="dimmed" size="sm">{t('placeholder.body')}</Text>
    </Stack>
  );
}
