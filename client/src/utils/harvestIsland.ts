export type IslandScene = 'insect' | 'shore';
export type HarvestActivity = {
  at: number;
  scene: IslandScene;
  sessionId?: string;
  revision?: number;
  dayKey?: string;
  runId?: string;
} & ({ caught: false; emptySession?: true } | {
  caught: true;
  name: string;
  catches: number;
  species: number;
  gold: number;
  purple: number;
  radiant: number;
  discoveries: number;
  top: [string, number][];
});

export type ResidentActivity = HarvestActivity | { scene: 'fish'; at: number };

export function nextActivity(previous: ResidentActivity | null, next: ResidentActivity | null) {
  // Repeated inputs do not replace a confirmed session with an empty card.
  if (next && next.scene !== 'fish' && !next.caught && !next.emptySession &&
      previous?.scene === next.scene && previous.caught) {
    return { ...previous, at: next.at };
  }
  return next;
}

export const clockTolerance = 5_000;
export const activityLifetime = 30_000;

function count(n: unknown): n is number {
  return typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;
}

// Local UDP is best effort. Reject malformed, replayed and out-of-order packets.
export function readActivity(raw: unknown, after: number, now: number) {
  if (!raw || typeof raw !== 'object') return;
  const data = raw as Record<string, unknown>;
  const { at, scene, caught, name, top, catches, species, gold, purple, radiant, discoveries } = data;
  if (!count(at) || at <= after || at > (now + clockTolerance) * 1000 || now - at / 1000 >= activityLifetime) return;
  if (scene === 'fish') return { at, activity: { at, scene } as const };
  if (scene === 'idle') return { at, activity: null };
  if (scene !== 'insect' && scene !== 'shore') return;
  if (caught === false) {
    // Legacy attempts carry no ledger. Only an explicit empty snapshot may
    // clear a confirmed catch when the account or service day changes.
    const activity: HarvestActivity = data.sessionId === 'empty'
      ? { at, scene, caught, emptySession: true }
      : { at, scene, caught };
    return { at, activity };
  }
  if (caught !== true || typeof name !== 'string' || name.length > 100 ||
      !count(catches) || !count(species) || !count(gold) || !count(purple) ||
      !count(radiant) || !count(discoveries) ||
      !Array.isArray(top) || top.length > 4 || !top.every(row => Array.isArray(row) && row.length === 2 &&
        typeof row[0] === 'string' && row[0].length <= 100 && count(row[1]))) return;
  const { sessionId, revision, dayKey, runId } = data;
  if (revision !== undefined && (!count(revision) || !revision || typeof sessionId !== 'string' ||
      !sessionId.startsWith(scene + '-') || sessionId.length > 64)) return;
  const activity: HarvestActivity = {
    at, scene, caught, name, catches, species, gold, purple, radiant, discoveries,
    ...(typeof sessionId === 'string' && sessionId.length <= 64 ? { sessionId } : {}),
    ...(count(revision) ? { revision } : {}),
    ...(typeof runId === 'string' && runId.length <= 128 ? { runId } : {}),
    ...(typeof dayKey === 'string' && dayKey.length === 10 ? { dayKey } : {}),
    top: top.map(([label, value]) => [label, value]),
  };
  return { at, activity };
}

// 原生窗口可见时可能正在展示其他活动。仅暂停钓鱼订阅，保留窗口本身的可见性。
export function resolveIslandPanels<T extends {
  visible: boolean;
  uiMode?: string;
  preview?: boolean;
  fishingActive: boolean;
  harvest?: HarvestActivity | null;
}>(windowConfig: T) {
  const harvest = windowConfig.uiMode === 'dynamic-island' && !windowConfig.preview && !windowConfig.fishingActive
    ? windowConfig.harvest ?? null : null;
  const islandScene = windowConfig.visible && windowConfig.uiMode === 'dynamic-island'
    ? harvest?.scene ?? 'fish' : undefined;
  return { islandScene, harvest, fishing: harvest ? { ...windowConfig, visible: false } : windowConfig };
}
