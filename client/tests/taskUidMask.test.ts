import { expect, it } from 'vitest';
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
