import { mark, tracing, useIslandTrace } from '@/utils/islandTrace';
import { PageFrame, PageHeader, PageHeaderTabs, PageToolbar } from '@/components/ui/PageFrame';
import { SearchInput } from '@/components/ui/SearchInput';
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { uiLanguage } from '@/i18n';
import { command, query, watchJournal } from '@/services/hostClient';
import { onConnectionStatus } from '@/services/wsService';
import { fishingInstance } from '@/hooks/useFishingOverlaySync';
import { findRunLedger, runSession, sameSnapshot, scheduleSettlement, withReadTimeout } from '@/utils/harvestSnapshot';
import clsx from 'clsx';
import { SelectDropdown } from './ui/SelectDropdown';
import { useStatsTab } from '@/hooks/useStatsTab';
import { TabRail } from './ui/TabRail';
import { ActionMenu, type ActionMenuItem } from './ui/ActionMenu';
import { Button } from './ui/Button';
import { StatusBadge } from './ui/StatusBadge';
import { toast } from 'sonner';
import {
  ArrowLeft,
  Bug,
  Calendar,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Download,
  Eye,
  EyeOff,
  Fish,
  Gauge,
  RefreshCw,
  RotateCcw,
  Shell,
  Sparkles,
  Trash2,
  User,
  UserX,
} from 'lucide-react';
import { useAppStore } from '@/stores/appStore';
import { gameDay, petitServerDayKey } from '@/stores/accountStateStore';
import { HelpTip } from './ui/HelpTip';
import { useIsMobile } from '@/hooks/useIsMobile';
import { useOptionalShell } from '@/components/shell/ShellContext';
import { useExplorationStore } from '@/services/explorationService';
import { isTauri } from '@/utils/paths';
import { calculateCatchRatePct } from '@/utils/fishingStats';
import { matchesPinyinText } from '@/utils/pinyinSearch';
import { matchesHandbookQuery } from '@/utils/handbook';
import { localizedCreatureName } from '@/utils/handbookCreatures';
import { aggregateHourlyFromDays, buildHourlySeries } from '@/utils/fishingDashboard';
import { FishAvatar } from './fishing/FishAvatar';
import { FishingEmptyIllustration, RarityStarPill } from './fishing/FishingCuteDecor';
import { FishingLocationFilterBar } from './fishing/FishingLocationFilterBar';
import { FishingQualityDonutCard } from './fishing/FishingQualityDonutCard';
import { FishingTrendChart } from './fishing/FishingTrendChartCard';
import {
  countUnclassifiedSpecies,
  DEFAULT_FISH_LOCATION_FILTER,
  formatFishLocationTag,
  getFishHabitatInfo,
  isFishLocationFiltered,
  matchesFishLocation,
  resolveFishCreatureId,
  summarizeWaterSpeciesRarity,
  type FishLocationFilter,
} from '@/utils/fishingSpeciesHabitat';
import {
  calcCatchesPerHour,
  FishingReportPanel,
  formatDateTime,
  formatDuration,
  MODE_META,
  RadiantBadge,
  type FishingMode,
  type FishingStatsResponse,
} from './FishingReportPanel';
import {
  countFishMapByRarity,
  getFishRarity,
  raritySortRank,
  type FishRarity,
} from '@/utils/fishRarity';
import {
  buildFishingStatsApiPath,
  buildFishingStatsExportFilename,
  formatFishingAccountOption,
  getSelectedFishingAccountKey,
  localizeFishingAccountLabel,
  rememberSelectedFishingAccountKey,
  resolveClearAccountTarget,
  resolvePreferredAccountKey,
  resolveRemovableUidTarget,
  sortFishingAccounts,
  type FishingClearTarget,
  type RemovableUidTarget,
} from '@/utils/fishingAccounts';
import {
  calcWeightedUnitPrice,
  estimateFishingProfit,
  formatDough,
  formatUnitDough,
  loadFishingProfitSettings,
  lookupFishPriceInfo,
  saveFishingProfitSettings,
  type FishingProfitSettings,
} from '@/utils/fishingProfit';
import { ConfirmDialog } from './ConfirmDialog';
import { FishingProfitCard } from './FishingProfitCard';
import { HarvestOverviewPanel } from './HarvestOverviewPanel';
import { HarvestReportPanel } from './HarvestReportPanel';
import { Segmented } from './ui/Segmented';
import {
  buildHarvestStatsApiPath,
  buildHarvestStatsExportFilename,
  mergeStatsAccounts,
  type HarvestKind,
  type HarvestStatsResponse,
  type StatsReportKind,
} from '@/utils/harvestStats';

const MODE_ORDER: readonly FishingMode[] = ['coastal', 'bazaar_bridge', 'inland_lake', 'spot', 'assist'];
type SpeciesRarityFilter = 'all' | 'rare' | 'gold' | 'purple' | 'radiant';

interface SpeciesFilters {
  query: string;
  sort: 'count' | 'rarity' | 'recent';
  rarity: SpeciesRarityFilter;
  location: FishLocationFilter;
}

const defaultFilters: SpeciesFilters = {
  query: '',
  sort: 'count',
  rarity: 'all',
  location: DEFAULT_FISH_LOCATION_FILTER,
};

const CreatureWorkbenchModal = lazy(async () => {
  const module = await import('./CreatureWorkbenchModal');
  return { default: module.CreatureWorkbenchModal };
});

/** 将带有 `{{value}}` 的整句译文拆成前后两段，便于在数字处插入加粗等元素。 */
function splitAroundValue(text: string): [string, string] {
  const marker = '\u0000';
  const idx = text.indexOf(marker);
  return idx < 0 ? [text, ''] : [text.slice(0, idx), text.slice(idx + marker.length)];
}

function companionDays(firstIso?: string | null, activeDaysCount = 0): number {
  if (!firstIso) return activeDaysCount;
  const start = new Date(firstIso);
  if (Number.isNaN(start.getTime())) return activeDaysCount;
  const diffDays = Math.floor((Date.now() - start.getTime()) / (24 * 3600 * 1000)) + 1;
  return Math.max(1, activeDaysCount, diffDays);
}

