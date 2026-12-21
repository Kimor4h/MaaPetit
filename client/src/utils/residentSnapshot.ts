import { mark } from './islandTrace';
import { petitServerDayKey } from '@/stores/accountStateStore';
import { EXPLORATION_INSTANCE_ID } from '@/types/exploration';
import type { HarvestStatsResponse, HarvestSessionEntry } from './harvestStats';
import {
  activityLifetime, clockTolerance, nextActivity, readActivity,
  type ResidentActivity, type IslandScene,
} from './harvestIsland';
import {
  commitCursor, findRunLedger, runSession, sameSnapshot, snapshotRefresh, withReadTimeout, type SessionCommit,
} from './harvestSnapshot';

type Target = { scene: IslandScene; sessionId: string; revision: number; at: number };

function fromLedger(target: Target, entry: HarvestSessionEntry) {
  const species = Object.entries(entry.species ?? {});
  return {
    ...target, caught: true as const, revision: entry.revision, name: entry.last_catch?.name ?? '',
    catches: entry.catches, species: species.length, gold: entry.gold_rarity_catches ?? 0,
    purple: entry.purple_catches ?? 0, radiant: entry.radiant_catches ?? 0,
    discoveries: entry.new_catches ?? 0, top: species.sort((a, b) => b[1] - a[1]).slice(0, 4),
  };
}

/** Only an activity or a fresh catch may change the foreground scene. A ledger
 * read can repair that selection but cannot bring it back after idle/expiry. */
export function residentSnapshot(
  runId: string | undefined,
  read: (account: string | null) => Promise<HarvestStatsResponse>,
  publish: (activity: ResidentActivity | null) => void,
) {
  const accept = commitCursor();
  const initial = (Date.now() - clockTolerance) * 1000;
  let latest = initial;
  let day = petitServerDayKey();
  let current: ResidentActivity | null = null;
  let target: Target | undefined;
  let hint: string | null = null;
  let disposed = false;
  let expiry: ReturnType<typeof setTimeout> | undefined;
  let poll: ReturnType<typeof setInterval> | undefined;
  // UDP carries a session ID but no account identity. Remember its highest
  // version even while a different scene is foreground. Closed is terminal.
  const revisions = new Map<string, number>();
  function remember(id: string, revision: number) {
    revisions.delete(id);
    if (revisions.size >= 128) revisions.delete(revisions.keys().next().value!);
    revisions.set(id, revision);
  }

  function show(activity: ResidentActivity | null, restoring = false) {
    clearTimeout(expiry);
    clearInterval(poll);
    current = restoring ? null : activity;
    target = undefined;
    if (!restoring) publish(activity);
    if (!activity) return;
    expiry = setTimeout(() => show(null), Math.max(0, activity.at / 1000 + activityLifetime - Date.now()));
    if (activity.scene !== 'fish' && runId) {
      if (activity.caught && activity.sessionId && activity.revision) {
        remember(activity.sessionId, activity.revision);
        target = { scene: activity.scene, sessionId: activity.sessionId, revision: activity.revision, at: activity.at };
      }
      // Also keep a bounded fallback while the first catch read is pending.
      poll = setInterval(() => {
        if (day !== petitServerDayKey()) show(null);
        else if (target) { mark('resident', 'recovery'); refresh.poll(); }
      }, 5000);
    }
  }

  const refresh = snapshotRefresh(async () => {
    const wanted = target;
    if (!wanted || !runId) return;
    mark('resident', 'read', wanted.sessionId, wanted.revision);
    let expired = false;
    const valid = () => !expired && !disposed && wanted === target && day === petitServerDayKey();
    const row = (res: HarvestStatsResponse) => runSession(
      res.stats.kinds[wanted.scene]?.days?.[day]?.sessions, runId, wanted.sessionId,
    );
    try {
      const response = await withReadTimeout((async () => {
        const first = await read(hint);
        if (valid()) return findRunLedger(first, read, res => !!row(res), valid);
      })());
      if (!valid()) return;
      if (!response) {
        // An explicit clear/delete must clear the displayed numbers, but the
        // tracker can still commit a higher revision of this session later.
        show(null);
        return;
      }
      hint = response.selected_key;
      const entry = row(response);
      if (!entry || (entry.revision ?? 0) < wanted.revision) return;
      if (entry.status !== 'running') { close(wanted.sessionId); return; }
      const repaired = { ...fromLedger(wanted, entry), dayKey: day, runId };
      if (!sameSnapshot(current, repaired)) show(repaired);
    } catch {
      // A transient read error must not erase the last confirmed frame.
      hint = null;
    } finally {
      expired = true;
    }
  });

  function close(id: string) {
    remember(id, Infinity);
    if (target?.sessionId === id) show(null);
  }

  function activity(raw: unknown, restore = false) {
    if (disposed || !raw || typeof raw !== 'object') return;
    const packet = raw as Record<string, unknown>;
    if (packet.runId !== undefined && packet.runId !== runId) return;
    if (packet.dayKey !== undefined && packet.dayKey !== petitServerDayKey()) return;
    if (restore && (!runId || packet.runId !== runId || current)) return;
    const next = readActivity(raw, restore ? 0 : latest, Date.now());
    if (!next || (restore && latest !== initial)) return;
    const value = nextActivity(current, next.activity);
    let needsRead = restore;
    if (value && value.scene !== 'fish' && value.caught && value.sessionId && value.revision) {
      const previous = revisions.get(value.sessionId) ?? 0;
      if (value.revision < previous) return;
      needsRead ||= value.revision > previous + 1;
    } else if (restore) return;
    latest = next.at;
    day = petitServerDayKey();
    // The cached window is a selection hint only. Wait for the live ledger
    // before showing numbers; a newer activity invalidates the pending read.
    show(value, restore);
    if (target && needsRead) { mark('resident', 'recovery'); void refresh.refresh(); }
  }

  function committed(event: SessionCommit) {
    if (disposed || !runId || event?.instance_id !== EXPLORATION_INSTANCE_ID ||
        !accept(event, runId, petitServerDayKey())) return;
    const data = event.data;
    if (data.status !== 'running') { close(data.session_id); return; }
    if ((revisions.get(data.session_id) ?? 0) >= data.revision) return;
    const same = target?.sessionId === data.session_id && target.scene === data.scene;
    if (data.reason !== 'catch' && !same) return;
    const now = Date.now();
    const stamp = Date.parse(event.occurred_at);
    if (!Number.isFinite(stamp) || stamp > now + clockTolerance || now - stamp >= activityLifetime) return;
    // occurred_at is truncated to milliseconds, UDP at is in microseconds.
    // Compare at the common precision, but never lower the UDP watermark.
    const at = stamp * 1000;
    if (!same && (at < latest - 1000 || (!current && !target && at <= latest))) return;
    if (same && target && at < target.at - 1000 && data.reason === 'catch') return;
    day = data.day_key;
    // Corrections and background writes do not extend the activity lifetime.
    if (data.reason === 'catch') latest = Math.max(latest, at);
    if (data.scene === 'fish') {
      show({ scene: 'fish', at: latest });
      return;
    }
    if (!same) show({ scene: data.scene, at: latest, caught: false });
    remember(data.session_id, data.revision);
    target = { scene: data.scene, sessionId: data.session_id, revision: data.revision, at: latest };
    void refresh.refresh();
  }

  return {
    activity, committed,
    dispose() {
      disposed = true;
      refresh.dispose();
      clearTimeout(expiry);
      clearInterval(poll);
    },
  };
}
