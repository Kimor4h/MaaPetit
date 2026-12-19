//! One desktop UID cover for the host's exclusive task reservation, including preparation.
use super::types::{ControllerConfig, MaaState};
use maapetit_config::AppConfigState;
use std::{
    sync::{mpsc, Arc, LazyLock},
    time::{Duration, Instant},
};
use windows::{
    core::{w, Result},
    Win32::{
        Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM},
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
// owned popup while it hands off the window or resumes after a short queue.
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
                    } else if let Err(error) = mask.sync(target, Instant::now()) {
                        delay = Duration::from_secs(1);
                        log::warn!("Cannot display UID cover: {error}");
                        mask = Mask::default();
                    }
                    pump_messages();
                    // Do not keep the host or its configuration lock file alive while asleep.
                    drop(state);
                    drop(config);
                    if mask.window.is_some() || target != Target::Idle {
                        if let Err(mpsc::RecvTimeoutError::Disconnected) = rx.recv_timeout(delay) {
                            break;
                        }
                    } else if rx.recv().is_err() {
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
                let owner = HWND(handle as _);
                // SAFETY: IsWindow accepts stale handles, including a game closed mid-run.
                if !unsafe { IsWindow(Some(owner)) }.as_bool() {
                    self.window = None;
                    return Ok(());
                }
                self.last_connected = Some(now);
                if self
                    .window
                    .as_ref()
                    .is_none_or(|w| w.owner != owner || !w.alive())
                {
                    self.window = Some(Window::new(owner)?);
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

struct Window {
    owner: HWND,
    hwnd: HWND,
    bounds: Option<(i32, i32, i32, i32)>,
}

// The windows crate wraps DefWindowProcW in a Rust ABI function.
unsafe extern "system" fn window_proc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    unsafe { DefWindowProcW(hwnd, msg, w, l) }
}

impl Window {
    fn new(owner: HWND) -> Result<Self> {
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
        // SAFETY: All window operations run on the creating thread. An owned, non-topmost
        // popup stays above the game without obscuring other applications.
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
                Some(owner),
                None,
                Some(GetModuleHandleW(None)?.into()),
                None,
            )?;
            let window = Self {
                owner,
                hwnd,
                bounds: None,
            };
            SetLayeredWindowAttributes(hwnd, COLORREF(0), 255, LWA_ALPHA)?;
            Ok(window)
        }
    }

    fn alive(&self) -> bool {
        // SAFETY: The system can destroy the owned popup when the game exits.
        unsafe { IsWindow(Some(self.hwnd)).as_bool() && IsWindow(Some(self.owner)).as_bool() }
    }

    fn position(&mut self) -> Result<()> {
        let mut area = RECT::default();
        let mut origin = POINT::default();
        // SAFETY: The output buffers are local. Client coordinates are physical pixels.
        let visible = unsafe {
            !IsIconic(self.owner).as_bool()
                && IsWindowVisible(self.owner).as_bool()
                && GetClientRect(self.owner, &mut area).is_ok()
                && ClientToScreen(self.owner, &mut origin).as_bool()
        };
        let [x, y, right, bottom] = maapetit_telemetry::uid_mask_bounds(
            area.right.max(0) as u32,
            area.bottom.max(0) as u32,
        )
        .map_err(|_| windows::core::Error::from(windows::Win32::Foundation::E_INVALIDARG))?;
        if !visible || x >= right || y >= bottom {
            if self.bounds.take().is_some() {
                unsafe {
                    let _ = ShowWindow(self.hwnd, SW_HIDE);
                }
            }
            return Ok(());
        }
        let bounds = (
            origin.x + x as i32,
            origin.y + y as i32,
            (right - x) as i32,
            (bottom - y) as i32,
        );
        if self.bounds != Some(bounds) || !unsafe { IsWindowVisible(self.hwnd) }.as_bool() {
            unsafe {
                SetWindowPos(
                    self.hwnd,
                    None,
                    bounds.0,
                    bounds.1,
                    bounds.2,
                    bounds.3,
                    SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOOWNERZORDER | SWP_SHOWWINDOW,
                )?;
            }
            self.bounds = Some(bounds);
        }
        Ok(())
    }
}

impl Drop for Window {
    fn drop(&mut self) {
        // SAFETY: The owned popup is created and destroyed on the same thread.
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
        assert!(enabled(
            &json!({"settings":{"exploration":{"AssistUidMask":false}}})
        ));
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
            assert_eq!(GetWindow(bar, GW_OWNER)?, game);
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
