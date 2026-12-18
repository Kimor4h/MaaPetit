import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import { OptionEditor } from '@/components/OptionEditor';
import runtime from '../../options/Runtime.json';
import { createDefaultOptionValue } from '@/stores/helpers';
import { normalizeExplorationSettings } from '@/types/exploration';
import type { OptionDefinition } from '@/types/interface';

it('enables UID masking in runtime settings independently of resident assist', () => {
  expect(runtime.global_option).toContain('TaskUidMask');
  expect(runtime.setting.find(({ name }) => name === 'task_behavior')?.option).toContain('TaskUidMask');
  expect(createDefaultOptionValue(runtime.option.TaskUidMask as OptionDefinition)).toEqual({
    type: 'switch', value: true,
  });
  const oldProfile = { AssistDialogue: false, AssistUidMask: true };
  expect(normalizeExplorationSettings(oldProfile)).not.toHaveProperty('AssistUidMask');
});

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/i18n', () => ({ default: { t: (key: string) => key }, getInterfaceLangKey: () => 'zh_cn' }));
vi.mock('@/services/hostClient', () => ({ command: vi.fn() }));
const settings = vi.hoisted(() => ({ globalOptionValues: {} }));
vi.mock('@/stores/appStore', () => ({
  useAppStore: (select: (state: unknown) => unknown) => select({
    projectInterface: { ...runtime, controller: [], resource: [] },
    instances: [],
    interfaceTranslations: {},
resolveI18nText: (text: string) => text,
    ...settings,
  }),
}));

it.each([undefined, false, true])('shows the UID switch with saved value %s', (saved) => {
  settings.globalOptionValues = saved === undefined ? {} : { TaskUidMask: { type: 'switch', value: saved } };
  const html = renderToStaticMarkup(createElement(OptionEditor, { optionKey: 'TaskUidMask', globalScope: true }));
  expect(html).toContain(`aria-checked="${saved ?? true}"`);
});
