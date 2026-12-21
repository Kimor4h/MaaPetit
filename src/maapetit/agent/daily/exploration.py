"""Resident assist loop for 《星布谷地》(Petit Planet), starting with auto-dialogue.

Design follows MaaNikki's resident exploration architecture:
- Uses `ForegroundSession.coalesce_stop_queries()` and `background_observation()` so
  switching away from the game never triggers focus-loss popups or steals focus.
- Runs on a lightweight `PeriodicSchedule` (0.20s foreground / 0.50s background
  when idle, temporarily boosting to 0.05s foreground / 0.10s background once
  dialogue triggers until the dialogue bubble disappears).
- Detects 《星布谷地》's exact dialogue bubble (warm cream interior + text +
  top-right `”` watermark), pauses immediately whenever right-side charcoal
  dialogue choice pills or the bottom 3-dot waiting indicator (`○ ○ ○`) are
  present, and advances both:
  1. Ready lines (bouncing cream/gold teardrop), and
  2. Typing-in-progress lines (no bottom indicator yet) to speed up text reveal.
"""
from __future__ import annotations

import random
import time as wall_time
from typing import TYPE_CHECKING

import cv2
import numpy as np

from maapetit.agent.client_events import confirmed, trace_now
from maapetit.agent.img_types import F32Array, Frame, I16Array
from maapetit.agent.client_config import node_action_params
from maapetit.agent.daily.catalog import DEFAULT_DIALOGUE_CHOICE_BLACKLIST
from maapetit.agent.daily.runtime import RESOURCE, Runtime
from maapetit.agent.game_keys import Binding
from maapetit.agent.game_view import (
    DisplayProfile,
    GameFrameSizeError,
    panel_roi,
    require_game_frame,
    scale_bottom_anchored_roi,
)
from maapetit.agent.mouse_guard import has_unmodified_key_down, is_any_key_down
from maapetit.agent.navigation.beacon_nav import VK_LSHIFT, sprint_button_state
from maapetit.agent.navigation.controller import ForegroundInput, scroll_controller, swipe_controller
from maapetit.agent.navigation.models import GameWindowClosed
from maapetit.agent.scheduling import PeriodicSchedule
from maapetit.agent.task_control import TaskStopped, active_session
from maapetit.agent.vision import anisotropic_scale
from maapetit.agent.daily.exploration_detectors import (
    BUBBLE_INTERIOR_ROI,
    QUOTE_ROI,
    CHOICE_ROI,
    ARROW_ROI,
    DOTS_ROI,
    MIN_BUBBLE_CREAM_RATIO,
    MIN_BUBBLE_TEXT_RATIO,
    QUOTE_SQ_THRESHOLD,
    QUOTE_CC_THRESHOLD,
    ARROW_SQ_THRESHOLD,
    ARROW_CC_THRESHOLD,
    DOTS_SQ_THRESHOLD,
    DOTS_CC_THRESHOLD,
    INTERACT_F_ROI,
    DIALOGUE_INTERACT_F_ROI,
    PICKUP_PILL_X,
    PICKUP_PILL_W,
    INTERACT_F_CC_THRESHOLD,
    INTERACT_F_SQ_THRESHOLD,
    DIALOGUE_INTERACT_F_SQ_THRESHOLD,
    PICKUP_TEXT_CC_THRESHOLD,
    PICKUP_TEXT_SQ_THRESHOLD,
    PICKUP_LABEL_PICK,
    PICKUP_LABEL_HARVEST,
    PICKUP_LABEL_SNOWBALL,
    PICKUP_LABEL_OPEN,
    DEFAULT_PICKUP_EXACT_LABELS,
    _KEYWORD_SPLIT_RE,
    _PICKUP_SEP_RE,
    _CHOICE_NORM_RE,
    _normalize_pickup_text,
    _normalize_choice_text,
    parse_pickup_keywords,
    parse_dialogue_choice_keywords,
    match_dialogue_choice_blacklist,
    choice_menu_roi,
    _AssistFrameCache,
    _ChoiceMenuCache,
    PickupHit,
    PickupDetector,
    DialogueHit,
    DialogueDetector,
    _BubbleTextSig,
)

if TYPE_CHECKING:
    from maapetit.agent.claim_assist import CollectionAssistVision
    from maapetit.agent.coastal_vision import CoastalVision
    from maapetit.agent.cooking_vision import CookingVision
    from maapetit.agent.crafting_vision import CraftingVision
    from maapetit.agent.fishing_vision import FishingVision
    from maapetit.agent.stamina import FoodVision
    from maapetit.agent.rhythm_audio_runtime import RhythmAudioRuntime
    from maapetit.agent.rhythm_song_card import SongCardReader
    from maapetit.agent.rhythm_vision import RhythmVision
    from maapetit.agent.tongs_vision import BugNetVision, TongsVision


AUTO_JUMP_PROMPT_MISSING_STREAK_REQUIRED = 2


