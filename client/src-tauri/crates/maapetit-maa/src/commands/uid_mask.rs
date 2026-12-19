//! One desktop UID cover for the host's exclusive task reservation, including preparation.
use super::types::{ControllerConfig, MaaState};
use maapetit_config::AppConfigState;
use std::{
    sync::{mpsc, Arc, LazyLock},
    time::{Duration, Instant},
};
use windows::{
    core::{w, Result, HRESULT},
    Win32::{
        Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM},
        Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_CLOAKED},
        Graphics::Gdi::{ClientToScreen, GetStockObject, BLACK_BRUSH, HBRUSH},
        System::LibraryLoader::GetModuleHandleW,
        UI::{
            HiDpi::{SetThreadDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2},
            WindowsAndMessaging::*,
        },
    },
};

const FRAME: Duration = Duration::from_millis(32);
// Resident Assist checks for the end of a queue once a second. Keep the same
// popup while it hands off the window or resumes after a short queue.
const HANDOFF: Duration = Duration::from_millis(1500);

fn enabled(config: &serde_json::Value) -> bool {
    config["globalOptionValues"]["TaskUidMask"]["value"]
        .as_bool()
        .unwrap_or(true)
}

impl MaaState {
    /// Desktop and daemon both start the host scheduler. No polling when idle.
    pub fn watch_uid_mask(self: &Arc<Self>, config: &Arc<AppConfigState>) {
        let (tx, rx) = mpsc::sync_channel(1);
        if self.uid_mask.set(tx).is_err() {
            return;
        }
        let state = Arc::downgrade(self);
        let config = Arc::downgrade(config);
        let worker = std::thread::Builder::new()
            .name("uid-mask".into())
            .spawn(move || {
                // SAFETY: DPI awareness and the message queue belong to this dedicated thread.
                unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
                let mut mask = Mask::default();
                let mut last_error = None;
                loop {
                    let Some(state) = state.upgrade() else { break };
                    let Some(config) = config.upgrade() else {
                        break;
                    };
                    if state.runs.is_closed() {
                        break;
                    }
                    let show = enabled(&config.snapshot().value);
                    let target = state.uid_target(show);
                    let mut delay = FRAME;
                    if !show {
                        delay = Duration::from_millis(200);
                        mask = Mask::default();
                        last_error = None;
                    } else if let Err(error) = mask.sync(target, Instant::now()) {
                        delay = Duration::from_secs(1);
                        if new_failure(&mut last_error, error.code()) {
                            log::warn!("Cannot display UID cover: {error}");
                        }
                        mask = Mask::default();
                    } else if target != Target::Busy {
                        last_error = None;
                    }
                    // Do not keep the host or its configuration lock file alive while asleep.
                    drop(state);
                    drop(config);
                    if mask.window.is_some() {
                        // A window thread must service synchronous messages even between frames.
                        // SAFETY: No kernel handles, only this thread's message queue.
                        unsafe {
                            MsgWaitForMultipleObjectsEx(
                                None,
                                FRAME.as_millis() as u32,
                                QS_ALLINPUT,
                                MWMO_INPUTAVAILABLE,
                            );
                        }
                        pump_messages();
                    } else if target == Target::Idle {
                        if rx.recv().is_err() {
                            break;
                        }
                    } else if let Err(mpsc::RecvTimeoutError::Disconnected) = rx.recv_timeout(delay)
                    {
                        break;
                    }
                }
            });
        if let Err(error) = worker {
            log::warn!("Cannot start UID cover: {error}");
        }
    }

    pub(super) fn wake_uid_mask(&self) {
        if let Some(tx) = self.uid_mask.get() {
            // Coalesce notifications. The worker always reads the latest reservation.
            let _ = tx.try_send(());
        }
    }

