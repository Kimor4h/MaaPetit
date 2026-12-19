import { ChevronRight } from 'lucide-react';
import { useAppStore } from '@/stores/appStore';
import { isWindowsOS } from '@/utils/paths';
import { getInterfaceLangKey } from '@/i18n';
import { OptionEditor } from '../../OptionEditor';
import { HelpTip } from '@/components/ui/HelpTip';

function resolveSettingsText(
  text: string | undefined,
  fallback: string | undefined,
  translations: Record<string, string>,
): string {
  if (!text) return fallback || '';
  if (!text.startsWith('$')) return text;
  const key = text.slice(1);
  return translations[key] || key;
}

function TaskOptionCard({ optionKey, instanceId }: { optionKey: string; instanceId?: string }) {
  return (
    <div className="px-4 py-3 border-t border-border first:border-t-0">
      <OptionEditor instanceId={instanceId} optionKey={optionKey} globalScope />
    </div>
  );
}

interface TaskSettingsProps {
  sectionNames: readonly string[];
  includeOption?: (key: string) => boolean;
  embedded?: boolean;
}
export function TaskSettingsSection({ sectionNames, includeOption, embedded }: TaskSettingsProps) {
  const project = useAppStore((state) => state.projectInterface);
  const backendOS = useAppStore((state) => state.backendOS);
  const translations =
    useAppStore((state) => state.interfaceTranslations[getInterfaceLangKey(state.language)]) ?? {};
  const instanceId = useAppStore((state) => state.activeInstanceId);
  const controller =
    useAppStore(
      (state) => state.instances.find((i) => i.id === state.activeInstanceId)?.controllerName,
    ) ?? project?.controller[0]?.name;
  return (
    <>
      {project?.setting?.map((section) => {
        if (!sectionNames.includes(section.name)) return null;
        if (section.name === 'macos_host' && controller !== 'petit_macos') return null;
        const keys = (section.option ?? []).filter(
          (key) =>
            project.option?.[key] &&
            (!includeOption || includeOption(key)) &&
            (isWindowsOS(backendOS) || (key !== 'TaskKeepAwake' && key !== 'TaskUidMask')),
        );
        if (!keys.length) return null;
        const rows = keys.map((key) => (
          <TaskOptionCard key={key} optionKey={key} instanceId={instanceId ?? undefined} />
        ));
        if (embedded) {
          return (
            <div key={section.name} className="border-b border-border last:border-b-0">
              {rows}
            </div>
          );
        }
        const description = resolveSettingsText(section.description, undefined, translations);
        return (
          <details key={section.name} open={section.default_expand ?? true} className="mp-card group">
            <summary className="flex cursor-pointer list-none items-center gap-1 px-4 py-3 text-sm font-semibold text-text-primary [&::-webkit-details-marker]:hidden">
              <ChevronRight className="size-4 group-open:rotate-90" aria-hidden="true" />
              {resolveSettingsText(section.label, section.name, translations)}{' '}
              {description && <HelpTip alwaysVisible content={description} />}
            </summary>
            <div className="border-t border-border">{rows}</div>
          </details>
        );
      })}
    </>
  );
}