export function TaskStatsPage({ onClose }: { onClose: () => void }) {
  const shell = useOptionalShell();
  const isDesktopShell = Boolean(shell);
  const tauriRuntime = isTauri();
  const [todayKey, setTodayKey] = useState(() => petitServerDayKey());
  const anyTaskRunning = useAppStore((state) => state.instances.some((inst) => inst.isRunning));
  const multiAccountStats = useAppStore((state) => state.multiAccountStats ?? true);
  const multiAccountStatsRef = useRef(multiAccountStats);
  multiAccountStatsRef.current = multiAccountStats;
  const assistRunning = useExplorationStore((state) => state.enabled && state.status === 'running');
  const liveActive = anyTaskRunning || assistRunning;
  const taskRun = useAppStore(state => state.instances.some(inst => inst.isRunning)
    ? fishingInstance(state)?.activeRunId : undefined);
  const residentRun = useExplorationStore(state => state.enabled && state.status === 'running' ? state.runId : undefined);

  const [activeTab, setActiveTab] = useStatsTab('view', ['daily', 'overview'], 'daily');
  const [reportKind, setReportKind] = useStatsTab('report', ['fish', 'shore', 'insect'], 'fish');
  const [monthKey, setMonthKey] = useState<string>(() => todayKey.slice(0, 7));
  const [selectedDay, setSelectedDay] = useState<string>(todayKey);
  const [pendingClearTarget, setPendingClearTarget] = useState<
    (FishingClearTarget & { reportKind: StatsReportKind }) | null
  >(null);
  const [pendingRemoveUidTarget, setPendingRemoveUidTarget] = useState<RemovableUidTarget | null>(null);
  const [data, setData] = useState<FishingStatsResponse | null>(null);
  const [harvestData, setHarvestData] = useState<HarvestStatsResponse | null>(null);
  const [selectedAccountKey, setSelectedAccountKey] = useState<string | null>(null);
  const [revealUid, setRevealUid] = useState(false);
  const selectedAccountKeyRef = useRef<string | null>(null);
  const prevMultiAccountStatsRef = useRef(multiAccountStats);
  const manualAccountRef = useRef(false);
  const previousDay = useRef(todayKey);
  useEffect(() => {
    const last = previousDay.current;
    previousDay.current = todayKey;
    if (last !== todayKey && selectedDay === last) {
      setSelectedDay(todayKey);
      setMonthKey(todayKey.slice(0, 7));
    }
  }, [todayKey, selectedDay]);
  const requestSeqRef = useRef(0);

  const [loading, setLoading] = useState(true);
  const [clearing, setClearing] = useState(false);
  const [removingUid, setRemovingUid] = useState(false);
  const [error, setError] = useState('');
  const [harvestError, setHarvestError] = useState('');
  const [filters, setFilters] = useState<Record<StatsReportKind, SpeciesFilters>>({
    fish: defaultFilters, shore: defaultFilters, insect: defaultFilters,
  });
  const {
    query: speciesQuery,
    sort: speciesSort,
    rarity: speciesRarityFilter,
    location: fishLocationFilter,
  } = filters[reportKind];
  const updateFilters = (patch: Partial<SpeciesFilters>) => {
    setFilters(prev => ({ ...prev, [reportKind]: { ...prev[reportKind], ...patch } }));
  };
  const setSpeciesQuery = (query: string) => updateFilters({ query });
  const setSpeciesSort = (sort: SpeciesFilters['sort']) => updateFilters({ sort });
  const setSpeciesRarityFilter = (rarity: SpeciesRarityFilter) => updateFilters({ rarity });
  const setFishLocationFilter = (location: FishLocationFilter) => updateFilters({ location });
  const [overviewHourlyMetric, setOverviewHourlyMetric] = useState<'catches' | 'rate'>('catches');
  const [previewCreatureId, setPreviewCreatureId] = useState<string | null>(null);
  const { t, i18n } = useTranslation();
  const lang = uiLanguage(i18n.language);
  const isMobile = useIsMobile();

  const [profitSettings, setProfitSettings] = useState<FishingProfitSettings>(() =>
    loadFishingProfitSettings(),
  );
  const handleChangeProfitSettings = useCallback((next: FishingProfitSettings) => {
    setProfitSettings(next);
    saveFishingProfitSettings(next);
  }, []);

  const liveRun = taskRun ?? residentRun;
  // Preserve ownership only for the bounded stop reads, never for account selection.
  const settling = useRef<{ run: string; account: string | null } | null>(null);
  const liveRunRef = useRef({ run: liveRun, taskRun });
  liveRunRef.current = { run: liveRun, taskRun };

  const fetchStatsByKey = useCallback(async (accountKey: string | null, candidate = false) => {
    return withReadTimeout(query<FishingStatsResponse>(
      candidate ? 'get_fishing_stats_readonly' : 'get_fishing_stats',
      buildFishingStatsApiPath('/fishing-stats', accountKey), { accountKey },
    ));
  }, []);

  const fetchHarvestStatsByKey = useCallback(async (accountKey: string | null) => {
    return withReadTimeout(query<HarvestStatsResponse>(
      'get_harvest_stats', buildHarvestStatsApiPath('/harvest-stats', accountKey), { accountKey },
    ));
  }, []);

  const foregroundLoadSeqRef = useRef(0);
  // Background notifications never supersede a read, account switch or mutation.
  // Only the latest explicit operation may drain the single pending refresh.
  const background = useRef({ busy: false, pending: false });
  const loadStats = useCallback(
    async function load(silent = false, targetAccountKey?: string | null): Promise<void> {
      const queue = background.current;
      if (silent && targetAccountKey === undefined && queue.busy) {
        mark('stats', 'coalesced');
        queue.pending = true;
        return;
      }
      mark('stats', 'read');
      queue.busy = true;
      queue.pending = false;
      const seq = ++requestSeqRef.current;
      const owner = liveRunRef.current.run;
      const fgSeq = silent ? foregroundLoadSeqRef.current : ++foregroundLoadSeqRef.current;
      if (!silent) setLoading(true);
      try {
        const requestedKey =
          targetAccountKey !== undefined ? targetAccountKey : selectedAccountKeyRef.current;
        const [fishSettled, harvestSettled] = await Promise.allSettled([
          fetchStatsByKey(requestedKey),
          fetchHarvestStatsByKey(requestedKey),
        ]);
        if (seq !== requestSeqRef.current || owner !== liveRunRef.current.run) return;

        let fishRes = fishSettled.status === 'fulfilled' ? fishSettled.value : null;
        let harvestRes = harvestSettled.status === 'fulfilled' ? harvestSettled.value : null;

        if (!fishRes && !harvestRes) {
          if (fishSettled.status === 'rejected') setError(String(fishSettled.reason));
          if (harvestSettled.status === 'rejected') setHarvestError(String(harvestSettled.reason));
          return;
        }
        const mergedAccounts = mergeStatsAccounts(fishRes?.accounts, harvestRes?.accounts);
        const effectiveMultiAccount = multiAccountStatsRef.current;
        const explicit = manualAccountRef.current || targetAccountKey !== undefined;
        const { run: runId, taskRun: activeTask } = liveRunRef.current;
        const day = petitServerDayKey();
        if (!explicit && effectiveMultiAccount && fishRes && runId && activeTask) {
          const valid = () => seq === requestSeqRef.current && runId === liveRunRef.current.run;
          const owned = await withReadTimeout(findRunLedger(fishRes, key => fetchStatsByKey(key, true),
            response => runSession(response.stats.days[day]?.sessions, runId)?.status === 'running', valid));
          if (!valid()) return;
          // Desktop candidate reads return only the requested account.
          if (owned && owned !== fishRes) fishRes = { ...owned, accounts: fishRes.accounts };
        }
        const activeFish = activeTask && runSession(fishRes?.stats.days[day]?.sessions, activeTask);
        const preferredKey = resolvePreferredAccountKey(
          mergedAccounts,
          explicit || !fishRes || !harvestRes ? requestedKey :
            (activeFish && activeFish.status === 'running' ? fishRes.selected_key : null),
          fishRes?.selected_key ?? harvestRes?.selected_key,
          effectiveMultiAccount,
        );

        const refetchFish = fishRes !== null && preferredKey !== fishRes.selected_key;
        const refetchHarvest = harvestRes !== null && preferredKey !== harvestRes.selected_key;
        if (refetchFish || refetchHarvest) {
          const [fishRetry, harvestRetry] = await Promise.allSettled([
            refetchFish ? fetchStatsByKey(preferredKey) : Promise.resolve(fishRes),
            refetchHarvest ? fetchHarvestStatsByKey(preferredKey) : Promise.resolve(harvestRes),
          ]);
          if (seq !== requestSeqRef.current || owner !== liveRunRef.current.run) return;
          fishRes = fishRetry.status === 'fulfilled' ? fishRetry.value : null;
          harvestRes = harvestRetry.status === 'fulfilled' ? harvestRetry.value : null;
          if (fishRetry.status === 'rejected') setError(String(fishRetry.reason));
          if (harvestRetry.status === 'rejected') setHarvestError(String(harvestRetry.reason));
          if (fishRes?.selected_key !== preferredKey && harvestRes?.selected_key !== preferredKey) {
            return;
          }
        }

        const resolvedKey = preferredKey;
        if (fishRes?.selected_key !== resolvedKey) fishRes = null;
        if (harvestRes?.selected_key !== resolvedKey) harvestRes = null;
        if (resolvedKey !== requestedKey) manualAccountRef.current = false;
        selectedAccountKeyRef.current = resolvedKey;
        setSelectedAccountKey(resolvedKey);

        if (fishRes) {
          setData(prev => sameSnapshot(prev, fishRes) ? prev : fishRes);
          setError('');
        } else {
          setData(prev => prev?.selected_key === resolvedKey ? prev : null);
          if (fishSettled.status === 'rejected') setError(String(fishSettled.reason));
        }
        if (harvestRes) {
          setHarvestData(prev => sameSnapshot(prev, harvestRes) ? prev : harvestRes);
          setHarvestError('');
        } else {
          setHarvestData(prev => prev?.selected_key === resolvedKey ? prev : null);
          if (harvestSettled.status === 'rejected') setHarvestError(String(harvestSettled.reason));
        }
      } catch (err) {
        if (seq !== requestSeqRef.current || owner !== liveRunRef.current.run) return;
        setError(String(err));
      } finally {
        if (seq === requestSeqRef.current || (!silent && fgSeq === foregroundLoadSeqRef.current)) {
          setLoading(false);
        }
        if (seq === requestSeqRef.current) {
          queue.busy = false;
          if (queue.pending) void load(true);
        }
      }
    },
    [fetchHarvestStatsByKey, fetchStatsByKey],
  );

  const handleAccountChange = useCallback(
    (nextKey: string) => {
      setPendingClearTarget(null);
      setPendingRemoveUidTarget(null);
      settling.current = null;
      manualAccountRef.current = true;
      setData(null);
      setHarvestData(null);
      selectedAccountKeyRef.current = nextKey;
      setSelectedAccountKey(nextKey);
      // 只记录用户显式选择，加载时自动解析的账号不作为 Bot 的持久回退。
      rememberSelectedFishingAccountKey(nextKey);
      void loadStats(false, nextKey);
    },
    [loadStats],
  );

  const finishMutation = useCallback((seq: number) => {
    if (seq !== requestSeqRef.current) return;
    setLoading(false);
    background.current.busy = false;
    if (background.current.pending) void loadStats(true);
  }, [loadStats]);

  const handleRemoveUid = useCallback(
    async (target: RemovableUidTarget) => {
      const seq = ++requestSeqRef.current;
      background.current.busy = true;
      settling.current = null;
      setRemovingUid(true);
      try {
        const res = await command<{
          fishing: FishingStatsResponse;
          harvest: HarvestStatsResponse;
        }>('delete_stats_account', '/stats-accounts/delete', {
          accountKey: target.key,
        });
        if (seq === requestSeqRef.current) {
          const merged = mergeStatsAccounts(res.fishing?.accounts, res.harvest?.accounts);
          if (getSelectedFishingAccountKey() === target.key) {
            rememberSelectedFishingAccountKey(null);
          }
          const effectiveMulti = multiAccountStatsRef.current;
          const nextKey = resolvePreferredAccountKey(
            merged,
            null,
            res.fishing?.selected_key ?? res.harvest?.selected_key,
            effectiveMulti,
          );
          selectedAccountKeyRef.current = nextKey;
          setSelectedAccountKey(nextKey);
          setData(res.fishing);
          setHarvestData(res.harvest);
          setError('');
          setHarvestError('');
          if (
            (res.fishing && res.fishing.selected_key !== nextKey) ||
            (res.harvest && res.harvest.selected_key !== nextKey)
          ) {
            void loadStats(true, nextKey);
          }
        }
        toast.success(t('stats.page.toast.removedUid', { label: target.label }));
      } catch (err) {
        toast.error(t('stats.page.toast.removeUidFailed', { error: String(err) }));
      } finally {
        finishMutation(seq);
        setRemovingUid(false);
      }
    },
    [finishMutation, loadStats, t],
  );

  const handleClear = useCallback(
    async (target: FishingClearTarget, targetReportKind: StatsReportKind = 'fish') => {
      const seq = ++requestSeqRef.current;
      background.current.busy = true;
      settling.current = null;
      setClearing(true);
      try {
        if (targetReportKind === 'fish') {
          const res = await command<FishingStatsResponse>(
            'clear_fishing_stats',
            buildFishingStatsApiPath('/fishing-stats/clear', target.key),
            { accountKey: target.key },
          );
          if (seq === requestSeqRef.current) {
            selectedAccountKeyRef.current = res.selected_key;
            setSelectedAccountKey(res.selected_key);
            setData(res);
            setError('');
          }
          toast.success(
            target.label && target.isScoped
              ? t('stats.page.toast.clearedScoped.fish', { label: target.label })
              : t('stats.page.toast.cleared.fish'),
          );
        } else {
          const res = await command<HarvestStatsResponse>(
            'clear_harvest_stats',
            buildHarvestStatsApiPath('/harvest-stats/clear', target.key, targetReportKind),
            { accountKey: target.key, kind: targetReportKind },
          );
          if (seq === requestSeqRef.current) {
            setHarvestData(res);
            setHarvestError('');
          }
          toast.success(
            target.label && target.isScoped
              ? t(`stats.page.toast.clearedScoped.${targetReportKind}`, { label: target.label })
              : t(`stats.page.toast.cleared.${targetReportKind}`),
          );
        }
      } catch (err) {
        toast.error(t('stats.page.toast.clearFailed', { error: String(err) }));
      } finally {
        finishMutation(seq);
        setClearing(false);
      }
    },
    [finishMutation, t],
  );

  useEffect(() => {
    let disposed = false;
    void loadStats();
    const refresh = () => { if (!disposed) void loadStats(true); };
    const fishing = watchJournal('fishing-stats-changed', refresh);
    const harvest = watchJournal('harvest-stats-changed', refresh);
    // The WebSocket immediately replays its current status on subscription.
    let offline = false;
    const reconnect = tauriRuntime ? undefined : onConnectionStatus(connected => {
      if (connected && offline) refresh();
      offline = !connected;
    });
    return () => {
      disposed = true;
      requestSeqRef.current++;
      background.current = { busy: false, pending: false };
      fishing();
      harvest();
      reconnect?.();
    };
  }, [loadStats, tauriRuntime]);

  useEffect(() => {
    if (prevMultiAccountStatsRef.current === multiAccountStats) return;
    settling.current = null;
    prevMultiAccountStatsRef.current = multiAccountStats;
    manualAccountRef.current = false;
    const targetKey = multiAccountStats ? null : 'default';
    if (targetKey === null) rememberSelectedFishingAccountKey(null);
    selectedAccountKeyRef.current = targetKey;
    setSelectedAccountKey(targetKey);
    void loadStats(false, targetKey);
  }, [loadStats, multiAccountStats]);

  // An unchanged ledger may skip every React update, including across 06:00.
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>;
    function scheduleReset() {
      const shifted = gameDay();
      const now = shifted.getTime();
      const next = shifted.setUTCHours(24, 0, 0, 0) - now;
      timer = setTimeout(() => {
        const day = petitServerDayKey();
        if (day === todayKey) {
          // Early timer or wall-clock adjustment: no state change will re-arm the effect.
          scheduleReset();
          return;
        }
        setTodayKey(day);
        void loadStats(true);
      }, next);
    }
    scheduleReset();
    return () => clearTimeout(timer);
  }, [todayKey, loadStats]);

  // Let the existing journal queue merge stop retries, polls and commits.
  const previousLive = useRef({ active: liveActive, run: liveRun });
  useEffect(() => {
    const previous = previousLive.current;
    previousLive.current = { active: liveActive, run: liveRun };
    const refresh = () => void loadStats(true);
    const stopped = (previous.active && !liveActive) || (previous.run && !liveRun);
    if (tracing && stopped && previous.run && !liveRun) {
      settling.current = { run: previous.run, account: selectedAccountKeyRef.current };
    }
    if (previous.active !== liveActive || previous.run !== liveRun) refresh();
    const cancel = stopped ? scheduleSettlement(() => { mark('stats', 'recovery'); refresh(); }) : undefined;
    const timer = liveActive ? window.setInterval(() => {
      if (!background.current.busy) { mark('stats', 'recovery'); refresh(); }
    }, 5000) : undefined;
    // Last retry at 1500 ms, plus the bounded read and any queued read.
    const expire = tracing && stopped ? setTimeout(() => { settling.current = null; }, 8000) : undefined;
    return () => {
      clearTimeout(expire);
      settling.current = null;
      cancel?.();
      if (timer !== undefined) window.clearInterval(timer);
    };
  }, [liveActive, liveRun, loadStats]);

  const reportRun = manualAccountRef.current ? undefined : taskRun ?? (
    residentRun && runSession(data?.stats.days[todayKey]?.sessions, residentRun) ? residentRun : undefined
  );
  const traceRun = liveRun ?? previousLive.current.run ?? (
    settling.current?.account === selectedAccountKey ? settling.current?.run : undefined
  );
  const tracedRow = !tracing || !traceRun ? undefined : reportKind === 'fish'
    ? runSession(data?.stats.days[todayKey]?.sessions, traceRun)
    : runSession(harvestData?.stats.kinds[reportKind]?.days?.[todayKey]?.sessions, traceRun);
  useIslandTrace('stats', reportKind, tracedRow?.session_id, tracedRow?.revision);
  const totals = data?.stats?.totals;
  const totalCatches = totals?.total_catches ?? 0;
  const totalCasts = totals?.total_casts ?? 0;
  const totalGold = totals?.total_gold_catches ?? 0;
  const totalRadiant = totals?.total_radiant_catches ?? 0;
  const totalNew = totals?.total_new_catches ?? 0;
  const totalDuration = totals?.total_duration_secs ?? 0;
  const totalSessions = totals?.total_sessions ?? 0;
  const activeDays = totals?.active_days ?? 0;
  const bestCph = totals?.best_catches_per_hour ?? 0;
  const avgCph = calcCatchesPerHour(totalCatches, totalDuration);
  const catchRate = calculateCatchRatePct(totalCatches, totalCasts);
  const goldRate = totalCatches > 0 ? Math.round((totalGold / totalCatches) * 100) : 0;
  const daysWithUser = companionDays(totals?.first_recorded_at, activeDays);

  const allSpeciesRows = useMemo(() => {
    return Object.entries(totals?.fish ?? {}).map(([name, info]) => ({
      name,
      count: info.count ?? 0,
      radiantCount: info.radiant_count ?? 0,
      lastCaughtAt: info.last_caught_at ?? null,
      rarity: getFishRarity(name, info.rarity) as FishRarity,
    }));
  }, [totals?.fish]);

  const raritySummary = useMemo(() => {
    let goldCount = 0;
    let purpleCount = 0;
    let goldSpecies = 0;
    let purpleSpecies = 0;
    for (const item of allSpeciesRows) {
      if (item.rarity === 'gold') {
        goldCount += item.count;
        goldSpecies += 1;
      } else if (item.rarity === 'purple') {
        purpleCount += item.count;
        purpleSpecies += 1;
      }
    }
    return {
      goldCount: Math.max(goldCount, totals?.total_gold_rarity_catches ?? 0),
      purpleCount: Math.max(purpleCount, totals?.total_purple_catches ?? 0),
      goldSpecies,
      purpleSpecies,
    };
  }, [allSpeciesRows, totals?.total_gold_rarity_catches, totals?.total_purple_catches]);

  const unclassifiedOverviewCount = useMemo(
    () => countUnclassifiedSpecies(allSpeciesRows.map((item) => item.name)),
    [allSpeciesRows],
  );

  const waterScopedSpeciesRows = useMemo(
    () =>
      isFishLocationFiltered(fishLocationFilter)
        ? allSpeciesRows.filter((item) => matchesFishLocation(item.name, fishLocationFilter))
        : allSpeciesRows,
    [allSpeciesRows, fishLocationFilter],
  );

  const waterRaritySummary = useMemo(
    () => summarizeWaterSpeciesRarity(waterScopedSpeciesRows),
    [waterScopedSpeciesRows],
  );

  const speciesRows = useMemo(() => {
    const query = speciesQuery.trim().toLowerCase();
    const filtered = waterScopedSpeciesRows.filter((item) => {
      if (speciesRarityFilter === 'rare' && item.rarity === 'normal') return false;
      if (speciesRarityFilter === 'gold' && item.rarity !== 'gold') return false;
      if (speciesRarityFilter === 'purple' && item.rarity !== 'purple') return false;
      if (speciesRarityFilter === 'radiant' && item.radiantCount <= 0) return false;
      if (
        query &&
        !matchesPinyinText(item.name, query) &&
        !matchesHandbookQuery(query, localizedCreatureName(item.name, lang))
      ) {
        return false;
      }
      return true;
    });
    return filtered.sort((a, b) => {
      if (speciesSort === 'rarity') {
        const ra = raritySortRank(a.rarity);
        const rb = raritySortRank(b.rarity);
        if (ra !== rb) return ra - rb;
      } else if (speciesSort === 'recent') {
        const ta = a.lastCaughtAt ?? '';
        const tb = b.lastCaughtAt ?? '';
        if (tb !== ta) return tb.localeCompare(ta);
      }
      return b.count - a.count || a.name.localeCompare(b.name, lang);
    });
  }, [lang, speciesQuery, speciesRarityFilter, speciesSort, waterScopedSpeciesRows]);

  const namedTotal = useMemo(
    () => Object.values(totals?.fish ?? {}).reduce((sum, item) => sum + (item.count ?? 0), 0),
    [totals?.fish],
  );

  const overviewShareDenominator = waterRaritySummary.totalCatches;

  const overviewNormalQuality = Math.max(
    0,
    totalCatches - raritySummary.goldCount - raritySummary.purpleCount,
  );

  const overviewHourlyPoints = useMemo(
    () => buildHourlySeries(aggregateHourlyFromDays(data?.stats?.days)),
    [data?.stats?.days],
  );

  const overviewMaxSpeciesCount = useMemo(
    () => speciesRows.reduce((mx, row) => Math.max(mx, row.count), 1),
    [speciesRows],
  );

  const overviewProfitEstimate = useMemo(() => {
    const fishMap: Record<string, number> = {};
    const rarityMap: Record<string, string> = {};
    const radiantMap: Record<string, number> = {};
    for (const [name, info] of Object.entries(totals?.fish ?? {})) {
      if ((info.count ?? 0) > 0) fishMap[name] = info.count;
      if (info.rarity) rarityMap[name] = info.rarity;
      if ((info.radiant_count ?? 0) > 0) radiantMap[name] = info.radiant_count!;
    }
    return estimateFishingProfit(
      {
        fish: fishMap,
        fishRarity: rarityMap,
        radiantFish: radiantMap,
        unidentifiedCatches: totals?.total_unidentified_catches ?? 0,
        durationSecs: totalDuration,
      },
      profitSettings,
    );
  }, [profitSettings, totalDuration, totals?.fish, totals?.total_unidentified_catches]);

  const modeRarityTotals = useMemo(() => {
    const acc: Record<string, { gold: number; purple: number }> = {};
    for (const dayDoc of Object.values(data?.stats?.days ?? {})) {
      for (const session of dayDoc.sessions ?? []) {
        const mode = String(session.mode || 'spot');
        const bucket = acc[mode] ?? { gold: 0, purple: 0 };
        const rc = countFishMapByRarity(session.fish, session.fish_rarity ?? dayDoc.fish_rarity);
        bucket.gold += Math.max(rc.gold, session.gold_rarity_catches ?? 0);
        bucket.purple += Math.max(rc.purple, session.purple_catches ?? 0);
        acc[mode] = bucket;
      }
    }
    return acc;
  }, [data?.stats?.days]);

  const modeRows = useMemo(() => {
    const map = totals?.by_mode ?? {};
    return MODE_ORDER.filter((mode) => mode !== 'spot' || map.spot?.sessions || modeRarityTotals.spot).map((mode) => {
      const rec = map[mode] ?? {
        sessions: 0,
        completed: 0,
        casts: 0,
        catches: 0,
        gold_catches: 0,
        purple_catches: 0,
        gold_rarity_catches: 0,
        new_catches: 0,
        unidentified_catches: 0,
        eats: 0,
        escaped: 0,
        timeouts: 0,
        duration_secs: 0,
        last_run_at: null,
      };
      const rareCounts = modeRarityTotals[mode] ?? { gold: 0, purple: 0 };
      return {
        mode,
        meta: MODE_META[mode],
        record: rec,
        goldQuality: Math.max(rareCounts.gold, rec.gold_rarity_catches ?? 0),
        purpleQuality: Math.max(rareCounts.purple, rec.purple_catches ?? 0),
        cph: calcCatchesPerHour(rec.catches, rec.duration_secs),
        goldRate: rec.catches > 0 ? Math.round((rec.gold_catches / rec.catches) * 100) : 0,
      };
    });
  }, [modeRarityTotals, totals?.by_mode]);

  const sortedAccounts = useMemo(
    () => sortFishingAccounts(mergeStatsAccounts(data?.accounts, harvestData?.accounts)),
    [data?.accounts, harvestData?.accounts],
  );
  const activeAccountKey =
    selectedAccountKey ?? data?.selected_key ?? harvestData?.selected_key ?? 'default';
  const activeAccount = useMemo(
    () => sortedAccounts.find((acc) => acc.key === activeAccountKey) ?? null,
    [activeAccountKey, sortedAccounts],
  );

  const activeHarvestKind: HarvestKind | null = reportKind === 'fish' ? null : reportKind;
  const shoreLedger = harvestData?.stats?.kinds?.shore;
  const insectLedger = harvestData?.stats?.kinds?.insect;
  const activeHarvestLedger = activeHarvestKind
    ? harvestData?.stats?.kinds?.[activeHarvestKind]
    : undefined;

  const availableDayKeys = useMemo(() => {
    if (reportKind === 'fish') {
      return Object.keys(data?.stats?.days ?? {}).sort();
    }
    return Object.keys(activeHarvestLedger?.days ?? {}).sort();
  }, [activeHarvestLedger?.days, data?.stats?.days, reportKind]);

  const latestRecordedDay = availableDayKeys[availableDayKeys.length - 1];
  const hasAnyStats = availableDayKeys.length > 0 || totalCatches > 0 || totalSessions > 0;

  const clearTarget = useMemo(() => {
    if (reportKind === 'fish') {
      return resolveClearAccountTarget(data, activeAccountKey, revealUid);
    }
    return resolveClearAccountTarget(harvestData, activeAccountKey, revealUid);
  }, [activeAccountKey, data, harvestData, reportKind, revealUid]);

  const removeUidTarget = useMemo(
    () => resolveRemovableUidTarget(data, harvestData, activeAccountKey, revealUid),
    [activeAccountKey, data, harvestData, revealUid],
  );

  // 主应用内的统计页直接以 useAppStore 中的开关为准，避免切换后在异步落盘窗口内被旧磁盘快照卡回单账号模式。
  const effectiveMultiAccount = multiAccountStats;

  const reportBadges = useMemo(() => {
    if (activeTab === 'daily') {
      return {
        fish: data?.stats?.days?.[selectedDay]?.summary?.catches ?? 0,
        shore: shoreLedger?.days?.[selectedDay]?.summary?.catches ?? 0,
        insect: insectLedger?.days?.[selectedDay]?.summary?.catches ?? 0,
      };
    }
    return {
      fish: data?.stats?.totals?.total_catches ?? 0,
      shore: shoreLedger?.totals?.total_catches ?? 0,
      insect: insectLedger?.totals?.total_catches ?? 0,
    };
  }, [activeTab, data?.stats, insectLedger, selectedDay, shoreLedger]);

  const shiftMonth = (base: string, delta: number) => {
    const [y, m] = base.split('-').map(Number);
    const d = new Date(Date.UTC(y, (m || 1) - 1 + delta, 1));
    return d.toISOString().slice(0, 7);
  };
  const formatMonth = (base: string) => {
    const [y, m] = base.split('-').map(Number);
    return t('stats.page.header.month', { year: y, month: m });
  };
  const handleExportJson = () => {
    if (!clearTarget) return;
    const payload =
      reportKind === 'fish'
        ? data?.stats
        : activeHarvestLedger
          ? {
              schema_version: harvestData?.stats?.schema_version ?? 1,
              scope: `harvest_stats:${reportKind}`,
              account_key: harvestData?.stats?.account_key ?? clearTarget.key,
              updated_at: harvestData?.stats?.updated_at ?? null,
              kind: reportKind,
              ...activeHarvestLedger,
            }
          : null;
    if (!payload) return;
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json;charset=utf-8',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download =
      reportKind === 'fish'
        ? buildFishingStatsExportFilename(clearTarget.key, todayKey)
        : buildHarvestStatsExportFilename(reportKind, clearTarget.key, todayKey);
    a.click();
    URL.revokeObjectURL(url);
  };
  const openClearDialog = () => {
    if (!clearTarget) return;
    setPendingClearTarget({ ...clearTarget, reportKind });
  };
  const goToFlows = () => {
    if (shell) shell.navigateRootPage('main');
    else onClose();
  };
  const goToAssist = () => {
    if (shell) shell.navigateRootPage('assist');
  };

  const caughtParts = splitAroundValue(t('stats.page.modes.caught', { value: '\u0000' }));
  const pendingClearKind = pendingClearTarget?.reportKind ?? 'fish';

  const headerMenuItems: ActionMenuItem[] = [
    ...(removeUidTarget
      ? [
          {
            label: t('stats.page.header.removeUid'),
            icon: <UserX className="size-4" />,
            onSelect: () => setPendingRemoveUidTarget(removeUidTarget),
            disabled: removingUid || clearing || loading,
            tone: 'danger' as const,
          },
        ]
      : []),
    {
      label: t('stats.page.header.clearStats'),
      icon: <Trash2 className="size-4" />,
      onSelect: openClearDialog,
      disabled: clearing || loading || !availableDayKeys.length || !clearTarget,
      tone: 'danger' as const,
      separatorBefore: Boolean(removeUidTarget),
    },
  ];

  // 眼睛按钮只在确实渲染了 UID 账号标签时出现：多账号看下拉选项，单账号看当前徽标。
  const showUidToggle =
    sortedAccounts.length > 1
      ? sortedAccounts.some((acc) => acc.uid)
      : Boolean(activeAccount?.uid);

  const reportToolbar = (
    <>
      {/* 报告类型切换条：渔获报告 / 赶海报告 / 捕虫报告 */}
      <PageToolbar className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
        <div className="flex min-w-0 flex-[1_1_620px] flex-col items-start gap-2 sm:flex-row sm:items-center">
          <div className={`flex min-w-0 flex-nowrap items-center gap-2 max-w-full ${
            sortedAccounts.length > 1 || activeAccount?.uid ? '' : 'max-lg:hidden empty:hidden'
          }`}>
            {sortedAccounts.length > 1 ? (
              <SelectDropdown
                ariaLabel={t('stats.page.header.switchAccount')}
                value={activeAccountKey}
                onChange={handleAccountChange}
                align="start"
                minMenuWidth={220}
                title={activeAccount ? formatFishingAccountOption(activeAccount, revealUid) : undefined}
                className="@container w-[176px] max-w-full sm:w-[208px] xl:w-[248px]"
                triggerClassName="!h-8 !rounded-md !border-border-strong !bg-bg-elevated !px-2.5 !text-xs !font-semibold !text-text-primary"
                triggerLeading={<User className="h-3.5 w-3.5 shrink-0 text-accent" />}
                options={sortedAccounts.map((acc) => ({
                  value: acc.key,
                  label: formatFishingAccountOption(acc, revealUid),
                }))}
              />
            ) : (
              activeAccount?.uid && (
                <span className="inline-flex min-w-0 h-8 items-center gap-1.5 rounded-md border border-border bg-bg-elevated px-2.5 text-xs font-medium text-text-secondary tabular-nums">
                  <User className="h-3.5 w-3.5 text-accent" />
                  <span className="truncate">{localizeFishingAccountLabel(activeAccount.key, activeAccount.label, revealUid)}</span>
                </span>
              )
            )}
            {showUidToggle && (
              <Button
                variant="quiet"
                size="sm"
                iconOnly
                icon={revealUid ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                ariaLabel={revealUid ? t('stats.page.header.hideUid') : t('stats.page.header.showUid')}
                tooltip={revealUid ? t('stats.page.header.hideUid') : t('stats.page.header.showUid')}
                onClick={() => setRevealUid((prev) => !prev)}
              />
            )}
            {!effectiveMultiAccount && (
              <StatusBadge tone="neutral" className="hidden lg:inline-flex">{t('stats.page.header.singleAccountMode')}</StatusBadge>
            )}
            {!isMobile && liveActive && (
              <StatusBadge tone="accent" dot className="hidden lg:inline-flex">{t('stats.page.header.liveSyncing')}</StatusBadge>
            )}
          </div>
          {(sortedAccounts.length > 1 || activeAccount?.uid || !effectiveMultiAccount || (!isMobile && liveActive)) && (
            <span aria-hidden="true" className={`hidden h-5 w-px shrink-0 bg-border-strong/70 ${
              sortedAccounts.length > 1 || activeAccount?.uid ? 'sm:inline-block' : 'lg:inline-block'
            }`} />
          )}
          <div className="w-full min-w-0 sm:w-auto sm:min-w-[140px] sm:flex-1">
            <TabRail<StatsReportKind>
              className="mp-rail-sm"
              overflowMode="menu"
              overflowLabel={t('stats.page.reportKinds.label')}
              ariaLabel={t('stats.page.reportKinds.label')}
              activeId={reportKind}
              onSelect={setReportKind}
              layoutKey={`${lang}:${reportBadges.fish}:${reportBadges.shore}:${reportBadges.insect}`}
              testId="stats-report-tab-rail"
              items={([
                { id: 'fish', icon: Fish },
                { id: 'shore', icon: Shell },
                { id: 'insect', icon: Bug },
              ] as const).map(({ id, icon: Icon }) => {
                const count = reportBadges[id];
                return {
                  id,
                  content: (
                    <>
                      <Icon className="h-3.5 w-3.5 shrink-0" />
                      <span>{t(`stats.page.reportKinds.${id}`)}</span>
                      {count > 0 && (
                        <span className="text-xs font-medium tabular-nums text-text-muted">
                          {count.toLocaleString(lang)}
                        </span>
                      )}
                    </>
                  ),
                };
              })}
            />
          </div>
          {!isMobile && reportKind !== 'fish' && (
            <span className="hidden shrink-0 lg:inline-flex">
              <HelpTip alwaysVisible content={t('stats.page.reportKinds.harvestHint')} />
            </span>
          )}
        </div>
        <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1.5 sm:gap-2">
          {activeTab === 'daily' && (
            <div className="inline-flex h-8 items-center gap-1 rounded-md border border-border bg-bg-elevated px-1 shadow-[var(--mp-shadow-ctrl)]">
              <button
                type="button"
                onClick={() => setMonthKey((prev) => shiftMonth(prev, -1))}
                aria-label={t('stats.page.header.prevMonth')}
                className="w-6 h-6 rounded-xs inline-flex items-center justify-center text-text-secondary hover:bg-bg-hover"
              >
                <ChevronLeft className="h-3.5 w-3.5" />
              </button>
              <span className="inline-flex items-center gap-1.5 px-1.5 text-reading font-semibold tabular-nums text-text-primary whitespace-nowrap">
                <Calendar className="h-3.5 w-3.5 text-text-muted" />
                <span>{formatMonth(monthKey)}</span>
              </span>
              <button
                type="button"
                onClick={() => setMonthKey((prev) => shiftMonth(prev, 1))}
                aria-label={t('stats.page.header.nextMonth')}
                className="w-6 h-6 rounded-xs inline-flex items-center justify-center text-text-secondary hover:bg-bg-hover"
              >
                <ChevronRight className="h-3.5 w-3.5" />
              </button>
            </div>
          )}
          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            {activeTab === 'daily' && (
              <>
                <Button
                  variant="quiet"
                  size="sm"
                  icon={<Calendar className="h-3.5 w-3.5" />}
                  tooltip={t('stats.page.header.today')}
                  collapseLabel
                  onClick={() => {
                    setMonthKey(todayKey.slice(0, 7));
                    setSelectedDay(todayKey);
                  }}
                >
                  {t('stats.page.header.today')}
                </Button>
                {latestRecordedDay && latestRecordedDay !== selectedDay && (
                  <Button
                    variant="quiet"
                    size="sm"
                    className="hidden xl:inline-flex"
                    onClick={() => {
                      setMonthKey(latestRecordedDay.slice(0, 7));
                      setSelectedDay(latestRecordedDay);
                    }}
                  >
                    {t('stats.page.header.latestRecord')}
                  </Button>
                )}
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<Download className="h-3.5 w-3.5" />}
                  collapseLabel
                  tooltip={t(`stats.page.export.${reportKind}`)}
                  onClick={handleExportJson}
                  disabled={loading || !availableDayKeys.length || !clearTarget}
                >
                  {t('stats.page.header.export')}
                </Button>
              </>
            )}
            <Button
              variant="quiet"
              size="sm"
              iconOnly
              icon={<RefreshCw className={clsx('h-3.5 w-3.5', loading && 'animate-spin')} />}
              ariaLabel={t('stats.page.header.refresh')}
              tooltip={t('stats.page.header.refresh')}
              disabled={loading}
              onClick={() => void loadStats()}
            />
            <ActionMenu label={t('common.more', '更多')} size="sm" items={headerMenuItems} />
          </div>
        </div>
      </PageToolbar>

    </>
  );

  return (
    <PageFrame scrollKey={`${reportKind}:${activeTab}`} className="mp-stats-layout">
      <PageHeader
        title={t('redesign.nav.statistics')}
        leading={
          !isDesktopShell ? (
            <Button
              variant="quiet"
              iconOnly
              icon={<ArrowLeft className="size-4" />}
              ariaLabel={t('stats.page.header.back')}
              tooltip={t('stats.page.header.back')}
              onClick={onClose}
            />
          ) : undefined
        }
        navigation={
          <PageHeaderTabs
            overflowLabel={t('common.more')}
            ariaLabel={t('stats.page.tabs.label')}
            activeId={activeTab}
            items={[
              { id: 'daily', content: t('stats.page.tabs.daily') },
              { id: 'overview', content: t('stats.page.tabs.overview') },
            ]}
            layoutKey={`${t('stats.page.tabs.daily')}|${t('stats.page.tabs.overview')}`}
            onSelect={setActiveTab}
          />
        }
      />
      {reportToolbar}

      {/* 主滚动区域 */}
      <div className="mp-stats-scroll grow shrink-0 px-3 py-3 md:px-6 md:py-5 flex flex-col">
        {activeTab === 'daily' ? (
          reportKind === 'fish' ? (
            <FishingReportPanel
              key={activeAccountKey}
              data={data}
              runId={reportRun}
              expectedAccountKey={activeAccountKey}
              loading={loading}
              error={error}
              onRefresh={() => void loadStats()}
              onClear={(target) => handleClear(target, 'fish')}
              clearing={clearing}
              monthKey={monthKey}
              onMonthKeyChange={setMonthKey}
              selectedDay={selectedDay}
              onSelectedDayChange={setSelectedDay}
              hideToolbar
              onNavigateFlows={goToFlows}
              onNavigateAssist={goToAssist}
              canOpenAssist={tauriRuntime}
              profitSettings={profitSettings}
              onChangeProfitSettings={handleChangeProfitSettings}
            />
          ) : (
            <HarvestReportPanel
              key={`${reportKind}:${activeAccountKey}`}
              kind={reportKind}
              ledger={activeHarvestLedger}
              loading={loading}
              error={harvestError}
              monthKey={monthKey}
              selectedDay={selectedDay}
              onSelectedDayChange={setSelectedDay}
              onNavigateAssist={goToAssist}
              canOpenAssist={tauriRuntime}
              profitSettings={profitSettings}
              onChangeProfitSettings={handleChangeProfitSettings}
            />
          )
        ) : reportKind !== 'fish' ? (
          <HarvestOverviewPanel
            kind={reportKind}
            ledger={activeHarvestLedger}
            loading={loading}
            hasData={Boolean(harvestData)}
            availableDaysCount={availableDayKeys.length}
            speciesQuery={speciesQuery}
            onSpeciesQueryChange={setSpeciesQuery}
            speciesRarityFilter={speciesRarityFilter}
            onSpeciesRarityFilterChange={setSpeciesRarityFilter}
            speciesSort={speciesSort}
            onSpeciesSortChange={setSpeciesSort}
            profitSettings={profitSettings}
            onChangeProfitSettings={handleChangeProfitSettings}
            canOpenAssist={tauriRuntime}
            onNavigateAssist={goToAssist}
          />
        ) : (
          <div className="w-full flex flex-col gap-4 shrink-0 lg:flex-1 lg:min-h-0">
            {/* 4 张核心 KPI 白卡（柔和星布谷地风格 + 轻图标徽章） */}
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4 shrink-0">
              <div className="mp-card mp-fish-card mp-fish-kpi p-3.5 sm:p-4 flex flex-col justify-between gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-text-secondary">{t('stats.page.kpi.catches.title')}</span>
                  <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl mp-accent-tint">
                    <Fish className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                </div>
                <div className="text-xl sm:text-2xl font-bold leading-7 tabular-nums text-text-primary flex items-baseline gap-1">
                  <span>{totalCatches.toLocaleString(lang)}</span>
                  <span className="text-reading font-medium text-text-secondary">{t('stats.page.kpi.catches.unit')}</span>
                </div>
                <div className="flex flex-wrap items-center gap-x-1.5 text-xs text-text-muted tabular-nums">
                  <span className="font-semibold mp-rarity-gold">
                    {t('stats.page.rarity.goldCount', { value: raritySummary.goldCount.toLocaleString(lang) })}
                  </span>
                  <span>·</span>
                  <span className="font-semibold mp-rarity-purple">
                    {t('stats.page.rarity.purpleCount', { value: raritySummary.purpleCount.toLocaleString(lang) })}
                  </span>
                  <span>·</span>
                  <span className="font-semibold mp-rarity-radiant">
                    {t('stats.page.rarity.radiantCount', { value: totalRadiant.toLocaleString(lang) })}
                  </span>
                  {totalGold > 0 && (
                    <>
                      <span>·</span>
                      <span>
                        {t('stats.page.rarity.goldEdgeCount', { value: totalGold.toLocaleString(lang), rate: goldRate })}
                      </span>
                    </>
                  )}
                  {totalNew > 0 && (
                    <>
                      <span>·</span>
                      <span>{t('stats.page.kpi.catches.newEntries', { value: totalNew })}</span>
                    </>
                  )}
                </div>
              </div>

              <div className="mp-card mp-fish-card mp-fish-kpi p-3.5 sm:p-4 flex flex-col justify-between gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-text-secondary">{t('stats.page.kpi.duration.title')}</span>
                  <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl mp-accent-tint">
                    <Clock3 className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                </div>
                <div className="text-lg sm:text-2xl font-bold leading-6 sm:leading-7 tabular-nums text-text-primary">
                  {formatDuration(totalDuration)}
                </div>
                <div className="text-xs text-text-muted tabular-nums">
                  {avgCph > 0
                    ? bestCph > 0
                      ? t('stats.page.kpi.duration.efficiency', { avg: avgCph, best: bestCph })
                      : t('stats.page.kpi.duration.efficiencyNoBest', { avg: avgCph })
                    : t('stats.page.kpi.duration.efficiency', { avg: 0, best: 0 })}
                </div>
              </div>

              <div className="mp-card mp-fish-card mp-fish-kpi p-3.5 sm:p-4 flex flex-col justify-between gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-text-secondary">{t('stats.page.kpi.sessions.title')}</span>
                  <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl mp-accent-tint">
                    <Gauge className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                </div>
                <div className="text-xl sm:text-2xl font-bold leading-7 tabular-nums text-text-primary flex items-baseline gap-1">
                  <span>{totalSessions.toLocaleString(lang)}</span>
                  <span className="text-reading font-medium text-text-secondary">{t('stats.page.kpi.sessions.unit')}</span>
                </div>
                <div className="text-xs text-text-muted tabular-nums">
                  {activeDays > 0
                    ? t('stats.page.kpi.sessions.detail', { days: daysWithUser, active: activeDays, rate: catchRate })
                    : t('stats.page.kpi.sessions.detail', { days: 0, active: 0, rate: 0 })}
                </div>
              </div>

              <div className="mp-card mp-fish-card mp-fish-kpi p-3.5 sm:p-4 flex flex-col justify-between gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-text-secondary">{t('stats.page.kpi.species.title')}</span>
                  <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl mp-accent-tint">
                    <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                </div>
                <div className="text-xl sm:text-2xl font-bold leading-7 tabular-nums text-text-primary flex items-baseline gap-1">
                  <span>{Object.keys(totals?.fish ?? {}).length}</span>
                  <span className="text-reading font-medium text-text-secondary">{t('stats.page.kpi.species.unit')}</span>
                </div>
                <div className="flex flex-wrap items-center gap-x-1.5 text-xs text-text-muted tabular-nums">
                  <span className="font-semibold mp-rarity-gold">
                    {t('stats.page.kpi.species.gold', { value: raritySummary.goldSpecies })}
                  </span>
                  <span>·</span>
                  <span className="font-semibold mp-rarity-purple">
                    {t('stats.page.kpi.species.purple', { value: raritySummary.purpleSpecies })}
                  </span>
                  <span>·</span>
                  <span>{t('stats.page.kpi.species.identified', { value: namedTotal.toLocaleString(lang) })}</span>
                </div>
              </div>
            </div>

            {!loading && !hasAnyStats ? (
              <section className="mp-card mp-fish-card mp-fish-empty flex-1 min-h-72 flex flex-col items-center justify-center text-center gap-3.5 p-8">
                <FishingEmptyIllustration />
                <div className="space-y-1.5 max-w-[460px]">
                  <h2 className="text-base font-bold text-text-primary text-balance">{t('stats.page.empty.title')}</h2>
                  <p className="text-xs font-medium text-accent">{t('stats.fishing.dashboard.empty.cuteSubtitle')}</p>
                  <p className="text-reading leading-5 text-text-muted text-pretty">
                    {t('stats.page.empty.desc')}
                  </p>
                </div>
                <div className="flex flex-wrap items-center justify-center gap-2 pt-1">
                  <button type="button" onClick={goToFlows} className="mp-btn mp-btn-sm mp-btn-primary">
                    {t('stats.page.empty.goFlows')}
                  </button>
                  {tauriRuntime && (
                    <button type="button" onClick={goToAssist} className="mp-btn mp-btn-sm">
                      {t('stats.page.empty.openAssist')}
                    </button>
                  )}
                </div>
              </section>
            ) : (
              <>
                {/* 历史可视化图表行：全周期时段效率图 + 品质与星级占比环形图 */}
                <div className="grid grid-cols-1 gap-4 xl:grid-cols-12 shrink-0">
                  <section className="mp-card mp-fish-card xl:col-span-7 flex flex-col min-w-0">
                    <div className="mp-card-head flex-wrap">
                      <div className="flex items-center gap-2 min-w-0">
                        <h2 className="mp-card-title truncate">
                          {t('stats.fishing.dashboard.chart.hourlyTitle')}
                        </h2>
                        <span className="hidden sm:inline text-xs text-text-muted shrink-0">
                          {t('stats.fishing.dashboard.chart.hintHourly')}
                        </span>
                      </div>
                    </div>
                    <FishingTrendChart
                      mode="hourly"
                      trendPoints={[]}
                      hourlyPoints={overviewHourlyPoints}
                      metric="catches"
                      onMetricChange={() => {}}
                      hourlyMetric={overviewHourlyMetric}
                      onHourlyMetricChange={setOverviewHourlyMetric}
                    />
                  </section>

                  <FishingQualityDonutCard
                    className="xl:col-span-5"
                    gold={raritySummary.goldCount}
                    purple={raritySummary.purpleCount}
                    normal={overviewNormalQuality}
                    radiant={totalRadiant}
                    totalCatches={totalCatches}
                    starWeights={profitSettings.starWeights}
                  />
                </div>

                {/* 累计收益估算白卡 */}
                <FishingProfitCard
                  title={t('stats.page.profit.title')}
                  estimate={overviewProfitEstimate}
                  settings={profitSettings}
                  onChangeSettings={handleChangeProfitSettings}
                  emptyHint={t('stats.page.profit.emptyHint')}
                />

                {/* 全周期鱼种排行榜白卡（配鱼类游戏素材图标 + 品质星级徽章 + 分布进度条） */}
                <section className="mp-card mp-fish-card flex flex-col shrink-0">
                  <div className="mp-card-head flex-wrap">
                    <h2 className="mp-card-title">{t('stats.page.ranking.title')}</h2>
                    <div className="flex flex-wrap items-center gap-2 min-w-0 w-full sm:w-auto">
                      <SearchInput
                        className="w-full sm:w-44"
                        type="text"
                        value={speciesQuery}
                        onChange={setSpeciesQuery}
                        placeholder={t('stats.page.ranking.searchPlaceholder')}
                      />
                      <Segmented
                        semantic="toggle"
                        ariaLabel={t('stats.page.ranking.rarityFilter')}
                        value={speciesRarityFilter}
                        onChange={setSpeciesRarityFilter}
                        options={
                          [
                            { value: 'all', label: t('stats.page.ranking.filterAll') },
                            { value: 'rare', label: t('stats.page.ranking.filterRare') },
                            { value: 'gold', label: t('stats.page.rarity.gold') },
                            { value: 'purple', label: t('stats.page.rarity.purple') },
                            { value: 'radiant', label: t('stats.page.ranking.filterRadiant') },
                          ] as const
                        }
                      />
                      <Segmented
                        semantic="toggle"
                        ariaLabel={t('stats.page.ranking.sortLabel')}
                        value={speciesSort}
                        onChange={setSpeciesSort}
                        options={
                          [
                            { value: 'count', label: t('stats.page.ranking.sortCount') },
                            { value: 'rarity', label: t('stats.page.ranking.sortRarity') },
                            { value: 'recent', label: t('stats.page.ranking.sortRecent') },
                          ] as const
                        }
                      />
                    </div>
                  </div>

                  {(allSpeciesRows.length > 0 || isFishLocationFiltered(fishLocationFilter)) && (
                    <div className="border-b border-border bg-bg-canvas/45 px-4 py-3">
                      <FishingLocationFilterBar
                        value={fishLocationFilter}
                        onChange={setFishLocationFilter}
                        summary={waterRaritySummary}
                        unclassifiedCount={unclassifiedOverviewCount}
                      />
                    </div>
                  )}

                  {loading && !data ? (
                    <div className="py-10 text-center text-sm text-text-muted">{t('stats.page.ranking.loading')}</div>
                  ) : speciesRows.length === 0 ? (
                    <div className="flex flex-col items-center justify-center gap-2 p-8 text-center text-xs text-text-muted">
                      <span>
                        {isFishLocationFiltered(fishLocationFilter) &&
                        !speciesQuery &&
                        speciesRarityFilter === 'all'
                          ? t('stats.fishing.locationFilter.emptyMatch')
                          : speciesQuery || speciesRarityFilter !== 'all' || isFishLocationFiltered(fishLocationFilter)
                            ? t('stats.page.ranking.noMatch')
                            : t('stats.page.ranking.noData')}
                      </span>
                      {isFishLocationFiltered(fishLocationFilter) && (
                        <button
                          type="button"
                          onClick={() => setFishLocationFilter(DEFAULT_FISH_LOCATION_FILTER)}
                          className="mp-btn mp-btn-sm mp-btn-ghost"
                        >
                          <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>{t('stats.fishing.locationFilter.reset')}</span>
                        </button>
                      )}
                    </div>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="mp-table table-fixed w-full min-w-[600px]">
                        <colgroup>
                          <col className="w-[34%]" />
                          <col className="w-[18%]" />
                          <col className="w-[24%]" />
                          <col className="w-[24%]" />
                        </colgroup>
                        <thead>
                          <tr>
                            <th className="!pl-4">{t('stats.page.ranking.colName')}</th>
                            <th>{t('stats.page.ranking.colRarity')}</th>
                            <th className="r">{t('stats.page.ranking.colCount')}</th>
                            <th className="r !pr-4">{t('stats.page.ranking.colLastCaught')}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {speciesRows.map((row) => {
                            const sharePct =
                              overviewShareDenominator > 0
                                ? Math.round((row.count / overviewShareDenominator) * 1000) / 10
                                : 0;
                            const barPct = Math.max(
                              5,
                              Math.round((row.count / Math.max(1, overviewMaxSpeciesCount)) * 100),
                            );
                            const locationTag = formatFishLocationTag(getFishHabitatInfo(row.name), t);
                            const locationTip = t('stats.fishing.locationFilter.locationTooltip', {
                              location: locationTag,
                            });
                            const priceInfo = lookupFishPriceInfo(row.name, row.rarity);
                            const unitWeighted = priceInfo
                              ? calcWeightedUnitPrice(priceInfo.sellPrices, profitSettings.starWeights)
                              : null;
                            const displayName = localizedCreatureName(row.name, lang);
                            const creatureId = resolveFishCreatureId(row.name);
                            const rowPriceTitle = priceInfo && unitWeighted !== null
                              ? `${t('stats.page.ranking.priceTitle', {
                                  name: displayName,
                                  unit: formatUnitDough(unitWeighted),
                                  p1: priceInfo.sellPrices[0],
                                  p2: priceInfo.sellPrices[1],
                                  p3: priceInfo.sellPrices[2],
                                  total: formatDough(unitWeighted * row.count),
                                })}\n${locationTip}`
                              : locationTip;
                            const barTone =
                              row.rarity === 'gold'
                                ? 'bg-amber-400'
                                : row.rarity === 'purple'
                                  ? 'bg-purple-400'
                                  : 'bg-sky-400';
                            return (
                              <tr key={row.name} data-mp-tooltip={rowPriceTitle}>
                                <td className="!pl-4">
                                  {creatureId ? (
                                    <button
                                      type="button"
                                      onClick={() => setPreviewCreatureId(creatureId)}
                                      className="inline-flex max-w-full items-center gap-2.5 font-medium text-text-primary hover:text-accent text-left transition-colors"
                                    >
                                      <FishAvatar name={row.name} rarity={row.rarity} size={28} />
                                      <span className="min-w-0 flex flex-col">
                                        <span className="inline-flex items-center gap-1.5 min-w-0">
                                          <span className="truncate">{displayName}</span>
                                          <RadiantBadge count={row.radiantCount} />
                                        </span>
                                        <span className="truncate text-caption font-normal text-text-muted">
                                          {locationTag}
                                        </span>
                                      </span>
                                    </button>
                                  ) : (
                                    <span className="inline-flex max-w-full items-center gap-2.5 font-medium text-text-primary">
                                      <FishAvatar name={row.name} rarity={row.rarity} size={28} />
                                      <span className="min-w-0 flex flex-col">
                                        <span className="inline-flex items-center gap-1.5 min-w-0">
                                          <span className="truncate">{displayName}</span>
                                          <RadiantBadge count={row.radiantCount} />
                                        </span>
                                        <span className="truncate text-caption font-normal text-text-muted">
                                          {locationTag}
                                        </span>
                                      </span>
                                    </span>
                                  )}
                                </td>
                                <td>
                                  <RarityStarPill rarity={row.rarity} />
                                </td>
                                <td className="r tabular-nums">
                                  <div className="flex flex-col items-end gap-1">
                                    <div>
                                      <span className="font-semibold text-text-primary">
                                        {row.count.toLocaleString(lang)}
                                      </span>
                                      <span className="inline-block w-12 text-xs text-text-muted ml-2">
                                        {sharePct}%
                                      </span>
                                    </div>
                                    <div
                                      className="h-1 w-24 overflow-hidden rounded-full bg-bg-panel"
                                      aria-hidden="true"
                                    >
                                      <div
                                        className={clsx('h-full rounded-full', barTone)}
                                        style={{ width: `${barPct}%` }}
                                      />
                                    </div>
                                  </div>
                                </td>
                                <td className="r !pr-4 font-mono text-xs text-text-muted tabular-nums">
                                  {formatDateTime(row.lastCaughtAt)}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>

                {/* 分模式效率对比 */}
                <section className="mp-card mp-fish-card shrink-0">
                  <div className="mp-card-head flex-wrap">
                    <h2 className="mp-card-title">{t('stats.page.modes.title')}</h2>
                    {totals?.first_recorded_at && (
                      <span className="text-xs text-text-muted tabular-nums">
                        {t('stats.page.modes.firstRecorded', { time: formatDateTime(totals.first_recorded_at) })}
                      </span>
                    )}
                  </div>

                  <div className="divide-y divide-border">
                    {modeRows.map(
                      ({ mode, meta, record, goldQuality, purpleQuality, cph, goldRate: modeGoldRate }) => (
                        <div
                          key={mode}
                          className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-sm"
                        >
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="mp-pill mp-pill-accent">{meta.shortLabel}</span>
                              <span className="font-medium text-text-primary">{meta.label}</span>
                              <span className="mp-pill mp-pill-neutral">{t('stats.page.modes.sessions', { value: record.sessions })}</span>
                            </div>
                            <p className="mt-1 text-xs text-text-muted">{meta.desc}</p>
                          </div>
                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs tabular-nums text-text-secondary">
                            <span>
                              {caughtParts[0]}
                              <strong className="font-semibold text-text-primary">
                                {record.catches.toLocaleString(lang)}
                              </strong>
                              {caughtParts[1]}
                            </span>
                            {goldQuality > 0 && (
                              <span className="font-semibold mp-rarity-gold">
                                {t('stats.page.rarity.goldCount', { value: goldQuality.toLocaleString(lang) })}
                              </span>
                            )}
                            {purpleQuality > 0 && (
                              <span className="font-semibold mp-rarity-purple">
                                {t('stats.page.rarity.purpleCount', { value: purpleQuality.toLocaleString(lang) })}
                              </span>
                            )}
                            {(record.radiant_catches ?? 0) > 0 && (
                              <span className="font-semibold mp-rarity-radiant">
                                {t('stats.page.rarity.radiantCount', { value: record.radiant_catches!.toLocaleString(lang) })}
                              </span>
                            )}
                            {record.gold_catches > 0 && (
                              <span>
                                {t('stats.page.rarity.goldEdgeCount', { value: record.gold_catches, rate: modeGoldRate })}
                              </span>
                            )}
                            {cph > 0 && <span>{t('stats.page.modes.perHour', { value: cph })}</span>}
                            <span>{t('stats.page.modes.duration', { value: formatDuration(record.duration_secs) })}</span>
                            <span className="text-text-muted">
                              {t('stats.page.modes.lastRun', { time: formatDateTime(record.last_run_at) })}
                            </span>
                          </div>
                        </div>
                      ),
                    )}
                  </div>
                </section>
              </>
            )}
          </div>
        )}
      </div>

      {previewCreatureId && (
        <Suspense fallback={null}>
          <CreatureWorkbenchModal
            key={previewCreatureId}
            open
            variant="modal"
            initialCreatureId={previewCreatureId}
            onClose={() => setPreviewCreatureId(null)}
          />
        </Suspense>
      )}

      <ConfirmDialog
        open={pendingClearTarget !== null}
        title={t(`stats.page.clear.title.${pendingClearKind}`)}
        message={
          pendingClearTarget?.isScoped && pendingClearTarget.label
            ? t(`stats.page.clear.message.${pendingClearKind}Scoped`, { label: pendingClearTarget.label })
            : t(`stats.page.clear.message.${pendingClearKind}All`)
        }
        confirmText={t('stats.page.clear.confirm')}
        cancelText={t('stats.page.clear.cancel')}
        destructive
        onConfirm={() => {
          const target = pendingClearTarget;
          setPendingClearTarget(null);
          if (target) {
            void handleClear(target, target.reportKind);
          }
        }}
        onCancel={() => setPendingClearTarget(null)}
      />

      <ConfirmDialog
        open={pendingRemoveUidTarget !== null}
        title={t('stats.page.removeUid.title')}
        message={t('stats.page.removeUid.message', {
          label: pendingRemoveUidTarget?.label ?? '',
        })}
        confirmText={t('stats.page.removeUid.confirm')}
        cancelText={t('stats.page.removeUid.cancel')}
        destructive
        onConfirm={() => {
          const target = pendingRemoveUidTarget;
          setPendingRemoveUidTarget(null);
          if (target) {
            void handleRemoveUid(target);
          }
        }}
        onCancel={() => setPendingRemoveUidTarget(null)}
      />
    </PageFrame>
  );
}
