import { readFileSync } from 'node:fs';
import manifest from '../../interface.json';
import { GameEngineSection } from '@/components/settings/game/GameEngineSection';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { it, expect, vi } from 'vitest';
import { resolveSettingsTarget, settingsPages } from '@/components/settings/navigation';
import { BotControlCard } from '@/components/settings/remote/BotControlCard';

import { TaskSettingsSection } from '@/components/settings/game/TaskSettingsSection';
import { RuntimeHotkeysSection } from '@/components/settings/game/RuntimeHotkeysSection';
import dialogue from '../../options/GameKeys.json';
import pickup from '../../tasks/Exploration.json';

interface SettingsSource {
  setting?: { name: string; option: string[] }[];
  option?: Record<string, unknown>;
  global_option?: string[];
}

const sources: SettingsSource[] = manifest.import.map((file) =>
  JSON.parse(readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8')),
);
const project = {
  setting: sources.flatMap((source) => source.setting ?? []),
  option: Object.assign({}, ...sources.map((source) => source.option)),
};

vi.mock('@/utils/paths', async (original) => ({
  ...await original<typeof import('@/utils/paths')>(),
  isTauri: () => platform.desktop,
}));
const platform = vi.hoisted(() => ({ desktop: false, backendOS: 'windows', controllerName: 'petit_windows' }));
vi.mock('@/components/OptionEditor', () => ({
  OptionEditor: ({ optionKey, globalScope }: { optionKey: string; globalScope: boolean }) =>
    globalScope ? createElement('span', { 'data-option': optionKey }) : null,
}));
const delivery = vi.hoisted(() => ({ enable: false, botCommands: false, botControl: false }));
vi.mock('@/stores/appStore', () => ({
  useAppStore: (select: (state: unknown) => unknown) => select({
    externalNotification: { delivery },
    activeInstanceId: 'current',
    instances: [{ id: 'current', controllerName: platform.controllerName }],
    backendOS: platform.backendOS,
    interfaceTranslations: {},
    projectInterface: project,
  }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

it.each([
  ['general', 'startup'],
  ['aggregator', 'startup', 'card-aggregator-source'],
  ['task-settings', 'runtime-hotkeys'],
  ['hotkeys', 'runtime-hotkeys', 'card-hotkeys'],
  ['webserver', 'remote'],
  ['ai-assistant', 'remote', 'card-ai-assistant'],
  ['update', 'update'],
  ['feedback', 'feedback'],
  ['notification', 'notification'],
  ['remote#card-bot-control', 'remote', 'card-bot-control'],
  ['remote#bot-control', 'remote', 'card-bot-control'],
])('resolves %s', (raw, section, anchor) => {
  expect(resolveSettingsTarget(raw)).toEqual({ section, anchor });
});

it('keeps the grouped desktop and web navigation in display order', () => {
  const pages = settingsPages(true, true);
  expect(pages.map((p) => p.id)).toEqual([
    'appearance',
    'startup',
    'overlays',
    'game-engine',
    'runtime-hotkeys',
    'notification',
    'remote',
    'data-privacy',
    'update',
    'debug',
    'feedback',
    'about',
  ]);
  expect(pages.map((p) => p.group)).toEqual([
    'basic',
    'basic',
    'basic',
    'game',
    'game',
    'connect',
    'connect',
    'system',
    'system',
    'system',
    'support',
    'support',
  ]);
  expect(settingsPages(false, true)).toEqual(pages.filter((p) => p.id !== 'overlays'));
  expect(settingsPages(true, false)).toEqual(pages.filter((p) => p.id !== 'update'));
});

it.each([false, true])(
  'gates remote control only on bot commands with automatic delivery %s',
  (enable) => {
    delivery.enable = enable;
    delivery.botCommands = false;
    const html = renderToStaticMarkup(createElement(BotControlCard));
    const querySwitch = html.match(/<button[^>]*aria-label="notification\.botCommands"[^>]*>/)?.[0];
    const controlSwitch = html.match(
      /<button[^>]*aria-label="notification\.botControl"[^>]*>/,
    )?.[0];
    expect(querySwitch).toBeTruthy();
    expect(querySwitch).toContain('aria-checked="false"');
    expect(querySwitch).not.toContain('disabled=""');
    expect(controlSwitch).toBeTruthy();
    expect(controlSwitch).toContain('aria-checked="false"');
    expect(controlSwitch).toContain('disabled=""');
    delivery.botCommands = true;
    const enabled = renderToStaticMarkup(createElement(BotControlCard));
    expect(
      enabled.match(/<button[^>]*aria-label="notification\.botControl"[^>]*>/)?.[0],
    ).not.toContain('disabled=""');
  },
);

it.each([
  ['windows', 'petit_windows', true, false],
  ['linux', 'petit_linux_portal', false, false],
  ['macos', 'petit_macos', false, true],
])('renders platform-specific global settings for %s', (backendOS, controllerName, windows, host) => {
  Object.assign(platform, { backendOS, controllerName });
  const render = (...sectionNames: string[]) =>
    renderToStaticMarkup(createElement(TaskSettingsSection, { sectionNames }));
  const policy = render('task_behavior');
  expect(policy.includes('TaskKeepAwake')).toBe(windows);
  expect(policy.includes('TaskUidMask')).toBe(windows);
  expect(policy).toContain('NetworkReconnect');
  expect(policy).not.toContain('GameDisplayProfile');
  expect(render('game_engine')).toContain('GameDisplayProfile');
  const mac = render('macos_host');
  if (host) expect(mac).toContain('MacOSHost');
  else expect(mac).toBe('');
});

vi.mock('@/components/settings/game/HotkeySection', () => ({ HotkeySection: () => null }));

it('keeps dialogue and pickup options in Runtime & Hotkeys', () => {
  const html = renderToStaticMarkup(createElement(RuntimeHotkeysSection));
  for (const key of [...dialogue.global_option, ...pickup.global_option]) {
    expect(html).toContain(key);
  }
});

it('only offers WeChat setup on the desktop', () => {
  const render = () => renderToStaticMarkup(createElement(BotControlCard));
  platform.desktop = false;
  expect(render()).toContain('settings.nav.notification');
  expect(render()).not.toContain('notification.botRemoteBindLink');
  platform.desktop = true;
  expect(render()).toContain('notification.botRemoteBindLink');
});

it('places every imported settings group and global option exactly once on each supported platform', () => {
  const declared = sources.flatMap((source) => source.global_option ?? []);
  const grouped = project.setting.flatMap((section) => section.option);
  expect(grouped.sort()).toEqual([...new Set(declared)].sort());
  for (const backendOS of ['windows', 'macos', 'linux']) {
    Object.assign(platform, { backendOS, controllerName: `petit_${backendOS}` });
    const html = [GameEngineSection, RuntimeHotkeysSection]
      .map((page) => renderToStaticMarkup(createElement(page)))
      .join('');
    const expected = project.setting
      .filter((section) => section.name !== 'macos_host' || backendOS === 'macos')
      .flatMap((section) => section.option)
      .filter((key) => backendOS === 'windows' || !['TaskKeepAwake', 'TaskUidMask'].includes(key));
    const rendered = Array.from(html.matchAll(/data-option="([^"]+)"/g), (match) => match[1]);
    expect(rendered.sort(), backendOS).toEqual(expected.sort());
  }
});
