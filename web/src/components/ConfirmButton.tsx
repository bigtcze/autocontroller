import { useState } from 'react';
import { Button, Group, Modal, Stack, Text } from '@mantine/core';

/**
 * A destructive action behind an explicit confirmation dialog. The action runs only when the user confirms; the
 * dialog is a Mantine modal (focus-trapped and keyboard closable).
 */
export function ConfirmButton({ label, title, body, confirmLabel, cancelLabel, onConfirm, loading, disabled, color = 'red' }: {
  label: string;
  title: string;
  body: string;
  confirmLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  loading?: boolean;
  disabled?: boolean;
  color?: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button size="xs" variant="default" color={color} onClick={() => setOpen(true)} loading={loading} disabled={disabled}>
        {label}
      </Button>
      <Modal opened={open} onClose={() => setOpen(false)} title={title} centered>
        <Stack gap="md">
          <Text size="sm">{body}</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setOpen(false)}>{cancelLabel}</Button>
            <Button color={color} onClick={() => {
              setOpen(false);
              onConfirm();
            }}>
              {confirmLabel}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}