    fn uid_target(&self, show: bool) -> Target {
        let Ok(instances) = self.instances.try_lock() else {
            return Target::Busy;
        };
        let Some(active) = instances
            .values()
            .find(|instance| instance.active_run.is_some())
        else {
            return Target::Idle;
        };
        if !show {
            return Target::Preparing;
        }
        let (Some(ControllerConfig::Win32 { handle, .. }), Some(controller)) =
            (&active.controller_config, &active.controller)
        else {
            return Target::Preparing;
        };
        let handle = *handle;
        let controller = controller.clone();
        drop(instances);
        if handle != 0 && controller.connected() {
            Target::Game(handle)
        } else {
            Target::Preparing
        }
    }
}

fn new_failure(previous: &mut Option<HRESULT>, code: HRESULT) -> bool {
    previous.replace(code) != Some(code)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Target {
    Idle,
    Preparing,
    Busy,
    Game(u64),
}

#[derive(Default)]
struct Mask {
    window: Option<Window>,
    last_connected: Option<Instant>,
}

impl Mask {
    fn sync(&mut self, target: Target, now: Instant) -> Result<()> {
        match target {
            Target::Game(handle) => {
                let game = HWND(handle as _);
                // SAFETY: IsWindow accepts stale handles, including a game closed mid-run.
                if !unsafe { IsWindow(Some(game)) }.as_bool() {
                    self.window = None;
                    return Ok(());
                }
                self.last_connected = Some(now);
                if self
                    .window
                    .as_ref()
                    .is_none_or(|w| w.game != game || !w.alive())
                {
                    self.window = Some(Window::new(game)?);
                }
            }
            Target::Idle | Target::Preparing => {
                if self
                    .last_connected
                    .is_none_or(|seen| now.duration_since(seen) >= HANDOFF)
                {
                    self.window = None;
                }
            }
            Target::Busy => {} // Never flicker just because another thread is using the instance table.
        }
        if let Some(window) = &mut self.window {
            if window.alive() {
                window.position()?;
            } else {
                self.window = None;
            }
        }
        Ok(())
    }
}

fn pump_messages() {
    let mut msg = MSG::default();
    // SAFETY: Only service the calling thread's queue, with a valid MSG buffer.
    unsafe {
        while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}

// Hidden game helpers and windows on another monitor cannot cover the game.
// Using them as insertion points can fail with ERROR_ACCESS_DENIED when they
// belong to an elevated process.
fn visible_above(game: HWND) -> Result<Option<HWND>> {
    let mut area = RECT::default();
    // SAFETY: The destination is a local RECT, and the game may close at any time.
    unsafe { GetWindowRect(game, &mut area)? };
    let mut current = game;
    // Bound the walk in case the Z order changes under us.
    for _ in 0..512 {
        // SAFETY: These window queries accept handles from other processes.
        unsafe {
            let Ok(next) = GetWindow(current, GW_HWNDPREV) else {
                return Ok(None);
            };
            let mut rect = RECT::default();
            if IsWindowVisible(next).as_bool()
                && !IsIconic(next).as_bool()
                && GetWindowRect(next, &mut rect).is_ok()
                && rect.left < area.right
                && rect.right > area.left
                && rect.top < area.bottom
                && rect.bottom > area.top
            {
                return Ok(Some(next));
            }
            current = next;
        }
    }
    Err(windows::core::Error::from(
        windows::Win32::Foundation::ERROR_RETRY.to_hresult(),
    ))
}

struct Window {
    game: HWND,
    hwnd: HWND,
    bounds: Option<(i32, i32, i32, i32)>,
}

// The windows crate wraps DefWindowProcW in a Rust ABI function.
unsafe extern "system" fn window_proc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    unsafe { DefWindowProcW(hwnd, msg, w, l) }
}

impl Window {
    fn new(game: HWND) -> Result<Self> {
        const CLASS: windows::core::PCWSTR = w!("MaaPetitUidMask");
        static REGISTERED: LazyLock<Result<()>> = LazyLock::new(|| {
            // SAFETY: class name, default procedure and stock brush live for the whole process.
            unsafe {
                let class = WNDCLASSW {
                    lpfnWndProc: Some(window_proc),
                    hInstance: GetModuleHandleW(None)?.into(),
                    hbrBackground: HBRUSH(GetStockObject(BLACK_BRUSH).0),
                    lpszClassName: CLASS,
                    ..Default::default()
                };
                if RegisterClassW(&class) == 0 {
                    return Err(windows::core::Error::from_win32());
                }
            }
            Ok(())
        });
        REGISTERED.clone()?;
        // SAFETY: All operations run on the creating thread. Keep the popup unowned
        // so Windows never attaches our input queue to the game's UI thread.
        unsafe {
            let hwnd = CreateWindowExW(
                WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT,
                CLASS,
                w!(""),
                WS_POPUP,
                0,
                0,
                1,
                1,
                None,
                None,
                Some(GetModuleHandleW(None)?.into()),
                None,
            )?;
            let window = Self {
                game,
                hwnd,
                bounds: None,
            };
            SetLayeredWindowAttributes(hwnd, COLORREF(0), 255, LWA_ALPHA)?;
            Ok(window)
        }
    }

    fn alive(&self) -> bool {
        // SAFETY: Either handle may have become stale since the previous frame.
        unsafe { IsWindow(Some(self.hwnd)).as_bool() && IsWindow(Some(self.game)).as_bool() }
    }

    fn position(&mut self) -> Result<()> {
        let mut area = RECT::default();
        let mut origin = POINT::default();
        let mut cloaked = 0u32;
        // SAFETY: Output buffers are local. Windows on other virtual desktops can
        // still have WS_VISIBLE, so also check the compositor's visibility flag.
        unsafe {
            let _ = DwmGetWindowAttribute(
                self.game,
                DWMWA_CLOAKED,
                (&raw mut cloaked).cast(),
                size_of::<u32>() as u32,
            );
            if cloaked != 0
                || IsIconic(self.game).as_bool()
                || !IsWindowVisible(self.game).as_bool()
            {
                self.hide();
                return Ok(());
            }
            GetClientRect(self.game, &mut area)?;
            ClientToScreen(self.game, &mut origin).ok()?;
        }
        let [x, y, right, bottom] = maapetit_telemetry::uid_mask_bounds(
            area.right.max(0) as u32,
            area.bottom.max(0) as u32,
        )
        .map_err(|_| windows::core::Error::from(windows::Win32::Foundation::E_INVALIDARG))?;
        if x >= right || y >= bottom {
            self.hide();
            return Ok(());
        }
        let bounds = (
            origin.x + x as i32,
            origin.y + y as i32,
            (right - x) as i32,
            (bottom - y) as i32,
        );
        // SAFETY: Only reposition our own popup. Follow the game's place in the
        // Z order even when Alt-Tab changes it without changing the client rectangle.
        unsafe {
            let topmost = |hwnd| GetWindowLongW(hwnd, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST.0 != 0;
            let flags = SWP_NOACTIVATE | SWP_NOOWNERZORDER;
            // HWND_TOP can leave a non-activating popup behind the foreground
            // game. While it has focus, raise only our cover. On focus loss
            // immediately return to the game's own band and visible Z order.
            let foreground = GetForegroundWindow() == self.game;
            let game_topmost = topmost(self.game);
            let cover_topmost = foreground || game_topmost;
            if topmost(self.hwnd) != cover_topmost {
                let band = if cover_topmost {
                    HWND_TOPMOST
                } else {
                    HWND_NOTOPMOST
                };
                SetWindowPos(
                    self.hwnd,
                    Some(band),
                    0,
                    0,
                    0,
                    0,
                    flags | SWP_NOMOVE | SWP_NOSIZE,
                )?;
            }
            // A topmost cover already sits above a normal foreground game.
            // Do not reorder unrelated topmost windows in this case.
            let above = visible_above(self.game)?;
            let in_place = (foreground && !game_topmost) || above == Some(self.hwnd);
            if in_place && self.bounds == Some(bounds) && IsWindowVisible(self.hwnd).as_bool() {
                return Ok(());
            }
            let mut flags = flags | SWP_SHOWWINDOW;
            let after = if in_place {
                flags |= SWP_NOZORDER;
                None
            } else {
                // HWND_TOP keeps the popup in its own band when the adjacent
                // window is topmost but the game is not.
                Some(
                    above
                        .filter(|&h| topmost(h) == game_topmost)
                        .unwrap_or(HWND_TOP),
                )
            };
            SetWindowPos(
                self.hwnd, after, bounds.0, bounds.1, bounds.2, bounds.3, flags,
            )?;
            self.bounds = Some(bounds);
        }
        Ok(())
    }

    fn hide(&mut self) {
        if self.bounds.take().is_some() {
            // SAFETY: Called on the thread that created the window.
            unsafe {
                let _ = ShowWindow(self.hwnd, SW_HIDE);
            }
        }
    }
}

impl Drop for Window {
    fn drop(&mut self) {
        // SAFETY: The popup is created and destroyed on the same thread.
        unsafe {
            let _ = DestroyWindow(self.hwnd);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn task_setting_is_opt_out_even_for_existing_profiles() {
        assert!(enabled(&json!({})));
        assert!(enabled(&json!({"globalOptionValues": {}})));
        for value in [true, false] {
            assert_eq!(
                enabled(
                    &json!({"globalOptionValues":{"TaskUidMask":{"type":"switch","value":value}}})
                ),
                value
            );
        }
    }

    #[test]
    fn repeated_failures_warn_only_on_change_or_after_recovery() {
        use windows::Win32::Foundation::{E_ACCESSDENIED, E_INVALIDARG};
        let mut previous = None;
        assert!(new_failure(&mut previous, E_ACCESSDENIED));
        assert!(!new_failure(&mut previous, E_ACCESSDENIED));
        assert!(new_failure(&mut previous, E_INVALIDARG));
        previous = None;
        assert!(new_failure(&mut previous, E_INVALIDARG));
    }

    #[test]
    fn no_cover_for_unconnected_or_idle_instances() {
        let state = Arc::new(MaaState::default());
        let events = crate::EventBus::new(8);
        for trigger in [
            crate::RunTrigger::Manual,
            crate::RunTrigger::Startup,
            crate::RunTrigger::Schedule,
        ] {
            let run = crate::ActiveRun {
                id: "run".into(),
                trigger,
                started_at: 0,
                policy: None,
            };
            let reservation = crate::Reservation::acquire(&state, "test", run, &events).unwrap();
            assert!(state.uid_target(true) == Target::Preparing);
            drop(reservation);
            assert!(state.uid_target(true) == Target::Idle);
        }
    }

    #[test]
    fn cover_tracks_client_and_survives_same_window_handoff() -> Result<()> {
        // Offscreen top-level window, independent of any real game or monitor layout.
        unsafe {
            let game = CreateWindowExW(
                WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
                w!("STATIC"),
                w!(""),
                WS_POPUP,
                -12000,
                -9000,
                1280,
                720,
                None,
                None,
                None,
                None,
            )?;
            let _ = ShowWindow(game, SW_SHOWNOACTIVATE);
            let now = Instant::now();
            let mut mask = Mask::default();
            let target = Target::Game(game.0 as u64);
            mask.sync(target, now)?;
            let bar = mask.window.as_ref().unwrap().hwnd;
            assert!(GetWindow(bar, GW_OWNER).is_err());
            assert_eq!(visible_above(game)?, Some(bar));
            let styles = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW;
            assert_eq!(GetWindowLongW(bar, GWL_EXSTYLE) as u32 & styles.0, styles.0);
            for (width, height, w, h) in [
                (1280, 720, 140, 20),
                (1920, 1080, 210, 30),
                (3840, 2160, 420, 60),
                (1920, 1200, 210, 30),
                (2560, 1080, 210, 30),
                (3440, 1440, 280, 40),
                (5120, 1440, 280, 40),
                (1600, 1200, 175, 25),
                (2160, 1440, 236, 34),
            ] {
                let (x, y) = (-14000 + height, -10000);
                SetWindowPos(
                    game,
                    None,
                    x,
                    y,
                    width,
                    height,
                    SWP_NOZORDER | SWP_NOACTIVATE,
                )?;
                mask.sync(target, now)?;
                pump_messages();
                let mut rect = RECT::default();
                GetWindowRect(bar, &mut rect)?;
                assert_eq!(
                    (rect.left, rect.top, rect.right, rect.bottom),
                    (x + width - w, y + height - h, x + width, y + height)
                );
                assert!(IsWindowVisible(bar).as_bool());
            }
            // Simulate another application moving between the popup and the game.
            let other = CreateWindowExW(
                WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
                w!("STATIC"),
                w!(""),
                WS_POPUP,
                -12000,
                -9000,
                640,
                480,
                None,
                None,
                None,
                None,
            )?;
            // A hidden helper inserted between the game and its cover must
            // not become the anchor or cause a redundant Z-order change.
            SetWindowPos(
                other,
                Some(bar),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )?;
            assert_eq!(GetWindow(game, GW_HWNDPREV)?, other);
            mask.sync(target, now)?;
            assert_eq!(GetWindow(game, GW_HWNDPREV)?, other);
            assert_eq!(visible_above(game)?, Some(bar));
            // A visible but disjoint window is also irrelevant to the cover.
            SetWindowPos(
                other,
                Some(bar),
                -18000,
                -9000,
                640,
                480,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )?;
            mask.sync(target, now)?;
            assert_eq!(GetWindow(game, GW_HWNDPREV)?, other);
            assert_eq!(visible_above(game)?, Some(bar));
            let mut cover_rect = RECT::default();
            GetWindowRect(bar, &mut cover_rect)?;
            SetWindowPos(
                other,
                Some(bar),
                cover_rect.left,
                cover_rect.top,
                640,
                480,
                SWP_NOACTIVATE,
            )?;
            mask.sync(target, now)?;
            assert_eq!(visible_above(game)?, Some(bar));
            assert_eq!(visible_above(bar)?, Some(other));
            DestroyWindow(other)?;
            for band in [HWND_TOPMOST, HWND_NOTOPMOST] {
                SetWindowPos(
                    game,
                    Some(band),
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )?;
                mask.sync(target, now)?;
                // Windows may decline to raise a background process. The mask
                // must match the game's actual band, even when the request was ignored.
                assert_eq!(
                    GetWindowLongW(bar, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST.0,
                    GetWindowLongW(game, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST.0
                );
                assert_eq!(visible_above(game)?, Some(bar));
            }

            let _ = ShowWindow(game, SW_SHOWMINNOACTIVE);
            mask.sync(target, now)?;
            assert!(!IsWindowVisible(bar).as_bool());
            let _ = ShowWindow(game, SW_SHOWNOACTIVATE);
            mask.sync(target, now)?;
            assert!(IsWindowVisible(bar).as_bool());
            let _ = ShowWindow(game, SW_HIDE);
            mask.sync(target, now)?;
            assert!(!IsWindowVisible(bar).as_bool());
            let _ = ShowWindow(game, SW_SHOWNOACTIVATE);
            mask.sync(target, now)?;
            mask.sync(Target::Idle, now + Duration::from_millis(100))?;
            mask.sync(Target::Preparing, now + Duration::from_secs(1))?;
            mask.sync(target, now + Duration::from_secs(1))?;
            assert_eq!(mask.window.as_ref().unwrap().hwnd, bar);
            assert!(IsWindowVisible(bar).as_bool());
            mask.sync(Target::Idle, now + Duration::from_secs(1) + HANDOFF)?;
            assert!(!IsWindow(Some(bar)).as_bool());
            mask.sync(target, now + Duration::from_secs(3))?;
            DestroyWindow(game)?;
            mask.sync(target, now + Duration::from_secs(4))?;
            assert!(mask.window.is_none());
        }
        Ok(())
    }
}