class Exploration(Runtime):
    """Resident assist runner invoked by `MaaPetit_Exploration`."""

    # Unified harmonic polling grid (0.10s base + 0.035s coalescing) keeps IPC
    # screencaps capped at <=10 Hz when idle even when all assist toggles are enabled.
    # Once auto-dialogue triggers, it temporarily boosts to a harmonic 0.05s (fg) / 0.10s (bg)
    # burst cadence until the dialogue bubble disappears.
    COALESCE_WINDOW = 0.035
    FOREGROUND_INTERVAL = 0.20
    BACKGROUND_INTERVAL = 0.50
    DIALOGUE_ACTIVE_INTERVAL = 0.05
    DIALOGUE_ACTIVE_BG_INTERVAL = 0.10
    DIALOGUE_BURST_GRACE = 0.35
    PICKUP_INTERVAL = 0.20
    PICKUP_COOLDOWN = 0.24
    FISHING_INTERVAL = 0.10
    FISHING_COOLDOWN = 0.80
    AUTO_EAT_INTERVAL = 0.60
    AUTO_EAT_COOLDOWN = 4.20
    AUTO_JUMP_INTERVAL = 0.10
    AUTO_JUMP_COOLDOWN = 0.55
    AUTO_SPRINT_INTERVAL = 0.20
    AUTO_SPRINT_COOLDOWN = 1.80
    AUTO_CATCH_INTERVAL = 0.10
    AUTO_CATCH_COOLDOWN = 0.75
    AUTO_BUG_INTERVAL = 0.10
    AUTO_BUG_COOLDOWN = 0.75
    RHYTHM_INTERVAL = 0.10
    RHYTHM_COOLDOWN = 2.0
    COOKING_INTERVAL = 0.20
    COOKING_MENU_INTERVAL = 0.10
    COOKING_ARMED_INTERVAL = 0.05
    COOKING_COOLDOWN = 0.40
    COOKING_SKIP_COOLDOWN = 0.18
    COOKING_STAGE2_COOLDOWN = 0.10
    COOKING_STAGE2_BG_COOLDOWN = 0.25
    COOKING_MENU_ARM_WINDOW = 8.0
    COOKING_POST_SKIP_WINDOW = 10.0
    CRAFTING_INTERVAL = 0.20
    CRAFTING_MENU_INTERVAL = 0.10
    CRAFTING_ARMED_INTERVAL = 0.08
    CRAFTING_COOLDOWN = 0.40
    CRAFTING_SKIP_COOLDOWN = 0.18
    CRAFTING_MENU_ARM_WINDOW = 10.0
    CRAFTING_POST_SKIP_WINDOW = 8.0
    FOOTPRINTS_INTERVAL = 0.60
    FOOTPRINTS_COOLDOWN = 1.60
    ENCYCLOPEDIA_INTERVAL = 0.60
    ENCYCLOPEDIA_COOLDOWN = 1.60
    HARVEST_STATS_INTERVAL = 0.25
    HARVEST_STATS_COOLDOWN = 0.25
    TYPING_COOLDOWN = 0.12
    TEARDROP_COOLDOWN = 0.14
    CHOICE_COOLDOWN = 0.16
    SAME_TEARDROP_RETRY_GUARD = 0.45
    SAME_CHOICE_RETRY_GUARD = 0.48
    PICKUP_MODES = ("tap", "hold", "step_forward")
    PICKUP_MODE_LABELS = {
        "tap": "点按拾取",
        "hold": "长按拾取",
        "step_forward": "向前一步拾取",
    }
    PICKUP_HOLD_SECONDS = 0.65
    PICKUP_STEP_FORWARD_SECONDS = 0.22
    PICKUP_STEP_SETTLE_SECONDS = 0.06

    def __init__(self, context):
        super().__init__(context)
        self._detector = DialogueDetector(
            vertical_scale_fn=lambda: self.capture_vertical_scale,
            horizontal_scale_fn=lambda: self.capture_horizontal_scale,
        )
        self._pickup = PickupDetector(
            horizontal_scale_fn=lambda: self.capture_horizontal_scale,
        )
        self._fishing_vision: FishingVision | None = None
        self._food_vision: FoodVision | None = None
        self._tongs_vision: TongsVision | None = None
        self._bug_vision: BugNetVision | None = None
        self._rhythm_vision: RhythmVision | None = None
        self._rhythm_song_card: SongCardReader | None = None
        self._cooking_vision: CookingVision | None = None
        self._crafting_vision: CraftingVision | None = None
        self._collection_vision: CollectionAssistVision | None = None
        self._tool_tab_tpl: Frame | None = None
        self._scaled_tool_tab_tpl: dict[float, Frame] = {}
        self._last_frame_size_error: str | None = None
        self._coastal_reticle_checked: bool = False
        self._coastal_reticle_vision: CoastalVision | None = None

    @staticmethod
    def _bubble_text_sig(
        frame: Frame,
        vertical_scale: float = 1.0,
        horizontal_scale: float = 1.0,
    ) -> _BubbleTextSig | None:
        """Compute a fade- and bounce-scale-invariant ink signature inside the dialogue bubble.

        Measuring BGR deviation from the bubble's own cream median and normalizing
        peak ink contrast prevents alpha-fading closing bubbles from looking like new
        text to `_bubble_text_changed`, while a tight text-bbox normalized ink vector
        prevents the closing spring/bounce scale animation (~2-3% zoom + 1-4px shift)
        from masquerading as a newly typed line.
        """
        if frame.ndim != 3 or frame.shape[0] < 720 or frame.shape[1] < 1280:
            return None
        x, y, w, h = panel_roi(
            scale_bottom_anchored_roi((370, 540, 530, 128), vertical_scale),
            horizontal_scale,
        )
        crop = frame[y : y + h, x : x + w]
        bg = np.median(crop[::4, ::4].reshape(-1, 3), axis=0).astype(np.int16)
        ink = np.max(np.abs(crop.astype(np.int16) - bg), axis=2)
        ink_clean = np.maximum(0, ink - 30).astype(np.float32)
        small = cv2.resize(ink_clean, (64, 16), interpolation=cv2.INTER_AREA)
        peak = float(small.max())
        if peak < 2.0:
            grid = np.zeros((16, 64), dtype=np.int16)
        else:
            grid = np.rint(np.clip(small / peak, 0.0, 1.0) * 255.0).astype(np.int16)

        bbox_grid: F32Array | None = None
        bbox_w = 0
        bbox_h = 0
        ink_peak = float(ink_clean.max())
        if ink_peak >= 12.0:
            ys, xs = np.where(ink_clean >= max(10.0, ink_peak * 0.15))
            if ys.size >= 12:
                x0, x1 = int(xs.min()), int(xs.max())
                y0, y1 = int(ys.min()), int(ys.max())
                bbox_w = x1 - x0 + 1
                bbox_h = y1 - y0 + 1
                patch = ink_clean[y0 : y1 + 1, x0 : x1 + 1]
                vec = cv2.resize(patch, (48, 16), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
                vec = vec - float(vec.mean())
                norm = float(np.linalg.norm(vec))
                if norm > 1e-5:
                    bbox_grid = vec / norm

        return _BubbleTextSig(grid=grid, bbox_grid=bbox_grid, bbox_w=bbox_w, bbox_h=bbox_h)

    @staticmethod
    def _sig_changed(prev: I16Array, curr: I16Array) -> bool:
        return float(np.abs(prev - curr).mean()) >= 3.5

    @staticmethod
    def _bubble_text_changed(
        prev: _BubbleTextSig | I16Array | None,
        curr: _BubbleTextSig | I16Array | None,
    ) -> bool:
        """Detect text changes inside the opaque cream bubble, including short 1-line pages.

        A single short line occupies only ~1.5-2.5% of the bubble interior, so replacing
        Page 1 with a different 1-line Page 2 can produce a whole-box mean diff of ~2.5
        (< 3.5) while still shifting dozens of local grid cells sharply (>= 12 gray levels).
        Meanwhile, a closing bubble's uniform bounce/scale animation shifts strokes across
        fixed grid cells without changing the text itself; comparing tight text-bbox
        normalized ink vectors filters out small isotropic scales while keeping typing
        reveals and page turns immediately sensitive.
        """
        if prev is None or curr is None:
            return True
        prev_grid = prev.grid if isinstance(prev, _BubbleTextSig) else prev
        curr_grid = curr.grid if isinstance(curr, _BubbleTextSig) else curr
        diff = np.abs(prev_grid - curr_grid)
        if float(diff.mean()) < 3.5 and int(np.count_nonzero(diff >= 12)) < 6:
            return False
        if (
            isinstance(prev, _BubbleTextSig)
            and isinstance(curr, _BubbleTextSig)
            and prev.bbox_grid is not None
            and curr.bbox_grid is not None
            and prev.bbox_w > 0
            and prev.bbox_h > 0
        ):
            sx = curr.bbox_w / float(prev.bbox_w)
            sy = curr.bbox_h / float(prev.bbox_h)
            if 0.92 <= sx <= 1.08 and 0.92 <= sy <= 1.08 and abs(sx - sy) <= 0.05:
                if float(np.dot(prev.bbox_grid, curr.bbox_grid)) >= 0.95:
                    return False
        return True

    @classmethod
    def _dialogue_poll_interval(
        cls,
        *,
        foreground: bool,
        can_bg_capture: bool,
        burst_active: bool,
    ) -> float:
        if burst_active:
            if foreground:
                return cls.DIALOGUE_ACTIVE_INTERVAL
            if can_bg_capture:
                return cls.DIALOGUE_ACTIVE_BG_INTERVAL
        return cls.FOREGROUND_INTERVAL if foreground else cls.BACKGROUND_INTERVAL

    def _feature_enabled(self, node: str, default: bool = True) -> bool:
        params = node_action_params(self.context, node)
        return bool(params.get("value", default))

    def _open_rhythm_audio(self) -> RhythmAudioRuntime | None:
        """Start the game audio capture for audio rhythm charts; ``None`` means use vision."""
        try:
            from maapetit.agent.game_audio import window_process_id
            from maapetit.agent.navigation.controller import is_win32_controller_info
            from maapetit.agent.rhythm_audio_runtime import RhythmAudioRuntime

            info = self.controller.info
            # Record only the game when its window is known; otherwise the playback device.
            pid = window_process_id(info["hwnd"]) if is_win32_controller_info(info) else None
            runtime = RhythmAudioRuntime(pid)
            started = runtime.start(lambda: self.stopped)
        except TaskStopped:
            raise
        except Exception as exc:
            self.log(f"节奏挑战：音频采集初始化失败（{exc}），本次使用视觉识别。")
            return None
        if not started:
            runtime.stop()
            if not self.stopped:
                self.log(f"节奏挑战：音频采集不可用（{runtime.error or '未知错误'}），本次使用视觉识别。")
            return None
        source = "游戏进程" if runtime.capture.source == "process" else "系统播放设备"
        self.log(f"节奏挑战：音频识别已启用（采集{source}的声音）。", detail=True)
        return runtime

    def _open_rhythm_song_card(self) -> SongCardReader | None:
        """The reader of the song card shown before each song; ``None`` means every chart."""
        try:
            from maapetit.agent.rhythm_charts import load_library
            from maapetit.agent.rhythm_song_card import SongCardReader

            reader = SongCardReader(load_library(), vertical_scale_fn=lambda: self.capture_vertical_scale)
        except TaskStopped:
            raise
        except Exception as exc:
            self.log(f"节奏挑战：曲目识别初始化失败（{exc}），将按全部谱面识别。")
            return None
        if not reader.ready:
            self.log("缺少节奏挑战曲目模板（resource/image/rhythm/song_card_header.png），将按全部谱面识别。")
            return None
        return reader

    def _read_rhythm_song_card(self, frame: Frame, frame_ts: float, audio: RhythmAudioRuntime) -> None:
        """Read the song card if this frame shows it or its sound was just heard."""
        reader = self._rhythm_song_card
        if reader is None:
            return
        try:
            cue = audio.song_card_cue()
            if cue is not None:
                reader.note_cue(cue)
            card = reader.poll(frame, frame_ts, self.ocr)
        except TaskStopped:
            raise
        except Exception as exc:
            self._rhythm_song_card = None
            self.log(f"节奏挑战：曲目识别出错（{exc}），之后按全部谱面识别。")
            return
        if card is not None:
            self.log(f"节奏挑战：读到本场曲目「{card.label}」。", detail=True)

    def _choice_mode(self) -> str:
        params = node_action_params(self.context, "MaaPetit_Assist_DialogueChoice")
        mode = str(params.get("mode", "first")).strip().lower()
        return mode if mode in {"first", "single", "pause"} else "first"

    def _choice_blacklist_config(self) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
        params = node_action_params(self.context, "MaaPetit_Assist_DialogueChoice")
        skip_npc_menu = bool(params.get("skip_npc_menu", True))
        custom_blacklist = parse_dialogue_choice_keywords(params.get("blacklist", ""))
        combined = parse_dialogue_choice_keywords((
            *(DEFAULT_DIALOGUE_CHOICE_BLACKLIST if skip_npc_menu else ()),
            *custom_blacklist,
        ))
        return (skip_npc_menu, custom_blacklist, combined)

    @staticmethod
    def _choice_menu_sig(
        frame: Frame,
        roi: tuple[int, int, int, int],
    ) -> I16Array | None:
        if frame.ndim != 3:
            return None
        rx, ry, rw, rh = roi
        if rw <= 0 or rh <= 0 or frame.shape[0] < ry + rh or frame.shape[1] < rx + rw:
            return None
        crop = frame[ry : ry + rh, rx : rx + rw]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (48, 32), interpolation=cv2.INTER_AREA).astype(np.int16)

    @staticmethod
    def _choice_boxes_settled(
        prev_boxes: tuple[tuple[int, int, int, int], ...] | None,
        curr_boxes: tuple[tuple[int, int, int, int], ...],
        *,
        tol: int = 4,
    ) -> bool:
        """Return True when consecutive polls observe the same pill count and stable geometry."""
        if not prev_boxes or len(prev_boxes) != len(curr_boxes):
            return False
        for a, b in zip(prev_boxes, curr_boxes):
            if (
                abs(a[0] - b[0]) > tol
                or abs(a[1] - b[1]) > tol
                or abs(a[2] - b[2]) > tol
                or abs(a[3] - b[3]) > tol
            ):
                return False
        return True

    def _should_skip_choice_menu(
        self,
        frame: Frame,
        hit: DialogueHit,
        blacklist: tuple[str, ...],
        cache: _ChoiceMenuCache,
    ) -> tuple[bool, str | None]:
        """Pause auto-selection when any visible dialogue choice hits the blacklist.

        Caches the OCR decision per visual signature of the choice capsule region so a paused
        neighbor/NPC menu incurs only one OCR call instead of running OCR every poll tick.
        """
        if not blacklist:
            return (False, None)
        boxes = hit.choice_boxes if hit.choice_boxes else ((hit.box,) if hit.box is not None else ())
        menu_roi = choice_menu_roi(boxes)
        sig = self._choice_menu_sig(frame, menu_roi)
        cached_sig = cache.sig
        empty_streak = cache.empty_streak
        if (
            sig is not None
            and cached_sig is not None
            and empty_streak == 0
            and not self._sig_changed(cached_sig, sig)
        ):
            return (cache.matched is not None, cache.matched)

        ocr_hits = self.ocr(roi=menu_roi, frame=frame)
        texts = [h.text for h in ocr_hits if h.text.strip()]
        if not texts:
            next_empty = empty_streak + 1
            if next_empty < 2:
                # Choice capsules can appear 1 tick before text finishes fading in; wait 1 poll.
                cache.empty_streak = next_empty
                return (True, None)
            cache.sig = sig
            cache.matched = None
            cache.empty_streak = 0
            return (False, None)

        matched = match_dialogue_choice_blacklist(texts, blacklist)
        cache.sig = sig
        cache.matched = matched
        cache.empty_streak = 0
        return (matched is not None, matched)

    def _assist_pause(self, seconds: float) -> bool:
        deadline = wall_time.monotonic() + max(0.0, float(seconds))
        while True:
            if self.stopped:
                return False
            if self._input is not None and not self._input.window_alive():
                raise GameWindowClosed("连接的游戏窗口已经关闭，请重新连接。")
            remaining = deadline - wall_time.monotonic()
            if remaining <= 0:
                return True
            wall_time.sleep(min(0.05, remaining))

    def _capture_assist(self):
        self.frame_viewport = None
        job = self.controller.post_screencap()
        job.wait()
        if not job.succeeded:
            return None
        frame = self.controller.cached_image
        if frame is None or not frame.size:
            return None
        try:
            viewport = require_game_frame(frame, self.display_profile)
        except GameFrameSizeError as error:
            message = str(error)
            if message != self._last_frame_size_error:
                self._last_frame_size_error = message
                self.log(message)
            return None
        self._last_frame_size_error = None
        self.frame_viewport = viewport
        session = active_session()
        self._viewport_generation = session.generation if session is not None else None
        return viewport.normalize(frame)

    def _advance_dialogue(self, adapter: ForegroundInput, foreground: bool, *, prefer_bg_click: bool = False) -> bool:
        binding = self.game_keys.get("skip")
        if binding.kind == "mouse":
            if foreground:
                return adapter.click_mouse(binding.code, seconds=0.04)
            if binding.code == 0:
                return self._click_point(adapter, (640, 620), foreground=False, seconds=0.06)
            return False
        # Foreground uses native Maa key input (zero cursor movement).
        if foreground:
            return bool(self.controller.post_click_key(binding.code).wait().succeeded)
        # Background dialogue: prefer invisible window-scoped key first; fall back to
        # borrowed-cursor click on the dialogue bubble only if the key stops advancing.
        if prefer_bg_click:
            return self._click_point(adapter, (640, 620), foreground=False, seconds=0.06)
        return adapter.click_window_key(binding.code, self._assist_pause, seconds=0.06)

    def _click_choice(self, adapter: ForegroundInput, box: tuple[int, int, int, int], foreground: bool) -> bool:
        x, y, w, h = box
        return self._click_point(adapter, (x + w // 2, y + h // 2), foreground)

    def _click_point(
        self, adapter: ForegroundInput, point: tuple[int, int], foreground: bool, *, seconds: float = 0.05,
    ) -> bool:
        viewport = self._input_viewport()
        cx, cy = viewport.to_capture(*point)
        if foreground:
            return bool(self.controller.post_click(cx, cy).wait().succeeded)
        return adapter.click_window_pos(cx, cy, self._assist_pause, seconds=seconds, ref_size=viewport.frame_size)

    def _click_point_restore_cursor(
        self, adapter: ForegroundInput, point: tuple[int, int], foreground: bool, *, seconds: float = 0.04,
    ) -> bool:
        """Click a safe screen point and immediately restore the user's cursor position."""
        viewport = self._input_viewport()
        cx, cy = viewport.to_capture(*point)
        if not foreground:
            return adapter.click_window_pos(cx, cy, self._assist_pause, seconds=seconds, ref_size=viewport.frame_size)
        with adapter.restore_cursor():
            return bool(self.controller.post_click(cx, cy).wait().succeeded)

    def _press_escape(self, adapter: ForegroundInput, foreground: bool) -> bool:
        if foreground:
            return bool(self.controller.post_click_key(27).wait().succeeded)
        return adapter.click_window_key(27, self._assist_pause, seconds=0.06)

    def _load_tool_tab_template(self) -> Frame | None:
        if self._tool_tab_tpl is not None:
            return self._tool_tab_tpl
        path = RESOURCE / "image" / "fishing" / "tool_tab.png"
        if not path.is_file():
            return None
        raw = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
        if raw is not None and raw.ndim == 3:
            self._tool_tab_tpl = np.ascontiguousarray(raw)
        return self._tool_tab_tpl

    def _scaled_tool_tab_template(self, scale: float) -> Frame | None:
        """Cache the horizontally squeezed fallback Tab template per capture scale."""
        tpl = self._tool_tab_tpl
        if tpl is None:
            return None
        key = round(min(1.0, max(0.4, float(scale))), 3)
        if key >= 0.999:
            return tpl
        cached = self._scaled_tool_tab_tpl.get(key)
        if cached is None:
            cached = np.ascontiguousarray(anisotropic_scale(tpl, scale_x=key))
            self._scaled_tool_tab_tpl[key] = cached
        return cached

    def _is_tab_hud_visible(self, frame: Frame) -> bool | None:
        """Fast (<0.08ms) check for whether the 3D idle HUD (`Tab` tool badge) is visible.

        Returns True/False when the template is loaded, or None when unavailable.
        """
        if frame.ndim != 3 or frame.shape[0] < 630 or frame.shape[1] < 1265:
            return None
        if self._fishing_vision is not None and self._fishing_vision.tool_tab_ready:
            return self._fishing_vision.is_tool_visible(frame)
        scale = self.capture_horizontal_scale
        tpl = self._scaled_tool_tab_template(scale)
        if tpl is None:
            return None
        from maapetit.agent.fishing_vision import (
            TOOL_TAB_CC_THRESHOLD, TOOL_TAB_ROI, TOOL_TAB_SQ_THRESHOLD, tool_tab_match_scores,
        )
        from maapetit.agent.game_view import hud_roi

        cc, sq = tool_tab_match_scores(frame, tpl, roi=hud_roi(TOOL_TAB_ROI, scale))
        return cc >= TOOL_TAB_CC_THRESHOLD and sq >= TOOL_TAB_SQ_THRESHOLD

    def _is_auto_eat_hud_clear(self, frame: Frame, *, tab_visible: bool | None) -> bool:
        """确认常驻自动吃食物按 Z 前既未在使用工具（含抛竿），也未打开大地图/来电/菜单等界面。"""
        if tab_visible is False:
            return False
        from maapetit.agent.fishing_vision import is_cast_line_active
        from maapetit.agent.ui_overlays import (
            has_blocking_popup_cue,
            detect_incoming_call_popup,
            is_map_overlay_frame,
        )

        fv = self._fishing_vision
        if fv is not None:
            if is_cast_line_active(fv, frame):
                return False
            if fv.rod_action_ready and fv.is_fishing_rod_active(frame):
                return False
        if (
            is_map_overlay_frame(frame)
            or detect_incoming_call_popup(frame) is not None
            or has_blocking_popup_cue(frame)
        ):
            return False
        return not (
            self._detector.ready and self._detector.detect(frame, include_waiting=True) is not None
        )

    def _assist_click(self, adapter: ForegroundInput, x: int, y: int, post_delay: float = 0.65) -> bool:
        if self.stopped or not adapter.foreground():
            return False
        ok = self._click_point(adapter, (x, y), True)
        if ok and post_delay > 0:
            self._assist_pause(post_delay)
        return ok

    def _assist_press_key(self, adapter: ForegroundInput, key: int, post_delay: float = 0.65) -> bool:
        if self.stopped or not adapter.foreground():
            return False
        code = int(key)
        ok = (
            self._press_escape(adapter, True)
            if code == 27
            else bool(self.controller.post_click_key(code).wait().succeeded)
        )
        if ok and post_delay > 0:
            self._assist_pause(post_delay)
        return ok

    def _assist_swipe(
        self,
        adapter: ForegroundInput,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 160,
        post_delay: float = 0.25,
        *,
        end_hold_ms: int = 300,
    ) -> bool:
        if self.stopped or not adapter.foreground():
            return False
        viewport = self._input_viewport()
        ok = swipe_controller(
            self.controller,
            viewport.to_capture(x1, y1),
            viewport.to_capture(x2, y2),
            duration_ms=max(80, int(duration_ms)),
            end_hold_ms=max(0, int(end_hold_ms)),
            stopped=lambda: self.stopped,
            ready=adapter.foreground,
            sleep_fn=self._assist_pause,
            release_fallback=lambda: adapter.force_release_mouse(0),
        )
        if ok and post_delay > 0:
            self._assist_pause(post_delay)
        return ok

    def _assist_scroll(
        self,
        adapter: ForegroundInput,
        x: int,
        y: int,
        dy: int = -120,
        steps: int = 4,
        post_delay: float = 0.25,
    ) -> bool:
        if self.stopped or not adapter.foreground():
            return False
        sx, sy = self._input_viewport().to_capture(x, y)
        ok = scroll_controller(
            self.controller,
            sx,
            sy,
            0,
            int(dy),
            steps=max(1, int(steps)),
            stopped=lambda: self.stopped,
            ready=adapter.foreground,
            sleep_fn=self._assist_pause,
        )
        if ok and post_delay > 0:
            self._assist_pause(post_delay)
        return ok

    def _tap_binding(self, adapter: ForegroundInput, binding: Binding) -> bool:
        if binding.kind == "mouse":
            return adapter.click_mouse(binding.code, seconds=0.04)
        return bool(self.controller.post_click_key(binding.code).wait().succeeded)

    def _hold_binding_interruptible(
        self,
        adapter: ForegroundInput,
        binding: Binding,
        seconds: float,
    ) -> bool:
        if binding.kind == "mouse":
            return adapter.click_mouse(binding.code, seconds=min(max(float(seconds), 0.01), 1.0))
        code = binding.code
        if code in adapter.held:
            return False
        adapter.held.add(code)
        pressed = False
        try:
            pressed = bool(self.controller.post_key_down(code).wait().succeeded)
            if not pressed:
                return False
            deadline = wall_time.monotonic() + max(0.0, float(seconds))
            while not self.stopped and adapter.foreground():
                remaining = deadline - wall_time.monotonic()
                if remaining <= 0:
                    break
                self._assist_pause(min(0.05, remaining))
        finally:
            adapter.release_key(code, strict=True)
        return pressed

    def _pickup_mode(self) -> str:
        params = node_action_params(self.context, "MaaPetit_Assist_PickupFilter")
        mode = str(params.get("mode", "tap")).strip().lower()
        return mode if mode in self.PICKUP_MODES else "tap"

    def _trigger_pickup(
        self,
        adapter: ForegroundInput,
        foreground: bool,
        mode: str = "tap",
    ) -> bool:
        # 3D world interact (`F`) requires foreground focus in 《星布谷地》.
        if not foreground:
            return False
        binding = self.game_keys.get("interact")
        if mode == "hold":
            return self._hold_binding_interruptible(adapter, binding, self.PICKUP_HOLD_SECONDS)
        if mode == "step_forward":
            acted = self._hold_binding_interruptible(adapter, binding, self.PICKUP_HOLD_SECONDS)
            if not acted or self.stopped or not adapter.foreground():
                return acted
            forward = self.game_keys.get("forward")
            can_step_forward = (
                is_any_key_down((forward.code,)) is False
                if forward.kind == "key"
                else True
            )
            if can_step_forward:
                self._hold_binding_interruptible(adapter, forward, self.PICKUP_STEP_FORWARD_SECONDS)
            if not self.stopped and adapter.foreground():
                self._assist_pause(self.PICKUP_STEP_SETTLE_SECONDS)
                if not self.stopped and adapter.foreground():
                    self._hold_binding_interruptible(adapter, binding, self.PICKUP_HOLD_SECONDS)
            return True
        return self._tap_binding(adapter, binding)

    def _run_auto_reel(self, adapter: ForegroundInput, vision: FishingVision):
        """Reel a hooked fish with initial lift hold, red-line pulsing, and background support."""
        from maapetit.agent.coastal_vision import CoastalVision, detect_runtime_reticle
        from maapetit.agent.fishing_vision import run_reel_loop

        detect_reticle = None
        if not self._coastal_reticle_checked:
            self._coastal_reticle_checked = True
            self._coastal_reticle_vision = None
            try:
                cv_inst = CoastalVision()
                if cv_inst.reticle_ready:
                    self._coastal_reticle_vision = cv_inst
            except Exception:
                self._coastal_reticle_vision = None
        reticle_vision = self._coastal_reticle_vision
        if reticle_vision is not None:
            detect_reticle = lambda frame, v=reticle_vision: detect_runtime_reticle(v, self, frame)

        return run_reel_loop(
            adapter,
            vision,
            capture_frame=self._capture_assist,
            sleep_fn=self._assist_pause,
            is_stopped=lambda: self.stopped,
            now_fn=wall_time.monotonic,
            detect_dialogue=self._detector.detect if self._detector.ready else None,
            detect_reticle=detect_reticle,
            reel_timeout=45.0,
            allow_background=not adapter.capture_requires_foreground,
            horizontal_scale=self.capture_horizontal_scale,
        )

    def _pickup_filter_config(self) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        params = node_action_params(self.context, "MaaPetit_Assist_PickupFilter")
        allow_pick = bool(params.get("allow_pick", True))
        allow_harvest = bool(params.get("allow_harvest", False))
        if "allow_snowball" in params:
            allow_snowball = bool(params.get("allow_snowball", False))
        else:
            # Backward compatibility for configs saved with legacy skip_snowball.
            allow_snowball = not bool(params.get("skip_snowball", True))
        allow_open = bool(params.get("allow_open", False))
        exact_labels: list[str] = []
        if allow_pick:
            exact_labels.append(PICKUP_LABEL_PICK)
        if allow_harvest:
            exact_labels.append(PICKUP_LABEL_HARVEST)
        if allow_snowball:
            exact_labels.append(PICKUP_LABEL_SNOWBALL)
        if allow_open:
            exact_labels.append(PICKUP_LABEL_OPEN)
        blacklist = parse_pickup_keywords(params.get("blacklist", ""))
        extra_whitelist = parse_pickup_keywords(params.get("whitelist", ""))
        return (tuple(exact_labels), blacklist, extra_whitelist)

    def run_assist(self) -> bool:
        dialogue_on = self._feature_enabled("MaaPetit_Assist_Dialogue", True)
        pickup_on = self._feature_enabled("MaaPetit_Assist_Pickup", False)
        fishing_on = self._feature_enabled("MaaPetit_Assist_Fishing", False)
        auto_eat_on = self._feature_enabled("MaaPetit_Assist_AutoEat", False)
        auto_jump_on = self._feature_enabled("MaaPetit_Assist_AutoJump", False)
        auto_sprint_on = self._feature_enabled("MaaPetit_Assist_AutoSprint", False)
        auto_catch_on = self._feature_enabled("MaaPetit_Assist_AutoCatch", False)
        auto_bug_on = self._feature_enabled("MaaPetit_Assist_AutoBug", False)
        rhythm_on = self._feature_enabled("MaaPetit_Assist_Rhythm", False)
        rhythm_audio_on = rhythm_on and self._feature_enabled("MaaPetit_Assist_Rhythm_Audio", True)
        cooking_on = self._feature_enabled("MaaPetit_Assist_Cooking", False)
        crafting_on = self._feature_enabled("MaaPetit_Assist_Crafting", False)
        footprints_on = self._feature_enabled("MaaPetit_Assist_Footprints", False)
        encyclopedia_on = self._feature_enabled("MaaPetit_Assist_Encyclopedia", False)
        harvest_stats_on = self._feature_enabled("MaaPetit_Assist_HarvestStats", True)
        if not any((
            dialogue_on,
            pickup_on,
            fishing_on,
            auto_eat_on,
            auto_jump_on,
            auto_sprint_on,
            auto_catch_on,
            auto_bug_on,
            rhythm_on,
            cooking_on,
            crafting_on,
            footprints_on,
            encyclopedia_on,
            harvest_stats_on,
        )):
            self.log("未开启任何辅助功能，常驻助手已退出。")
            return True
        if dialogue_on and not self._detector.ready:
            self.log("缺少自动对话识别模板（resource/image/dialogue/），自动对话将跳过。")
            dialogue_on = False
        pickup_mode = "tap"
        if pickup_on:
            if not self._pickup.ready:
                self.log("缺少自动拾取识别模板（resource/image/exploration/），自动拾取将跳过。")
                pickup_on = False
            else:
                pickup_mode = self._pickup_mode()
                exact_labels, blacklist, extra_whitelist = self._pickup_filter_config()
                self._pickup.configure_filter(
                    exact_labels=exact_labels,
                    blacklist=blacklist,
                    extra_whitelist=extra_whitelist,
                )
                if not exact_labels and not extra_whitelist:
                    self.log("自动拾取未启用任何子开关或自定义白名单，将跳过。")
                    pickup_on = False
        if fishing_on:
            from maapetit.agent.fishing_vision import FishingVision
            self._fishing_vision = FishingVision(
                fullscreen=self.display_profile == DisplayProfile.FULLSCREEN,
                horizontal_scale_fn=lambda: self.capture_horizontal_scale,
            )
            if not self._fishing_vision.bite_ready:
                self.log("缺少咬钩图标模板（resource/image/fishing/bite_icon.png），自动提竿将跳过。")
                fishing_on = False
        if auto_eat_on:
            from maapetit.agent.stamina import FoodVision, StaminaService
            self._food_vision = FoodVision(runtime=self)
            if not self._food_vision.ready:
                self.log("缺少食物状态识别模板（resource/image/exploration/food_*.png），自动吃食物将跳过。")
                auto_eat_on = False
        if auto_jump_on:
            from maapetit.agent.jump_vision import has_jump_prompt
        else:
            has_jump_prompt = None
        extract_yellow_candidates = None
        if auto_catch_on:
            from maapetit.agent.tongs_vision import TongsVision, extract_yellow_catch_candidates
            extract_yellow_candidates = extract_yellow_catch_candidates
            self._tongs_vision = TongsVision()
            if not self._tongs_vision.ready:
                self.log("缺少赶海识别模板（resource/image/exploration/tongs_catch_icon.png），自动赶海将跳过。")
                auto_catch_on = False
        if auto_bug_on:
            from maapetit.agent.tongs_vision import BugNetVision, extract_yellow_catch_candidates
            extract_yellow_candidates = extract_yellow_catch_candidates
            self._bug_vision = BugNetVision()
            if not self._bug_vision.ready:
                self.log("缺少捕虫识别模板（resource/image/exploration/bug_catch_icon.png），自动捕虫将跳过。")
                auto_bug_on = False
        if rhythm_on:
            from maapetit.agent.rhythm_vision import RhythmVision, run_rhythm_session
            self._rhythm_vision = RhythmVision(vertical_scale_fn=lambda: self.capture_vertical_scale)
            if not self._rhythm_vision.ready:
                self.log("缺少节奏挑战识别模板（resource/image/rhythm/），自动节奏挑战将跳过。")
                rhythm_on = False
            elif rhythm_audio_on:
                self._rhythm_song_card = self._open_rhythm_song_card()
        else:
            run_rhythm_session = None
        cook_ctrl = None
        cook_continue_pt = (590, 660)
        if cooking_on:
            from maapetit.agent.cooking_vision import CookingSkipController, CookingVision, SAFE_CONTINUE_CLICK
            cook_continue_pt = SAFE_CONTINUE_CLICK
            self._cooking_vision = CookingVision(
                horizontal_scale_fn=lambda: self.capture_horizontal_scale,
                vertical_scale_fn=lambda: self.capture_vertical_scale,
            )
            if not self._cooking_vision.ready:
                self.log("缺少辅助做菜识别模板（resource/image/cooking/cook_*.png），辅助做菜将跳过。")
                cooking_on = False
            else:
                cook_ctrl = CookingSkipController(
                    self._cooking_vision,
                    require_menu_gate=True,
                    cook_menu_arm_window=self.COOKING_MENU_ARM_WINDOW,
                    post_skip_window=self.COOKING_POST_SKIP_WINDOW,
                    skip_cooldown=self.COOKING_SKIP_COOLDOWN,
                    stage2_cooldown=self.COOKING_STAGE2_COOLDOWN,
                    stage2_bg_cooldown=self.COOKING_STAGE2_BG_COOLDOWN,
                    reward_cooldown=self.COOKING_COOLDOWN,
                )
        craft_ctrl = None
        if crafting_on:
            from maapetit.agent.crafting_vision import CraftingSkipController, CraftingVision
            self._crafting_vision = CraftingVision(
                skip_vision=self._cooking_vision,
                horizontal_scale_fn=lambda: self.capture_horizontal_scale,
            )
            if not self._crafting_vision.ready:
                self.log("缺少辅助制作识别模板（resource/image/exploration/craft_*.png），辅助制作将跳过。")
                crafting_on = False
            else:
                craft_ctrl = CraftingSkipController(
                    self._crafting_vision,
                    require_menu_gate=True,
                    craft_menu_arm_window=self.CRAFTING_MENU_ARM_WINDOW,
                    post_skip_window=self.CRAFTING_POST_SKIP_WINDOW,
                    skip_cooldown=self.CRAFTING_SKIP_COOLDOWN,
                    continue_cooldown=self.CRAFTING_COOLDOWN,
                )
        claim_helpers = None
        if footprints_on or encyclopedia_on:
            from maapetit.agent import claim_assist as claim_helpers
            self._collection_vision = claim_helpers.CollectionAssistVision(
                horizontal_scale_fn=lambda: self.capture_horizontal_scale
            )
            if not self._collection_vision.ready:
                self.log("缺少橙色礼物角标模板（resource/image/ui/gift_badge.png），足迹手册/万象收藏自动领取将跳过。")
                footprints_on = False
                encyclopedia_on = False
        if (
            dialogue_on
            or auto_eat_on
            or cooking_on
            or crafting_on
            or footprints_on
            or encyclopedia_on
            or harvest_stats_on
        ) and not fishing_on:
            self._load_tool_tab_template()
        from maapetit.agent.resident_harvest import ResidentHarvestCoordinator

        harvest_coord = ResidentHarvestCoordinator(
            harvest_stats_on=harvest_stats_on,
            log_fn=lambda msg: self.log(msg, detail=True),
        )
        if not any((
            dialogue_on,
            pickup_on,
            fishing_on,
            auto_eat_on,
            auto_jump_on,
            auto_sprint_on,
            auto_catch_on,
            auto_bug_on,
            rhythm_on,
            cooking_on,
            crafting_on,
            footprints_on,
            encyclopedia_on,
            harvest_stats_on,
        )):
            return False

        adapter = self._foreground_input()
        binding = self.game_keys.get("skip")
        jump_binding = self.game_keys.get("jump")
        sprint_movement_keys: tuple[int, ...] = ()
        if auto_sprint_on:
            movement = (self.game_keys.get(name) for name in ("forward", "backward", "left", "right"))
            sprint_movement_keys = tuple(binding.code for binding in movement if binding.kind == "key")
        choice_mode = self._choice_mode()
        choice_skip_npc, choice_custom_blacklist, choice_blacklist = self._choice_blacklist_config()
        choice_labels = {
            "first": "自动选第一项",
            "single": "仅自动选唯一选项",
            "pause": "遇到选项暂停",
        }
        key_hint = "鼠标左键" if binding.kind == "mouse" else (
            "Space" if binding.code == 32 else chr(binding.code) if 32 < binding.code < 127 else f"VK_{binding.code}"
        )
        enabled_desc: list[str] = []
        if dialogue_on:
            choice_notes = [f"选项：{choice_labels[choice_mode]}"]
            if choice_mode != "pause" and choice_blacklist:
                if choice_skip_npc:
                    choice_notes.append("避开友邻/功能菜单")
                if choice_custom_blacklist:
                    preview = "/".join(choice_custom_blacklist[:3])
                    if len(choice_custom_blacklist) > 3:
                        preview += "…"
                    choice_notes.append(f"自定义排除：{preview}")
            enabled_desc.append(f"自动对话（推进键 {key_hint}，{'，'.join(choice_notes)}）")
        if pickup_on:
            filter_notes: list[str] = [self.PICKUP_MODE_LABELS.get(pickup_mode, pickup_mode)]
            if self._pickup.exact_labels:
                filter_notes.append(f"[F] {'/'.join(self._pickup.exact_labels)}")
            else:
                filter_notes.append("仅自定义白名单")
            if self._pickup.blacklist:
                preview = "/".join(self._pickup.blacklist[:3])
                if len(self._pickup.blacklist) > 3:
                    preview += "…"
                filter_notes.append(f"排除：{preview}")
            if self._pickup.extra_whitelist:
                preview = "/".join(self._pickup.extra_whitelist[:3])
                if len(self._pickup.extra_whitelist) > 3:
                    preview += "…"
                filter_notes.append(f"补充：{preview}")
            enabled_desc.append(f"自动拾取（{'，'.join(filter_notes)}）")
        if fishing_on:
            bg_note = "，支持后台收线" if not adapter.capture_requires_foreground else ""
            enabled_desc.append(f"自动提竿（咬钩自动收线 + 红线点按防断线{bg_note}）")
        if auto_eat_on:
            enabled_desc.append("自动吃食物（力气为 0 且已配置食物时按 Z）")
        if auto_jump_on:
            enabled_desc.append("自动跳跃（右侧黄色跳跃提示出现时自动按空格）")
        if auto_sprint_on:
            enabled_desc.append("自动疾跑（前台移动时识别右下角跑步图标并按 Shift）")
        if auto_catch_on:
            enabled_desc.append("自动赶海（出现黄色赶海捕捉提示时自动按左键）")
        if auto_bug_on:
            enabled_desc.append("自动捕虫（出现黄色蝴蝶捕捉提示时自动按左键）")
        if rhythm_on:
            rhythm_mode = "音频识别动作（不可用时改用视觉）" if rhythm_audio_on else "视觉识别动作"
            enabled_desc.append(f"自动节奏挑战（阿莱舞台对局中{rhythm_mode}并按节拍按键）")
        if cooking_on:
            enabled_desc.append("辅助做菜（过场按 Esc 跳过，展示与获得物品页点击安全空白处并自动归位鼠标，防误按 Esc 退界面）")
        if crafting_on:
            enabled_desc.append("辅助制作（识别手工制作页后按 Esc 跳过制作动画并点击「继续制作」回到列表，不误伤其他过场）")
        if footprints_on:
            enabled_desc.append("足迹手册自动领取（打开足迹手册时自动领取常驻与每日绕圈奖励）")
        if encyclopedia_on:
            enabled_desc.append("万象收藏自动领取（打开万象收藏或子页时自动领取橙色礼物角标奖励）")
        if harvest_stats_on:
            enabled_desc.append("常驻收获统计（被动记录钓鱼 / 赶海 / 捕虫与焕彩）")
        self.log(f"常驻辅助已启动：{'、'.join(enabled_desc)}。")

        session = active_session()
        now = wall_time.monotonic()
        intervals: dict[str, float] = {}
        cooldowns: dict[str, float] = {}
        if dialogue_on:
            intervals["dialogue"] = self.FOREGROUND_INTERVAL
            cooldowns["dialogue"] = self.TEARDROP_COOLDOWN
        if pickup_on:
            intervals["pickup"] = self.PICKUP_INTERVAL
            cooldowns["pickup"] = self.PICKUP_COOLDOWN
        if fishing_on:
            intervals["fishing"] = self.FISHING_INTERVAL
            cooldowns["fishing"] = self.FISHING_COOLDOWN
        if auto_eat_on:
            intervals["auto_eat"] = self.AUTO_EAT_INTERVAL
            cooldowns["auto_eat"] = self.AUTO_EAT_COOLDOWN
        if auto_jump_on:
            intervals["auto_jump"] = self.AUTO_JUMP_INTERVAL
            cooldowns["auto_jump"] = self.AUTO_JUMP_COOLDOWN
        if auto_sprint_on:
            intervals["auto_sprint"] = self.AUTO_SPRINT_INTERVAL
            cooldowns["auto_sprint"] = self.AUTO_SPRINT_COOLDOWN
        if auto_catch_on:
            intervals["auto_catch"] = self.AUTO_CATCH_INTERVAL
            cooldowns["auto_catch"] = self.AUTO_CATCH_COOLDOWN
        if auto_bug_on:
            intervals["auto_bug"] = self.AUTO_BUG_INTERVAL
            cooldowns["auto_bug"] = self.AUTO_BUG_COOLDOWN
        if rhythm_on:
            intervals["rhythm"] = self.RHYTHM_INTERVAL
            cooldowns["rhythm"] = self.RHYTHM_COOLDOWN
        if cooking_on:
            intervals["cooking"] = self.COOKING_INTERVAL
            cooldowns["cooking"] = self.COOKING_COOLDOWN
        if crafting_on:
            intervals["crafting"] = self.CRAFTING_INTERVAL
            cooldowns["crafting"] = self.CRAFTING_COOLDOWN
        if footprints_on:
            intervals["footprints"] = self.FOOTPRINTS_INTERVAL
            cooldowns["footprints"] = self.FOOTPRINTS_COOLDOWN
        if encyclopedia_on:
            intervals["encyclopedia"] = self.ENCYCLOPEDIA_INTERVAL
            cooldowns["encyclopedia"] = self.ENCYCLOPEDIA_COOLDOWN
        if harvest_stats_on:
            intervals["harvest_stats"] = self.HARVEST_STATS_INTERVAL
            cooldowns["harvest_stats"] = self.HARVEST_STATS_COOLDOWN
        schedule = PeriodicSchedule(intervals, cooldowns, now=now)

        advances = 0
        choice_blocks = 0
        pickups = 0
        reels = 0
        harvest_last_passive_sig: _BubbleTextSig | None = None
        eats = 0
        jumps = 0
        jump_prompt_consumed = False
        jump_prompt_missing_streak = 0
        sprints = 0
        catches = 0
        bugs = 0
        rhythm_runs = 0
        rhythm_rounds = 0
        rhythm_notes = 0
        rhythm_failures = 0
        rhythm_bar_sum = 0.0
        rhythm_bar_n = 0
        # Opened when the loop starts so the finally below always stops it.
        rhythm_audio: RhythmAudioRuntime | None = None
        cooking_clicks = 0
        crafting_clicks = 0
        footprints_claims = 0
        encyclopedia_claims = 0
        assist_started = wall_time.monotonic()
        stamina = StaminaService(self, self._food_vision) if auto_eat_on else None
        last_dialogue_seen_at = 0.0
        dialogue_burst_active = False
        dialogue_miss_since: float | None = None
        dialogue_exit_latched = False
        last_teardrop_sig: _BubbleTextSig | None = None
        last_teardrop_at = 0.0
        typing_acted_sig: _BubbleTextSig | None = None
        last_choice_sig: I16Array | None = None
        last_choice_at = 0.0
        bg_key_stall_count = 0
        bg_key_last_sig: _BubbleTextSig | None = None
        bg_use_click_fallback = False
        fp_reject_sig: I16Array | None = None
        fp_stalled_sig: I16Array | None = None
        enc_reject_sig: I16Array | None = None
        enc_stalled_sig: I16Array | None = None
        bg_capable_names = frozenset({"dialogue", "fishing", "rhythm", "cooking", "crafting"})
        choice_cache = _ChoiceMenuCache()

        def _reset_choice_cache() -> None:
            choice_cache.reset()

        def _loop() -> bool:
            nonlocal advances, choice_blocks, pickups, reels, eats, jumps, sprints, catches, bugs, rhythm_runs, cooking_clicks, crafting_clicks
            nonlocal jump_prompt_consumed, jump_prompt_missing_streak
            nonlocal rhythm_rounds, rhythm_notes, rhythm_failures, rhythm_bar_sum, rhythm_bar_n
            nonlocal harvest_last_passive_sig
            nonlocal footprints_claims, encyclopedia_claims
            nonlocal last_dialogue_seen_at
            nonlocal dialogue_burst_active, dialogue_miss_since, dialogue_exit_latched
            nonlocal last_teardrop_sig, last_teardrop_at, typing_acted_sig
            nonlocal last_choice_sig, last_choice_at
            nonlocal bg_key_stall_count, bg_key_last_sig, bg_use_click_fallback
            nonlocal fp_reject_sig, fp_stalled_sig, enc_reject_sig, enc_stalled_sig

            walking_frames = 0
            last_walk_at = 0.0

            def _reset_jump_prompt_missing_streak() -> None:
                # Any tick that can't (or didn't) evaluate the jump prompt — unfocused,
                # minimized, stopped, dialogue-guarded, a skipped/failed capture, or a
                # blocking feature (rhythm/footprints) that just `continue`d past it — must
                # zero the missing-prompt streak so two misses separated by an interruption
                # can't be miscounted as consecutive. The latch itself (jump_prompt_consumed)
                # is left untouched.
                nonlocal jump_prompt_missing_streak
                jump_prompt_missing_streak = 0

            while not self.stopped:
                if not adapter.window_alive():
                    raise GameWindowClosed("连接的游戏窗口已经关闭。")
                if adapter.minimized():
                    walking_frames = 0
                    dialogue_burst_active = False
                    dialogue_miss_since = None
                    dialogue_exit_latched = False
                    _reset_jump_prompt_missing_streak()
                    if cook_ctrl is not None:
                        cook_ctrl.reset()
                    if craft_ctrl is not None:
                        craft_ctrl.reset()
                    if not self._assist_pause(0.25):
                        break
                    continue

                foreground = adapter.foreground()
                if not foreground:
                    # Covers the idle-no-due tick below too: losing focus while nothing is
                    # due yet would otherwise leave a pre-defocus miss sitting around until
                    # auto_jump next comes due.
                    _reset_jump_prompt_missing_streak()
                can_bg_capture = not adapter.capture_requires_foreground
                now = wall_time.monotonic()
                harvest_coord.retry_activity(now)
                if dialogue_on:
                    if dialogue_burst_active and not foreground and not can_bg_capture:
                        dialogue_burst_active = False
                        dialogue_miss_since = None
                    schedule.intervals["dialogue"] = self._dialogue_poll_interval(
                        foreground=foreground,
                        can_bg_capture=can_bg_capture,
                        burst_active=dialogue_burst_active,
                    )
                if pickup_on:
                    schedule.intervals["pickup"] = self.PICKUP_INTERVAL if foreground else 1.00
                if fishing_on:
                    schedule.intervals["fishing"] = (
                        self.FISHING_INTERVAL if foreground else (0.40 if can_bg_capture else 1.00)
                    )
                if auto_eat_on:
                    schedule.intervals["auto_eat"] = self.AUTO_EAT_INTERVAL if foreground else 1.20
                if auto_jump_on:
                    schedule.intervals["auto_jump"] = self.AUTO_JUMP_INTERVAL if foreground else 1.00
                if auto_sprint_on:
                    schedule.intervals["auto_sprint"] = self.AUTO_SPRINT_INTERVAL if foreground else 1.00
                if auto_catch_on:
                    schedule.intervals["auto_catch"] = self.AUTO_CATCH_INTERVAL if foreground else 1.00
                if auto_bug_on:
                    schedule.intervals["auto_bug"] = self.AUTO_BUG_INTERVAL if foreground else 1.00
                if rhythm_on:
                    schedule.intervals["rhythm"] = (
                        self.RHYTHM_INTERVAL if foreground else (0.40 if can_bg_capture else 1.00)
                    )
                if cooking_on:
                    if cook_ctrl is not None and cook_ctrl.active:
                        cook_fg_interval = self.COOKING_ARMED_INTERVAL
                    elif cook_ctrl is not None and cook_ctrl.is_menu_armed(now):
                        cook_fg_interval = self.COOKING_MENU_INTERVAL
                    else:
                        cook_fg_interval = self.COOKING_INTERVAL
                    schedule.intervals["cooking"] = (
                        cook_fg_interval if foreground else (0.50 if can_bg_capture else 1.00)
                    )
                if crafting_on:
                    if craft_ctrl is not None and craft_ctrl.active:
                        craft_fg_interval = self.CRAFTING_ARMED_INTERVAL
                    elif craft_ctrl is not None and craft_ctrl.is_menu_armed(now):
                        craft_fg_interval = self.CRAFTING_MENU_INTERVAL
                    else:
                        craft_fg_interval = self.CRAFTING_INTERVAL
                    schedule.intervals["crafting"] = (
                        craft_fg_interval if foreground else (0.50 if can_bg_capture else 1.00)
                    )
                if footprints_on:
                    schedule.intervals["footprints"] = self.FOOTPRINTS_INTERVAL if foreground else 1.00
                if encyclopedia_on:
                    schedule.intervals["encyclopedia"] = self.ENCYCLOPEDIA_INTERVAL if foreground else 1.00
                if harvest_stats_on:
                    schedule.intervals["harvest_stats"] = self.HARVEST_STATS_INTERVAL if foreground else 1.00

                due = schedule.due(now, coalesce_window=self.COALESCE_WINDOW)
                if "auto_sprint" in due and (not foreground or not has_unmodified_key_down(sprint_movement_keys)):
                    walking_frames = 0
                    schedule.checked("auto_sprint", now)
                    due.remove("auto_sprint")
                if not due:
                    wait_for = max(0.02, schedule.deadline() - now)
                    if not self._assist_pause(min(wait_for, 0.12)):
                        break
                    continue

                # Skip screencap completely when unfocused if no due feature can act in background.
                if not foreground and (
                    adapter.capture_requires_foreground
                    or not any(name in bg_capable_names for name in due)
                ):
                    now_skip = wall_time.monotonic()
                    for name in due:
                        schedule.checked(name, now_skip, acted=False)
                    # No frame was captured this tick: clear the missing-prompt streak (not
                    # the latch) so misses can't be combined across the skipped tick.
                    _reset_jump_prompt_missing_streak()
                    continue

                frame = self._capture_assist()
                # The rhythm session clock: the clock of the game audio blocks, at 0.1 ms or
                # better (``time.monotonic`` moves in 15.6 ms steps on Windows).
                frame_ts = wall_time.perf_counter()
                if frame is None:
                    # A failed capture skips auto_jump's prompt evaluation for this tick (if
                    # it is due at all), so clear the missing-prompt streak here regardless of
                    # which features happen to be due.
                    _reset_jump_prompt_missing_streak()
                dialogue_active_now = False
                frame_cache = _AssistFrameCache()

                def _get_tab_visible() -> bool | None:
                    return frame_cache.get_tab_visible(
                        lambda: self._is_tab_hud_visible(frame) if frame is not None else None
                    )

                if "rhythm" in due and self._rhythm_vision is not None and run_rhythm_session is not None:
                    rhythm_acted = False
                    can_rhythm_now = adapter.foreground() or (
                        not adapter.capture_requires_foreground and adapter.capturable()
                    )
                    if frame is not None and can_rhythm_now and not self.stopped:
                        if rhythm_audio is not None:
                            self._read_rhythm_song_card(frame, frame_ts, rhythm_audio)
                        b_hit = self._rhythm_vision.detect_banner(frame)
                        if b_hit is not None:
                            rhythm_acted = True
                            rhythm_runs += 1
                            # Log locally without blocking RPC so Round 1's t_listen stays exact.
                            self.log(
                                f"检测到阿莱舞台「节奏挑战」（{b_hit.phase}），开始第 {rhythm_runs} 场自动接管。",
                                detail=True,
                            )
                            rhythm_t0 = wall_time.monotonic()
                            song_card = self._rhythm_song_card
                            result = run_rhythm_session(
                                adapter,
                                self.controller,
                                self._rhythm_vision,
                                capture_frame=self._capture_assist,
                                sleep_fn=self._assist_pause,
                                is_stopped=lambda: self.stopped,
                                now_fn=wall_time.perf_counter,
                                initial_phase=b_hit.phase,
                                initial_frame=frame,
                                initial_ts=frame_ts,
                                audio=rhythm_audio,
                                log_fn=lambda msg: self.log(msg, detail=True),
                                song=(
                                    song_card.take(frame_ts)
                                    if song_card is not None and rhythm_audio is not None
                                    else None
                                ),
                            )
                            rhythm_dur = round(max(0.0, wall_time.monotonic() - rhythm_t0), 1)
                            rhythm_rounds += int(result.rounds)
                            rhythm_notes += int(result.notes_played)
                            if str(result.outcome) != "completed":
                                rhythm_failures += 1
                            if float(result.avg_bar_sec) > 0.0:
                                rhythm_bar_sum += float(result.avg_bar_sec)
                                rhythm_bar_n += 1
                            try:
                                from maapetit.agent.telemetry import emit_event, get_perf_summary

                                # Downsample completed rhythm sessions (10%) to avoid flooding
                                # daily quotas; always emit non-completed outcomes for diagnosis.
                                should_emit_rhythm = (
                                    str(result.outcome) != "completed" or random.random() < 0.10
                                )
                                if should_emit_rhythm:
                                    perf = get_perf_summary()
                                    r_payload = {
                                        "outcome": str(result.outcome),
                                        "rounds": int(result.rounds),
                                        "notes_played": int(result.notes_played),
                                        "avg_bar_sec": round(float(result.avg_bar_sec), 3),
                                        "duration_s": rhythm_dur,
                                    }
                                    if "capture_ms_p50" in perf:
                                        r_payload["capture_ms_p50"] = perf["capture_ms_p50"]
                                        r_payload["capture_ms_p95"] = perf["capture_ms_p95"]
                                    emit_event("rhythm_session", r_payload)
                            except Exception:
                                pass
                            bar_note = f"，平均小节 {result.avg_bar_sec:.2f}s" if result.avg_bar_sec > 0 else ""
                            self.log(
                                f"自动节奏挑战第 {rhythm_runs} 场结束（状态：{result.outcome}，完成 {result.rounds} 轮，按键 {result.notes_played} 次{bar_note}）。"
                            )
                            now_r = wall_time.monotonic()
                            dialogue_burst_active = False
                            dialogue_miss_since = None
                            dialogue_exit_latched = False
                            # The rhythm session blocked for a while; auto_jump (if due) was
                            # never evaluated this tick, so misses can't be combined across it.
                            _reset_jump_prompt_missing_streak()
                            for name in due:
                                schedule.checked(name, now_r, acted=(name == "rhythm"))
                            continue
                    schedule.checked("rhythm", wall_time.monotonic(), acted=rhythm_acted)

                if "dialogue" in due:
                    acted = False
                    if frame is not None:
                        now_d = wall_time.monotonic()
                        tab_hud_on = _get_tab_visible() is True
                        has_interact_f_fn = getattr(self._detector, "has_overworld_interact_f", None)
                        overworld_f_on = (
                            bool(has_interact_f_fn(frame))
                            if callable(has_interact_f_fn)
                            else False
                        )
                        has_bubble_fn = getattr(self._detector, "has_bubble_body", None)
                        if tab_hud_on or overworld_f_on:
                            hit = None
                            has_bubble_now = (
                                bool(has_bubble_fn(frame))
                                if callable(has_bubble_fn)
                                else (
                                    dialogue_burst_active
                                    or last_teardrop_sig is not None
                                    or typing_acted_sig is not None
                                )
                            )
                            dialogue_exit_latched = has_bubble_now
                        else:
                            hit = self._detector.detect(frame, include_waiting=True)
                            if hit is None:
                                has_bubble_now = (
                                    bool(has_bubble_fn(frame))
                                    if callable(has_bubble_fn)
                                    else False
                                )
                                if not has_bubble_now:
                                    dialogue_exit_latched = False
                            elif hit.kind != "typing":
                                # Real waiting/choice/teardrop indicators only exist in an active
                                # dialogue, never on a closing bubble after overworld HUD appears.
                                dialogue_exit_latched = False
                        if hit is None:
                            last_choice_sig = None
                            last_choice_at = 0.0
                            bg_key_stall_count = 0
                            bg_key_last_sig = None
                            bg_use_click_fallback = False
                            _reset_choice_cache()
                            if dialogue_miss_since is None:
                                dialogue_miss_since = now_d
                            elif (now_d - dialogue_miss_since) >= self.DIALOGUE_BURST_GRACE:
                                last_teardrop_sig = None
                                last_teardrop_at = 0.0
                                typing_acted_sig = None
                                dialogue_burst_active = False
                                dialogue_exit_latched = False
                                harvest_coord.reset_dialogue_sig()
                        elif not self.stopped and adapter.window_alive():
                            dialogue_active_now = True
                            last_dialogue_seen_at = now_d
                            dialogue_miss_since = None
                            is_fg = adapter.foreground()
                            if hit.kind == "waiting":
                                last_teardrop_sig = None
                                last_teardrop_at = 0.0
                                # Keep the revealed line's signature across `○ ○ ○` so the 1-frame
                                # gap between dots vanishing and teardrop appearing does not fire
                                # a redundant blind typing speedup.
                                typing_acted_sig = self._bubble_text_sig(
                                    frame,
                                    self.capture_vertical_scale,
                                    horizontal_scale=self.capture_horizontal_scale,
                                )
                                last_choice_sig = None
                                last_choice_at = 0.0
                                _reset_choice_cache()
                            elif hit.kind == "choice":
                                typing_acted_sig = None
                                should_pick = (
                                    choice_mode == "first"
                                    or (choice_mode == "single" and hit.choice_count == 1)
                                )
                                boxes = (
                                    hit.choice_boxes
                                    if hit.choice_boxes
                                    else ((hit.box,) if hit.box is not None else ())
                                )
                                curr_choice_sig = (
                                    self._choice_menu_sig(frame, choice_menu_roi(boxes))
                                    if boxes
                                    else None
                                )
                                is_same_choice = (
                                    last_choice_sig is not None
                                    and curr_choice_sig is not None
                                    and (now_d - last_choice_at) < self.SAME_CHOICE_RETRY_GUARD
                                    and not self._bubble_text_changed(last_choice_sig, curr_choice_sig)
                                )
                                if should_pick and hit.box is not None:
                                    if not is_same_choice:
                                        if not self._choice_boxes_settled(choice_cache.settle_boxes, boxes):
                                            # Choice capsules slide in from the right and stagger vertically;
                                            # wait until two consecutive polls show stable pill count & bounds
                                            # before running blacklist OCR or clicking.
                                            choice_cache.settle_boxes = boxes
                                            choice_cache.sig = None
                                            choice_cache.matched = None
                                            choice_cache.empty_streak = 0
                                            dialogue_burst_active = True
                                        else:
                                            blocked, matched_kw = self._should_skip_choice_menu(
                                                frame, hit, choice_blacklist, choice_cache
                                            )
                                            if blocked:
                                                if (
                                                    matched_kw is None
                                                    and choice_cache.empty_streak > 0
                                                ):
                                                    dialogue_burst_active = True
                                                else:
                                                    dialogue_burst_active = False
                                                    last_teardrop_sig = self._bubble_text_sig(
                                                        frame,
                                                        self.capture_vertical_scale,
                                                        horizontal_scale=self.capture_horizontal_scale,
                                                    )
                                                    last_teardrop_at = now_d
                                                    if matched_kw and choice_cache.logged_kw != matched_kw:
                                                        choice_cache.logged_kw = matched_kw
                                                        choice_blocks += 1
                                                        self.log(
                                                            f"检测到友邻/受保护对话选项（命中「{matched_kw}」），已暂停自动选择等待手动操作。",
                                                            detail=True,
                                                        )
                                            else:
                                                acted = self._click_choice(adapter, hit.box, is_fg)
                                                if acted:
                                                    action_ts = wall_time.monotonic()
                                                    last_choice_sig = curr_choice_sig
                                                    last_choice_at = action_ts
                                                    last_teardrop_sig = self._bubble_text_sig(
                                                        frame,
                                                        self.capture_vertical_scale,
                                                        horizontal_scale=self.capture_horizontal_scale,
                                                    )
                                                    last_teardrop_at = action_ts
                                                    choice_cache.settle_boxes = None
                                                    schedule.cooldowns["dialogue"] = self.CHOICE_COOLDOWN
                                                else:
                                                    last_teardrop_sig = None
                                                    last_teardrop_at = 0.0
                                else:
                                    choice_cache.settle_boxes = None
                                    dialogue_burst_active = False
                                    last_teardrop_sig = self._bubble_text_sig(
                                        frame,
                                        self.capture_vertical_scale,
                                        horizontal_scale=self.capture_horizontal_scale,
                                    )
                                    last_teardrop_at = now_d
                            elif hit.kind == "teardrop":
                                _reset_choice_cache()
                                last_choice_sig = None
                                last_choice_at = 0.0
                                sig = self._bubble_text_sig(
                                    frame,
                                    self.capture_vertical_scale,
                                    horizontal_scale=self.capture_horizontal_scale,
                                )
                                is_same_teardrop = (
                                    last_teardrop_sig is not None
                                    and (now_d - last_teardrop_at) < self.SAME_TEARDROP_RETRY_GUARD
                                    and not self._bubble_text_changed(last_teardrop_sig, sig)
                                )
                                if not is_same_teardrop:
                                    harvest_coord.observe_dialogue(
                                        self,
                                        frame,
                                        now_d,
                                        dialogue_sig=sig,
                                        sig_changed=True,
                                    )
                                    if not is_fg and not bg_use_click_fallback and binding.kind == "key":
                                        if bg_key_last_sig is not None and not self._bubble_text_changed(bg_key_last_sig, sig):
                                            bg_key_stall_count += 1
                                            if bg_key_stall_count >= 2:
                                                bg_use_click_fallback = True
                                                self.log(
                                                    "后台键盘消息连续 2 次未被游戏响应，已临时切换为短暂借用鼠标的后台点击推进。",
                                                    detail=True,
                                                )
                                        else:
                                            bg_key_stall_count = 0
                                        bg_key_last_sig = sig
                                    else:
                                        bg_key_stall_count = 0
                                        bg_key_last_sig = None
                                    acted = self._advance_dialogue(
                                        adapter,
                                        is_fg,
                                        prefer_bg_click=bg_use_click_fallback,
                                    )
                                    if acted:
                                        last_teardrop_sig = sig
                                        last_teardrop_at = wall_time.monotonic()
                                        typing_acted_sig = None
                                        schedule.cooldowns["dialogue"] = self.TEARDROP_COOLDOWN
                            elif hit.kind == "typing":
                                _reset_choice_cache()
                                last_choice_sig = None
                                last_choice_at = 0.0
                                sig = self._bubble_text_sig(
                                    frame,
                                    self.capture_vertical_scale,
                                    horizontal_scale=self.capture_horizontal_scale,
                                )
                                is_closing_same_line = (
                                    last_teardrop_sig is not None
                                    and not self._bubble_text_changed(last_teardrop_sig, sig)
                                )
                                already_sped = (
                                    typing_acted_sig is not None
                                    and not self._bubble_text_changed(typing_acted_sig, sig)
                                )
                                if not dialogue_exit_latched and not is_closing_same_line and not already_sped:
                                    acted = self._advance_dialogue(
                                        adapter,
                                        is_fg,
                                        prefer_bg_click=bg_use_click_fallback,
                                    )
                                    if acted:
                                        typing_acted_sig = sig
                                        last_teardrop_sig = None
                                        last_teardrop_at = 0.0
                                        schedule.cooldowns["dialogue"] = self.TYPING_COOLDOWN
                            if acted:
                                dialogue_burst_active = True
                                dialogue_miss_since = None
                                advances += 1
                                if advances == 1 or advances % 25 == 0:
                                    self.log(
                                        f"自动对话已触发 {advances} 次（最近状态：{hit.kind} / {hit.template}）。",
                                        detail=True,
                                    )
                    schedule.intervals["dialogue"] = self._dialogue_poll_interval(
                        foreground=adapter.foreground(),
                        can_bg_capture=can_bg_capture,
                        burst_active=dialogue_burst_active,
                    )
                    schedule.checked("dialogue", wall_time.monotonic(), acted=acted)

                if "auto_sprint" in due:
                    sprint_acted = False
                    now_s = wall_time.monotonic()
                    in_dialogue_guard = dialogue_active_now or (now_s - last_dialogue_seen_at) < 0.55
                    # Shift toggles running off too. A transient loss of the glow while
                    # moving must not send a second toggle. Only count fresh walking frames.
                    walking = (
                        frame is not None
                        and not in_dialogue_guard
                        and sprint_button_state(
                            frame,
                            vertical_scale=self.capture_vertical_scale,
                            horizontal_scale=self.capture_horizontal_scale,
                        ) is False
                        and adapter.foreground()
                        and not self.stopped
                    )
                    if not walking or now_s - last_walk_at > 2 * self.AUTO_SPRINT_INTERVAL:
                        walking_frames = 0
                    if walking:
                        last_walk_at = now_s
                        walking_frames += 1
                    if walking_frames >= 3:
                        walking_frames = 0
                        if not dialogue_on and self._detector.ready and self._detector.detect(frame, include_waiting=True) is not None:
                            last_dialogue_seen_at = now_s
                        elif has_unmodified_key_down(sprint_movement_keys) and adapter.foreground() and not self.stopped:
                            sprint_acted = bool(self.controller.post_click_key(VK_LSHIFT).wait().succeeded)
                            if sprint_acted:
                                sprints += 1
                                if sprints == 1 or sprints % 20 == 0:
                                    self.log(f"自动疾跑已触发 {sprints} 次。", detail=True)
                    schedule.checked("auto_sprint", wall_time.monotonic(), acted=sprint_acted)

                # Priority: check zero-stamina auto-eat on its own 0.80s cadence OR lazily
                # right before a stamina tool fires (avoiding 10 Hz redundant checks).
                frame_cache.begin_eat_check(bool(stamina and stamina.resident.blocked(wall_time.monotonic())))

                def _check_auto_eat(*, force_schedule_mark: bool = False) -> bool:
                    nonlocal eats
                    if stamina is None or frame_cache.eat_checked:
                        return frame_cache.eat_blocks_stamina_tools
                    frame_cache.mark_eat_checked()
                    now = wall_time.monotonic()
                    if frame is None or not adapter.foreground() or self.stopped:
                        if force_schedule_mark:
                            schedule.checked("auto_eat", now, acted=False)
                        return frame_cache.eat_blocks_stamina_tools
                    tick = stamina.tick_resident(
                        frame, now,
                        is_hud_clear=lambda img: (
                            not dialogue_active_now and now - last_dialogue_seen_at >= 0.60
                            and self._is_auto_eat_hud_clear(img, tab_visible=_get_tab_visible())
                        ),
                        close_bag=lambda: self._press_escape(adapter, foreground=True),
                        dialogue_visible=dialogue_active_now,
                    )
                    eats += tick.eaten
                    frame_cache.set_eat_blocked(tick.blocked)
                    schedule.cooldowns["auto_eat"] = tick.cooldown
                    if force_schedule_mark or tick.acted:
                        schedule.checked("auto_eat", wall_time.monotonic(), acted=tick.acted)
                    return tick.blocked

                if "auto_eat" in due and self._food_vision is not None:
                    _check_auto_eat(force_schedule_mark=True)

                if "fishing" in due and self._fishing_vision is not None:
                    fishing_acted = False
                    can_reel_now = adapter.foreground() or (
                        not adapter.capture_requires_foreground and adapter.capturable()
                    )
                    if (
                        not dialogue_active_now
                        and not frame_cache.eat_blocks_stamina_tools
                        and frame is not None
                        and can_reel_now
                        and not self.stopped
                    ):
                        bite = self._fishing_vision.detect_assist_bite(frame, tab_visible=_get_tab_visible())
                        # 鱼咬钩瞬间鱼竿正抛在水中，强行按 Z 既吃不到食物又会错过提竿时机；
                        # 已通过上方 `not eat_blocks_stamina_tools` 避免与正在进行的进食动画冲突。
                        if bite is not None:
                            fishing_acted = True
                            reels += 1
                            result = self._run_auto_reel(adapter, self._fishing_vision)
                            harvest_coord.record_assist_fishing_reel(
                                used_background=bool(result.used_background),
                            )
                            caught_name = None
                            catch_rarity = None
                            caught_radiant = False
                            caught_has_new_cue = False
                            if result.outcome in ("caught", "new_catch"):
                                started_recognition = trace_now()
                                try:
                                    from maapetit.agent.fishing_vision import (
                                        inspect_catch_toast_rarity,
                                        recognize_catch_info,
                                        wait_for_catch_dialogue_settle,
                                    )

                                    catch_rarity, _ = inspect_catch_toast_rarity(
                                        result.catch_toast_frames,
                                        horizontal_scale=self.capture_horizontal_scale,
                                    )
                                    settled_dialogue = result.dialogue_frame
                                    if (
                                        result.outcome == "new_catch"
                                        and settled_dialogue is not None
                                        and self._detector.ready
                                    ):
                                        settled_dialogue, _ = wait_for_catch_dialogue_settle(
                                            self,
                                            self._detector.detect,
                                            settled_dialogue,
                                        )
                                    catch_info = recognize_catch_info(
                                        self,
                                        dialogue_frame=settled_dialogue,
                                        toast_frames=result.catch_toast_frames,
                                        live_fallback=False,
                                    )
                                    caught_name = catch_info.name
                                    caught_radiant = catch_info.is_radiant
                                    caught_has_new_cue = bool(catch_info.has_new_cue)
                                except Exception:
                                    caught_name = None
                                    caught_radiant = False
                                    caught_has_new_cue = False
                                uid_probe_frame = (
                                    result.catch_toast_frames[0]
                                    if result.catch_toast_frames
                                    else (result.dialogue_frame if result.dialogue_frame is not None else frame)
                                )
                                caught_is_new = (
                                    result.outcome == "new_catch"
                                    and ((not caught_radiant) or caught_has_new_cue)
                                )
                                harvest_coord.record_assist_fishing_catch(
                                    self,
                                    timing=confirmed(started_recognition),
                                    probe_frame=uid_probe_frame,
                                    caught_name=caught_name,
                                    rarity=catch_rarity,
                                    is_radiant=caught_radiant,
                                    is_new=caught_is_new,
                                    red_events=result.red_events,
                                    used_background=bool(result.used_background),
                                    now=wall_time.monotonic(),
                                )
                            else:
                                uid_probe_frame = (
                                    result.catch_toast_frames[0]
                                    if result.catch_toast_frames
                                    else (result.dialogue_frame if result.dialogue_frame is not None else frame)
                                )
                                harvest_coord.record_assist_fishing_uncaught_reel(
                                    self,
                                    probe_frame=uid_probe_frame,
                                    used_background=bool(result.used_background),
                                    timed_out=result.outcome in ("timeout", "focus_lost"),
                                )
                            radiant_tag = "【焕彩】" if caught_radiant else ""
                            name_tag = f"{caught_name}{radiant_tag}，" if caught_name else (f"{radiant_tag}，" if radiant_tag else "")
                            bg_tag = "，后台收线" if result.used_background else ""
                            self.log(
                                f"自动提竿第 {reels} 次完成（{name_tag}状态：{result.outcome}，红线控线 {result.red_events} 次{bg_tag}）。",
                                detail=True,
                            )
                    schedule.checked("fishing", wall_time.monotonic(), acted=fishing_acted)

                if "harvest_stats" in due and harvest_coord.watcher is not None:
                    harvest_acted = False
                    if frame is not None and not self.stopped:
                        now_h = wall_time.monotonic()
                        harvest_acted = harvest_coord.observe_toast(self, frame, now_h)
                        if not dialogue_on and self._detector.ready and _get_tab_visible() is not True:
                            try:
                                d_hit = self._detector.detect(frame, include_waiting=False)
                                if d_hit is not None and d_hit.kind == "teardrop":
                                    d_sig = self._bubble_text_sig(
                                        frame,
                                        self.capture_vertical_scale,
                                        horizontal_scale=self.capture_horizontal_scale,
                                    )
                                    sig_changed = (
                                        harvest_last_passive_sig is None
                                        or self._bubble_text_changed(harvest_last_passive_sig, d_sig)
                                    )
                                    if sig_changed:
                                        harvest_coord.observe_dialogue(
                                            self,
                                            frame,
                                            now_h,
                                            dialogue_sig=d_sig,
                                            sig_changed=True,
                                        )
                                        harvest_last_passive_sig = d_sig
                                elif d_hit is None:
                                    harvest_last_passive_sig = None
                                    harvest_coord.reset_dialogue_sig()
                            except Exception:
                                pass
                    schedule.checked("harvest_stats", wall_time.monotonic(), acted=harvest_acted)

                if "pickup" in due:
                    pickup_acted = False
                    # Guard: 3D interact (`F`) requires foreground, never during or right after a dialogue bubble.
                    now_p = wall_time.monotonic()
                    in_dialogue_guard = dialogue_active_now or (now_p - last_dialogue_seen_at) < 0.55
                    if not in_dialogue_guard and frame is not None and adapter.foreground() and not self.stopped:
                        # If dialogue_on is disabled, still double-check no dialogue bubble is open.
                        if not dialogue_on and self._detector.ready and self._detector.detect(frame, include_waiting=True) is not None:
                            last_dialogue_seen_at = now_p
                        else:
                            p_hit = self._pickup.detect(frame, runtime=self)
                            if p_hit is not None and adapter.foreground() and not self.stopped:
                                pickup_acted = self._trigger_pickup(adapter, True, mode=pickup_mode)
                                if pickup_acted:
                                    pickups += 1
                                    if pickups == 1 or pickups % 20 == 0:
                                        self.log(
                                            f"自动拾取已触发 {pickups} 次（{p_hit.label} / {p_hit.kind}）。",
                                            detail=True,
                                        )
                    schedule.checked("pickup", wall_time.monotonic(), acted=pickup_acted)

                if "auto_jump" in due and has_jump_prompt is not None:
                    jump_acted = False
                    now_j = wall_time.monotonic()
                    in_dialogue_guard = dialogue_active_now or (now_j - last_dialogue_seen_at) < 0.55
                    if frame is None or not adapter.foreground() or self.stopped or in_dialogue_guard:
                        # No evaluation this tick (unfocused/stopped/dialogue-guarded): clear
                        # the missing-prompt streak but keep the latch, so resuming can't
                        # combine misses from before and after the interruption.
                        _reset_jump_prompt_missing_streak()
                    else:
                        prompt_now = has_jump_prompt(
                            frame,
                            vertical_scale=self.capture_vertical_scale,
                            horizontal_scale=self.capture_horizontal_scale,
                        )
                        if not prompt_now:
                            if jump_prompt_consumed:
                                # Require 2 consecutive misses (not 1) so a single detector
                                # flicker near the threshold can't silently re-arm the latch
                                # mid-obstacle. Only counted while a latch is actually armed,
                                # so this can't grow unbounded while no prompt is on screen.
                                jump_prompt_missing_streak += 1
                                if jump_prompt_missing_streak >= AUTO_JUMP_PROMPT_MISSING_STREAK_REQUIRED:
                                    jump_prompt_consumed = False
                                    jump_prompt_missing_streak = 0
                            else:
                                jump_prompt_missing_streak = 0
                        else:
                            jump_prompt_missing_streak = 0
                            if not jump_prompt_consumed:
                                dialogue_detected = (
                                    not dialogue_on
                                    and self._detector.ready
                                    and self._detector.detect(frame, include_waiting=True) is not None
                                )
                                if dialogue_detected:
                                    last_dialogue_seen_at = wall_time.monotonic()
                                elif jump_binding.kind == "mouse":
                                    jump_acted = adapter.click_mouse(jump_binding.code, seconds=0.04)
                                else:
                                    jump_acted = bool(
                                        self.controller.post_click_key(jump_binding.code).wait().succeeded
                                    )
                                if jump_acted:
                                    # By design: one press per persistently visible prompt episode.
                                    # We deliberately don't retry on a timeout (that reintroduces
                                    # the chat-mashes-space regression) — only 2 consecutive prompt
                                    # misses re-arm the latch.
                                    jump_prompt_consumed = True
                                    jumps += 1
                                    if jumps == 1 or jumps % 20 == 0:
                                        self.log(
                                            f"自动跳跃已触发 {jumps} 次（检测到右侧黄色跳跃提示）。",
                                            detail=True,
                                        )
                    schedule.checked("auto_jump", wall_time.monotonic(), acted=jump_acted)

                # Share one half-res yellow candidate scan across both auto_catch and auto_bug.
                def _get_yellow_candidates() -> list[tuple[int, int, int, int]]:
                    return frame_cache.get_yellow_candidates(
                        lambda: (
                            extract_yellow_candidates(frame)
                            if extract_yellow_candidates is not None and frame is not None
                            else []
                        )
                    )

                catch_acted = False
                if "auto_catch" in due and self._tongs_vision is not None:
                    now_c = wall_time.monotonic()
                    in_dialogue_guard = dialogue_active_now or (now_c - last_dialogue_seen_at) < 0.55
                    if (
                        not in_dialogue_guard
                        and not frame_cache.eat_blocks_stamina_tools
                        and frame is not None
                        and adapter.foreground()
                        and not self.stopped
                    ):
                        cands = _get_yellow_candidates()
                        c_hit = self._tongs_vision.detect(frame, candidates=cands) if cands else None
                        if c_hit is not None and not _check_auto_eat() and adapter.foreground() and not self.stopped:
                            catch_acted = adapter.click_mouse(0, seconds=0.05)
                            if catch_acted:
                                harvest_coord.activity("shore")
                                catches += 1
                                if catches == 1 or catches % 15 == 0:
                                    self.log(
                                        f"自动赶海已触发 {catches} 次（提示={c_hit.icon_score:.2f}）。",
                                        detail=True,
                                    )
                    schedule.checked("auto_catch", wall_time.monotonic(), acted=catch_acted)

                if "auto_bug" in due and self._bug_vision is not None:
                    bug_acted = False
                    now_b = wall_time.monotonic()
                    in_dialogue_guard = dialogue_active_now or (now_b - last_dialogue_seen_at) < 0.55
                    if (
                        not catch_acted
                        and not in_dialogue_guard
                        and not frame_cache.eat_blocks_stamina_tools
                        and frame is not None
                        and adapter.foreground()
                        and not self.stopped
                    ):
                        cands = _get_yellow_candidates()
                        b_hit = self._bug_vision.detect(frame, candidates=cands) if cands else None
                        if b_hit is not None and not _check_auto_eat() and adapter.foreground() and not self.stopped:
                            bug_acted = adapter.click_mouse(0, seconds=0.05)
                            if bug_acted:
                                harvest_coord.activity("insect")
                                bugs += 1
                                if bugs == 1 or bugs % 15 == 0:
                                    self.log(
                                        f"自动捕虫已触发 {bugs} 次（提示={b_hit.icon_score:.2f}）。",
                                        detail=True,
                                    )
                    schedule.checked("auto_bug", wall_time.monotonic(), acted=bug_acted)

                if "cooking" in due and cook_ctrl is not None:
                    cook_acted = False
                    can_cook_now = adapter.foreground() or (
                        not adapter.capture_requires_foreground and adapter.capturable()
                    )
                    if frame is not None and can_cook_now and not self.stopped:
                        is_fg = adapter.foreground()
                        decision = cook_ctrl.step(
                            frame,
                            wall_time.monotonic(),
                            tab_visible=(_get_tab_visible() is True),
                            foreground=is_fg,
                            dialogue_active=dialogue_active_now,
                        )
                        if decision.action == "esc" and not self.stopped and adapter.window_alive():
                            if decision.kind == "skip":
                                cook_acted = self._press_escape(adapter, is_fg)
                            else:
                                cook_acted = self._click_point_restore_cursor(
                                    adapter,
                                    cook_continue_pt,
                                    is_fg,
                                    seconds=0.04,
                                )
                            if cook_acted:
                                cooking_clicks += 1
                                now_done = wall_time.monotonic()
                                cook_ctrl.on_acted(decision, now_done)
                                schedule.cooldowns["cooking"] = decision.cooldown
                                if cooking_clicks == 1 or cooking_clicks % 10 == 0:
                                    stage_labels = {
                                        "skip": "按 Esc 跳过烹饪过场",
                                        "stage2": "点击安全空白处加速第二阶段结算展示",
                                        "reward": "点击安全空白处关闭获得物品页",
                                    }
                                    stage = stage_labels.get(decision.kind, decision.kind)
                                    self.log(
                                        f"辅助做菜已触发 {cooking_clicks} 次（最近状态：{stage}，score={decision.primary_score:.2f}/{decision.secondary_score:.2f}）。",
                                        detail=True,
                                    )
                    schedule.checked("cooking", wall_time.monotonic(), acted=cook_acted)

                if "crafting" in due and craft_ctrl is not None:
                    craft_acted = False
                    can_craft_now = adapter.foreground() or (
                        not adapter.capture_requires_foreground and adapter.capturable()
                    )
                    if frame is not None and can_craft_now and not self.stopped:
                        is_fg = adapter.foreground()
                        decision = craft_ctrl.step(
                            frame,
                            wall_time.monotonic(),
                            tab_visible=(_get_tab_visible() is True),
                            dialogue_active=dialogue_active_now,
                        )
                        if decision.action != "none" and not self.stopped and adapter.window_alive():
                            if decision.action == "esc":
                                craft_acted = self._press_escape(adapter, is_fg)
                            elif decision.action == "click" and decision.click_point is not None:
                                # Bounded UI button (`继续制作`): avoid instant SetCursorPos snap-back
                                # right after LBUTTONUP, which makes Unity EventSystem cancel OnPointerClick
                                # as a pointer-exit drag-out.
                                craft_acted = self._click_point(
                                    adapter,
                                    decision.click_point,
                                    is_fg,
                                    seconds=0.06,
                                )
                            if craft_acted:
                                crafting_clicks += 1
                                now_done = wall_time.monotonic()
                                craft_ctrl.on_acted(decision, now_done)
                                schedule.cooldowns["crafting"] = decision.cooldown
                                if crafting_clicks == 1 or crafting_clicks % 10 == 0:
                                    stage_labels = {
                                        "skip": "按 Esc 跳过制作动画",
                                        "continue": "点击「继续制作」返回图桌列表",
                                    }
                                    stage = stage_labels.get(decision.kind, decision.kind)
                                    self.log(
                                        f"辅助制作已触发 {crafting_clicks} 次（最近状态：{stage}，score={decision.primary_score:.2f}/{decision.secondary_score:.2f}）。",
                                        detail=True,
                                    )
                    schedule.checked("crafting", wall_time.monotonic(), acted=craft_acted)

                # Share one orange gift-badge scan across Footprints & Omnidex (only when Tab HUD is hidden).
                ui_claim_due = (
                    self._collection_vision is not None
                    and claim_helpers is not None
                    and ("footprints" in due or "encyclopedia" in due)
                )
                shared_badges: list[tuple[int, int]] | None = None
                if (
                    ui_claim_due
                    and not dialogue_active_now
                    and frame is not None
                    and adapter.foreground()
                    and not self.stopped
                    and _get_tab_visible() is not True
                ):
                    shared_badges = self._collection_vision.scan_gift_badges(frame)
                elif ui_claim_due and _get_tab_visible() is True:
                    # Back in 3D world -> reset per-visit reject/stall latches cleanly.
                    fp_reject_sig = None
                    fp_stalled_sig = None
                    enc_reject_sig = None
                    enc_stalled_sig = None

                if "footprints" in due and self._collection_vision is not None and claim_helpers is not None:
                    fp_acted = False
                    if (
                        shared_badges is not None
                        and frame is not None
                        and adapter.foreground()
                        and not self.stopped
                        and self._collection_vision.has_footprints_cue(
                            frame,
                            badges=shared_badges,
                            horizontal_scale=self.capture_horizontal_scale,
                        )
                    ):
                        hdr_sig = self._collection_vision.header_signature(
                            frame, claim_helpers.FOOTPRINTS_HEADER_ROI
                        )
                        body_sig = self._collection_vision.header_signature(
                            frame, (40, 68, 1200, 632)
                        )
                        is_rejected = (
                            fp_reject_sig is not None
                            and not self._collection_vision.sig_changed(fp_reject_sig, hdr_sig)
                        )
                        is_stalled = (
                            fp_stalled_sig is not None
                            and not self._collection_vision.sig_changed(fp_stalled_sig, body_sig)
                        )
                        if not is_rejected and not is_stalled:
                            on_fp = (
                                self.find_text(
                                    claim_helpers.FOOTPRINTS_HEADER_KEYWORDS,
                                    roi=claim_helpers.FOOTPRINTS_HEADER_ROI,
                                    frame=frame,
                                )
                                is not None
                            )
                            if not on_fp:
                                fp_reject_sig = hdr_sig
                            else:
                                fp_reject_sig = None
                                fp_aborted = False

                                def _fp_stopped() -> bool:
                                    nonlocal fp_aborted
                                    if self.stopped or not adapter.foreground():
                                        fp_aborted = True
                                        return True
                                    return False

                                perm_got, daily_got = claim_helpers.claim_footprints_current_page(
                                    self,
                                    self._collection_vision.badge_template,
                                    resident_mode=True,
                                    capture_fn=self._capture_assist,
                                    click_fn=lambda x, y, d: self._assist_click(adapter, x, y, d),
                                    scroll_fn=lambda x, y, dy, st, d: self._assist_scroll(
                                        adapter, x, y, dy, st, d
                                    ),
                                    swipe_fn=lambda x1, y1, x2, y2, dur, d: self._assist_swipe(
                                        adapter, x1, y1, x2, y2, dur, d
                                    ),
                                    sleep_fn=self._assist_pause,
                                    now_fn=wall_time.monotonic,
                                    is_stopped=_fp_stopped,
                                )
                                total_fp = perm_got + daily_got
                                if total_fp > 0:
                                    fp_acted = True
                                    fp_stalled_sig = None
                                    footprints_claims += total_fp
                                    detail_part = (
                                        f"（常驻 {perm_got} 项，每日绕圈 {daily_got} 次）"
                                        if daily_got > 0
                                        else ""
                                    )
                                    self.log(
                                        f"常驻足迹手册自动领取完成：本次领取 {total_fp} 项{detail_part}（累计 {footprints_claims} 项）。",
                                        detail=True,
                                    )
                                else:
                                    if not fp_aborted and not _fp_stopped():
                                        fp_stalled_sig = body_sig
                    schedule.checked("footprints", wall_time.monotonic(), acted=fp_acted)
                    if fp_acted:
                        now_fp = wall_time.monotonic()
                        for name in due:
                            if name != "footprints":
                                schedule.checked(name, now_fp, acted=False)
                        # The footprints claim run (scrolling/swiping) blocked for a while;
                        # clear the auto_jump missing-prompt streak like the rhythm path.
                        _reset_jump_prompt_missing_streak()
                        continue

                if "encyclopedia" in due and self._collection_vision is not None and claim_helpers is not None:
                    enc_acted = False
                    if (
                        shared_badges is not None
                        and frame is not None
                        and adapter.foreground()
                        and not self.stopped
                        and self._collection_vision.has_encyclopedia_cue(frame, badges=shared_badges)
                    ):
                        hdr_sig = self._collection_vision.header_signature(
                            frame, (20, 15, 270, 75)
                        )
                        body_sig = self._collection_vision.header_signature(
                            frame, claim_helpers.BADGE_SCAN_ROI
                        )
                        is_rejected = (
                            enc_reject_sig is not None
                            and not self._collection_vision.sig_changed(enc_reject_sig, hdr_sig)
                        )
                        is_stalled = (
                            enc_stalled_sig is not None
                            and not self._collection_vision.sig_changed(enc_stalled_sig, body_sig)
                        )
                        if not is_rejected and not is_stalled:
                            in_main = claim_helpers.is_encyclopedia_main_header(self, frame)
                            in_value_page = (
                                not in_main
                                and claim_helpers.is_encyclopedia_value_header(self, frame)
                            )
                            in_category = (
                                not in_main
                                and not in_value_page
                                and self.find_text(
                                    claim_helpers.ENCYCLOPEDIA_CATEGORY_KEYWORDS,
                                    roi=claim_helpers.ENCYCLOPEDIA_CATEGORY_HEADER_ROI,
                                    frame=frame,
                                )
                                is not None
                                and (
                                    claim_helpers.is_encyclopedia_bar_expanded(
                                        frame, self.capture_horizontal_scale
                                    )
                                    or self.find_text(
                                        "收集度",
                                        roi=claim_helpers.ENCYCLOPEDIA_CAPSULE_ROI,
                                        frame=frame,
                                    )
                                    is not None
                                )
                            )
                            if not in_main and not in_value_page and not in_category:
                                enc_reject_sig = hdr_sig
                            else:
                                enc_reject_sig = None
                                enc_click = lambda x, y, d: self._assist_click(adapter, x, y, d)
                                enc_scroll = lambda x, y, dy, st, d: self._assist_scroll(
                                    adapter, x, y, dy, st, d
                                )
                                enc_swipe = lambda x1, y1, x2, y2, dur, d: self._assist_swipe(
                                    adapter, x1, y1, x2, y2, dur, d
                                )
                                enc_press_key = lambda k, d: self._assist_press_key(adapter, k, d)
                                enc_aborted = False

                                def _enc_stopped() -> bool:
                                    nonlocal enc_aborted
                                    if self.stopped or not adapter.foreground():
                                        enc_aborted = True
                                        return True
                                    return False

                                if in_main:
                                    got = claim_helpers.claim_encyclopedia_main_page(
                                        self,
                                        self._collection_vision.badge_template,
                                        resident_mode=True,
                                        capture_fn=self._capture_assist,
                                        click_fn=enc_click,
                                        scroll_fn=enc_scroll,
                                        swipe_fn=enc_swipe,
                                        press_key_fn=enc_press_key,
                                        sleep_fn=self._assist_pause,
                                        now_fn=wall_time.monotonic,
                                        is_stopped=_enc_stopped,
                                    )
                                elif in_value_page:
                                    got = claim_helpers.claim_encyclopedia_collection_value_page(
                                        self,
                                        self._collection_vision.badge_template,
                                        return_to_main=False,
                                        capture_fn=self._capture_assist,
                                        click_fn=enc_click,
                                        press_key_fn=enc_press_key,
                                        sleep_fn=self._assist_pause,
                                        now_fn=wall_time.monotonic,
                                        is_stopped=_enc_stopped,
                                    )
                                else:
                                    got = claim_helpers.claim_encyclopedia_category_page(
                                        self,
                                        self._collection_vision.badge_template,
                                        return_to_main=False,
                                        capture_fn=self._capture_assist,
                                        click_fn=enc_click,
                                        scroll_fn=enc_scroll,
                                        swipe_fn=enc_swipe,
                                        press_key_fn=enc_press_key,
                                        sleep_fn=self._assist_pause,
                                        is_stopped=_enc_stopped,
                                    )
                                if got > 0:
                                    enc_acted = True
                                    enc_stalled_sig = None
                                    encyclopedia_claims += got
                                    self.log(
                                        f"常驻万象收藏自动领取完成：本次领取 {got} 项收藏奖励（累计 {encyclopedia_claims} 项）。",
                                        detail=True,
                                    )
                                else:
                                    if not enc_aborted and not _enc_stopped():
                                        post_frame = self._capture_assist()
                                        enc_stalled_sig = (
                                            self._collection_vision.header_signature(
                                                post_frame, claim_helpers.BADGE_SCAN_ROI
                                            )
                                            if post_frame is not None
                                            else body_sig
                                        )
                    schedule.checked("encyclopedia", wall_time.monotonic(), acted=enc_acted)
            return True

        try:
            if rhythm_on and rhythm_audio_on:
                rhythm_audio = self._open_rhythm_audio()
            if session is not None:
                with session.coalesce_stop_queries(0.2), session.background_observation():
                    return _loop()
            return _loop()
        except GameWindowClosed:
            self.log("游戏窗口已关闭，自动对话已暂停等待重连。")
            return True
        finally:
            if rhythm_audio is not None:
                try:
                    rhythm_audio.stop()
                except Exception:
                    pass   # the keys below are released all the same
            harvest_coord.finish_all()
            try:
                from maapetit.agent.telemetry import emit_event, record_task_metrics

                assist_dur = round(max(0.0, wall_time.monotonic() - assist_started), 1)
                assist_counts = {
                    "advances": advances,
                    "choice_blocks": choice_blocks,
                    "pickups": pickups,
                    "reels": reels,
                    "eats": eats,
                    "jumps": jumps,
                    "catches": catches,
                    "bugs": bugs,
                    "shore_catches": harvest_coord.shore_catches,
                    "insect_catches": harvest_coord.insect_catches,
                    "cooking_clicks": cooking_clicks,
                    "crafting_clicks": crafting_clicks,
                    "rhythm_runs": rhythm_runs,
                    "rhythm_rounds": rhythm_rounds,
                    "rhythm_notes": rhythm_notes,
                    "rhythm_failures": rhythm_failures,
                    "footprints_claims": footprints_claims,
                    "encyclopedia_claims": encyclopedia_claims,
                }
                if rhythm_bar_n > 0:
                    assist_counts["rhythm_avg_bar_sec"] = round(rhythm_bar_sum / rhythm_bar_n, 3)
                record_task_metrics(**assist_counts)
                if assist_dur >= 10.0:
                    emit_event(
                        "assist_summary",
                        {
                            "duration_s": assist_dur,
                            "enabled": sorted(intervals.keys()),
                            **assist_counts,
                        },
                    )
            except Exception:
                pass
            try:
                adapter.release()
            except Exception:
                pass
