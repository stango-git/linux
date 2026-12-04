#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only OR MIT
"""Exercise production G16 retire_oldest() user-mapping guard release on aborted flights."""
from common import kernel_root, output_dir, rustc, sha
import argparse
import json
import subprocess

ROOT = kernel_root()
POLL_SRC = (ROOT / 'drivers/gpu/drm/asahi/g16/poll.rs').read_text()
JOB_SRC = (ROOT / 'drivers/gpu/drm/asahi/g16/job.rs').read_text()
MMU_LIFETIME_SRC = (ROOT / 'drivers/gpu/drm/asahi/mmu/lifetime.rs').read_text()
LOGIC_PATH = ROOT / 'drivers/gpu/drm/asahi/g16/recovery/logic.rs'
OUT = output_dir()


def item(declaration, text):
    start = text.index(declaration)
    at = text.index('{', start)
    depth, end = 1, at + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


def fn_from(marker, text):
    idx = text.index(marker)
    start = text.rfind('\n', 0, idx) + 1
    at = text.index('{', idx)
    depth, end = 1, at + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


retire_oldest_src = fn_from('pub(crate) fn retire_oldest(', POLL_SRC)
job_methods_src = '\n'.join([
    fn_from('pub(crate) fn note_aborted(', JOB_SRC),
    fn_from('pub(crate) fn has_aborted(', JOB_SRC),
    fn_from('pub(crate) fn release_mapping_guard(', JOB_SRC),
    fn_from('pub(crate) fn note_full_retirement(', JOB_SRC),
    fn_from('pub(crate) fn mark_terminal_retired(', JOB_SRC),
])

harness = r'''
#![allow(dead_code, unused_variables, unused_mut)]
use core::ops::{Deref, DerefMut};
use core::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

mod recovery {
    #[path = "__LOGIC_PATH__"]
    pub(crate) mod logic;
}
use recovery::logic::Retirement;

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
struct Error(i32);
type Result<T = ()> = core::result::Result<T, Error>;
const EIO: Error = Error(-5);
const EINVAL: Error = Error(-22);
const EOVERFLOW: Error = Error(-75);

mod hw {
    pub mod sizes {
        pub const COMPUTE_PIPES: usize = 16;
        pub const RENDER_PAIRS: usize = 8;
    }
}
mod command {
    pub const RENDER: usize = 0;
    pub const COMPUTE: usize = 1;
}

#[derive(Copy, Clone, Default)]
struct Claims {
    slot: [u8; 4],
    slot_count: u8,
    pass: [u8; 4],
}

struct PbEpoch;
impl PbEpoch {
    fn retire_flight(&self) {}
}

struct Resources {
    discard_calls: AtomicU32,
}
impl Resources {
    fn new() -> Self {
        Self { discard_calls: AtomicU32::new(0) }
    }
    fn shared_compute_uma(&self) -> Option<usize> { None }
    fn note_pb_retired(&self, _slot: usize, _uma: u64, _renders: u32) -> Result { Ok(()) }
    fn discard_unpublished_renders(&self) {
        self.discard_calls.fetch_add(1, Ordering::AcqRel);
    }
}

struct Progress {
    count: AtomicU32,
    sent: AtomicU32,
    next: AtomicU32,
    pending: AtomicBool,
}
impl Progress {
    fn new(count: u32, sent: u32, pending: bool) -> Self {
        Self {
            count: AtomicU32::new(count),
            sent: AtomicU32::new(sent),
            next: AtomicU32::new(0),
            pending: AtomicBool::new(pending),
        }
    }
    fn count(&self) -> u32 { self.count.load(Ordering::Relaxed) }
    fn sent(&self) -> u32 { self.sent.load(Ordering::Relaxed) }
    fn next(&self) -> u32 { self.next.load(Ordering::Relaxed) }
    fn is_pending(&self) -> bool { self.pending.load(Ordering::Relaxed) }
}

struct QueueState;

struct GuardToken;
struct GuardSlot(Mutex<Option<GuardToken>>);
impl GuardSlot {
    fn lock(&self) -> std::sync::MutexGuard<'_, Option<GuardToken>> { self.0.lock().unwrap() }
}

struct Job {
    id: u64,
    queue: Arc<QueueState>,
    progress: Progress,
    resources: Resources,
    full_retired: AtomicU64,
    terminal_retired: AtomicBool,
    aborted: AtomicBool,
    guard: GuardSlot,
    latched: Mutex<Vec<Result>>,
}

impl Job {
    fn new(id: u64, queue: Arc<QueueState>, count: u32, sent: u32, pending: bool) -> Arc<Self> {
        Arc::new(Self {
            id,
            queue,
            progress: Progress::new(count, sent, pending),
            resources: Resources::new(),
            full_retired: AtomicU64::new(0),
            terminal_retired: AtomicBool::new(false),
            aborted: AtomicBool::new(false),
            guard: GuardSlot(Mutex::new(Some(GuardToken))),
            latched: Mutex::new(Vec::new()),
        })
    }

    fn guard_released(&self) -> bool {
        self.guard.lock().is_none()
    }

    fn waits_on_queue(&self, _queue: &Arc<QueueState>) -> bool { false }
    fn command_retired(&self, _idx: u32) -> Result { Ok(()) }

    __JOB_METHODS__
}

struct Flight {
    job: Arc<Job>,
    group: Vec<Arc<Job>>,
    first: usize,
    count: usize,
    computes: u32,
    renders: u32,
    compute_pipe: u8,
    render_pair: u8,
    claims: Claims,
    doomed: bool,
    published_ns: u64,
    pb: Option<Arc<PbEpoch>>,
    pb_slot: u32,
    pb_seq: u64,
    pb_binding: u64,
    uma_submitted: u64,
    cstamp: [u32; 1],
    r_ta_stamp: [u32; 1],
    r_fs_stamp: [u32; 1],
}

impl Flight {
    fn new(job: Arc<Job>, first: usize, count: usize, renders: u32) -> Self {
        Self {
            job,
            group: Vec::new(),
            first,
            count,
            computes: if renders == 0 { count as u32 } else { 0 },
            renders,
            compute_pipe: 0,
            render_pair: 0,
            claims: Claims::default(),
            doomed: false,
            published_ns: 1,
            pb: Some(Arc::new(PbEpoch)),
            pb_slot: 0,
            pb_seq: 1,
            pb_binding: 1,
            uma_submitted: 0,
            cstamp: [0x100],
            r_ta_stamp: [0x100],
            r_fs_stamp: [0x100],
        }
    }
}

struct FlightVec(Vec<Flight>);
impl FlightVec {
    fn remove(&mut self, index: usize) -> Result<Flight> {
        Ok(self.0.remove(index))
    }
}
impl Deref for FlightVec {
    type Target = Vec<Flight>;
    fn deref(&self) -> &Self::Target { &self.0 }
}
impl DerefMut for FlightVec {
    fn deref_mut(&mut self) -> &mut Self::Target { &mut self.0 }
}

type Completions = Vec<(u64, Result, bool)>;
fn complete(done: &mut Completions, job: &Arc<Job>, result: Result) {
    if done.iter().any(|(id, _, _)| *id == job.id) {
        return;
    }
    let released_before = job.guard_released();
    job.latched.lock().unwrap().push(result);
    done.push((job.id, result, released_before));
}

struct Engine {
    flights: FlightVec,
    pending: Vec<Arc<Job>>,
    retained: Vec<Arc<Job>>,
    retired_ticks: [u64; 4],
    shared: Option<Arc<Shared>>,
    stats: Stats,
}

struct Shared { feed: Feed }
impl Shared { fn note_flight_us(&self, _us: u32) {} }
struct Feed;
impl Feed { fn note_flight(&self, _pub_ns: u64, _now: u64) {} }
#[derive(Default)]
struct Stats { idle_from_ns: u64, jobs: u64, job_cmds: u64, job_max: u64 }
struct Power { utilization: Util }
impl Power {
    fn note_clpc_idle(&self, _ns: u64) {}
    fn report_work(&self, _busy: bool) {}
}
struct Util;
impl Util { fn idle(&self, _ns: u64) {} }

struct Slots { quarantined: u32, dirty: u32 }
impl Slots {
    fn retire(&mut self, _c: &mut Claims) -> Result { Ok(()) }
    fn quarantine(&mut self, _c: &mut Claims) { self.quarantined += 1; }
    fn mark_dirty(&mut self, _c: &Claims) { self.dirty += 1; }
    fn retire_compute_uma(&mut self, _c: &Claims, _s: usize, _n: u32) {}
    fn retire_private_uma(&mut self, _c: &Claims) {}
    fn compute_exhausted(&self) -> bool { false }
    fn render_exhausted(&self) -> bool { false }
    fn note_render_retired(&mut self) {}
}

struct Pools { quarantined: u32 }
impl Pools {
    fn retire_flight(&mut self, _k: usize, _seq: u64, _ep: &Arc<PbEpoch>, _b: u64, _ok: bool) -> Result { Ok(()) }
    fn quarantine_flight(&mut self, _k: usize, _pb: Option<Arc<PbEpoch>>) { self.quarantined += 1; }
    fn exhausted(&self) -> bool { false }
}

struct LastRetired;
impl LastRetired { fn push(&mut self, _stage: usize, _stamp: u32) {} }

struct Recovery {
    failed: Option<Error>,
    affected_full_receipts: u64,
    aborted_receipts: u64,
    last_retired: LastRetired,
}
impl Recovery {
    fn failed(&self) -> Option<Error> { self.failed }
}

fn now_ns() -> u64 { 100 }

struct Firmware {
    engine: Engine,
    slots: Slots,
    pools: Pools,
    recovery: Recovery,
    power: Power,
    fail_stops: u32,
}

impl Firmware {
    fn new() -> Self {
        Self {
            engine: Engine {
                flights: FlightVec(Vec::new()),
                pending: Vec::new(),
                retained: Vec::new(),
                retired_ticks: [0; 4],
                shared: None,
                stats: Stats::default(),
            },
            slots: Slots { quarantined: 0, dirty: 0 },
            pools: Pools { quarantined: 0 },
            recovery: Recovery {
                failed: None,
                affected_full_receipts: 0,
                aborted_receipts: 0,
                last_retired: LastRetired,
            },
            power: Power { utilization: Util },
            fail_stops: 0,
        }
    }

    fn stat_retire(&mut self, _f: &Flight, _ticks: [u64; 4]) {}
    fn sync_quarantine_hints(&self) {}
    fn mark_class_unavailable(&mut self, _class: usize, _error: Error) {}
    fn publish_timestamps(&self, _f: &Flight, _c: &Claims) -> Result { Ok(()) }
    fn renew_render_deadline(&mut self) {}
    fn renew_compute_pipe_deadline(&mut self, _pipe: usize) {}
    fn retain(&mut self, job: &Arc<Job>) {
        if !self.engine.retained.iter().any(|k| Arc::ptr_eq(k, job)) {
            self.engine.retained.push(job.clone());
        }
    }
    fn fail_stop(&mut self, _error: Error, _done: &mut Completions) {
        self.fail_stops += 1;
        self.recovery.failed = Some(_error);
    }
}

mod poll {
    use super::*;
    impl Firmware {
        __RETIRE_OLDEST__
    }
}

#[test]
fn single_aborted_flight_retains_job_and_releases_guard_after_completion_latch() {
    let mut fw = Firmware::new();
    let q = Arc::new(QueueState);
    let job = Job::new(1, q, 1, 1, false);
    fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 1));
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);

    assert_eq!(fw.fail_stops, 0);
    assert_eq!(fw.recovery.aborted_receipts, 1);
    assert_eq!(fw.pools.quarantined, 1);
    assert_eq!(fw.slots.quarantined, 1);
    assert_eq!(fw.engine.retained.len(), 1);
    assert!(job.has_aborted());
    // complete() saw the guard still present to quarantine before release_mapping_guard() dropped it.
    assert_eq!(done, vec![(1, Err(EIO), false)]);
    assert!(job.guard_released(), "user mapping guard must release after surviving recovery abort");
}

#[test]
fn folded_horizon_group_job_also_releases_guard_on_abort() {
    let mut fw = Firmware::new();
    let q = Arc::new(QueueState);
    let primary = Job::new(10, q.clone(), 1, 1, false);
    let folded = Job::new(11, q, 1, 1, false);
    let mut flight = Flight::new(primary.clone(), 0, 1, 0);
    flight.group.push(folded.clone());
    fw.engine.flights.push(flight);
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);

    assert_eq!(fw.fail_stops, 0);
    assert_eq!(fw.engine.retained.len(), 2);
    assert!(primary.guard_released());
    assert!(folded.guard_released());
    assert_eq!(done, vec![(10, Err(EIO), false), (11, Err(EIO), false)]);
}

#[test]
fn multi_flight_job_holds_guard_until_last_flight_retires_without_false_terminal_proof() {
    for second_receipt in [Retirement::Full, Retirement::Aborted] {
        let mut fw = Firmware::new();
        let q = Arc::new(QueueState);
        let job = Job::new(20, q, 2, 2, false);
        fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 0));
        fw.engine.flights.push(Flight::new(job.clone(), 1, 1, 0));
        let mut done = Completions::new();

        fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);
        assert_eq!(fw.fail_stops, 0);
        assert!(job.has_aborted());
        assert!(!job.guard_released(), "guard must stay pinned while Flight 1 is still in flight");

        fw.retire_oldest(0, second_receipt, Err(EIO), &mut done);
        assert_eq!(fw.fail_stops, 0, "must not call mark_terminal_retired after an earlier abort");
        assert!(job.guard_released(), "guard must release once last flight of aborted job retires");
    }
}

#[test]
fn fail_stopped_device_keeps_aborted_mapping_guard_retained() {
    let mut fw = Firmware::new();
    fw.recovery.failed = Some(EIO);
    let q = Arc::new(QueueState);
    let job = Job::new(30, q, 1, 1, false);
    fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 1));
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);

    assert!(job.has_aborted());
    assert!(!job.guard_released(), "fail-stop must keep aborted job guard retained until reboot");
}

#[test]
fn affected_full_receipt_does_not_retain_job() {
    let mut fw = Firmware::new();
    let q = Arc::new(QueueState);
    let job = Job::new(40, q, 1, 1, false);
    fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 1));
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Full, Err(EIO), &mut done);

    assert_eq!(fw.fail_stops, 0);
    assert!(!job.has_aborted());
    assert!(fw.engine.retained.is_empty());
    assert!(job.terminal_retired.load(Ordering::Acquire));
    assert!(!job.guard_released(), "non-aborted job drops its guard naturally when outer Arc drops");
}

#[test]
fn aborted_multi_command_job_discards_pending_commands_and_releases_guard() {
    let mut fw = Firmware::new();
    let q = Arc::new(QueueState);
    let job = Job::new(50, q, 3, 2, true);
    fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 1));
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);

    assert_eq!(fw.fail_stops, 0);
    assert_eq!(job.resources.discard_calls.load(Ordering::Acquire), 1);
    assert!(!job.progress.is_pending(), "pending commands must be discarded on abort");
    assert!(job.has_aborted());
    assert!(!job.terminal_retired.load(Ordering::Acquire));
    assert_eq!(done, vec![(50, Err(EIO), false)]);
    assert!(job.guard_released());
    assert_eq!(fw.engine.retained.len(), 1);
}

#[test]
fn reverse_multi_flight_order_full_then_aborted_releases_guard() {
    let mut fw = Firmware::new();
    let q = Arc::new(QueueState);
    let job = Job::new(60, q, 2, 2, false);
    fw.engine.flights.push(Flight::new(job.clone(), 0, 1, 1));
    fw.engine.flights.push(Flight::new(job.clone(), 1, 1, 1));
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Full, Err(EIO), &mut done);
    assert!(!job.has_aborted());
    assert!(!job.guard_released(), "guard must stay pinned while second flight is live");
    assert!(fw.engine.retained.is_empty());
    assert!(!job.terminal_retired.load(Ordering::Acquire));
    assert_eq!(done, vec![(60, Err(EIO), false)]);

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);
    assert!(job.has_aborted());
    assert!(job.guard_released(), "last flight aborting must release mapping guard");
    assert!(!job.terminal_retired.load(Ordering::Acquire));
    assert_eq!(fw.engine.retained.len(), 1);
}

#[test]
fn fail_stopped_device_keeps_folded_group_guard_retained() {
    let mut fw = Firmware::new();
    fw.recovery.failed = Some(EIO);
    let q = Arc::new(QueueState);
    let j1 = Job::new(70, q.clone(), 1, 1, false);
    let j2 = Job::new(71, q, 1, 1, false);
    let mut flight = Flight::new(j1.clone(), 0, 1, 1);
    flight.group.push(j2.clone());
    fw.engine.flights.push(flight);
    let mut done = Completions::new();

    fw.retire_oldest(0, Retirement::Aborted, Err(EIO), &mut done);

    assert_eq!(fw.fail_stops, 0);
    assert!(j1.has_aborted());
    assert!(j2.has_aborted());
    assert!(!j1.guard_released(), "fail-stopped device must keep lead guard retained");
    assert!(!j2.guard_released(), "fail-stopped device must keep folded guard retained");
    assert_eq!(fw.engine.retained.len(), 2);
}
'''

mmu_state_src = item('struct State {', MMU_LIFETIME_SRC)
mmu_lifetime_struct_src = item('pub(super) struct VmLifetime {', MMU_LIFETIME_SRC)
mmu_guard_struct_src = item('pub(crate) struct VmJobGuard {', MMU_LIFETIME_SRC)
mmu_guard_impl_src = item('impl VmJobGuard {', MMU_LIFETIME_SRC)
mmu_vm_methods_src = '\n'.join([
    fn_from('pub(crate) fn wait_for_user_map_admission(', MMU_LIFETIME_SRC),
    fn_from('pub(crate) fn retain_job(', MMU_LIFETIME_SRC),
    fn_from('pub(crate) fn drop_mappings(', MMU_LIFETIME_SRC),
    fn_from('pub(crate) fn unmap_user_ranges(', MMU_LIFETIME_SRC),
    fn_from('fn unmap_user_ranges_now(', MMU_LIFETIME_SRC),
    fn_from('fn drain_mappings(', MMU_LIFETIME_SRC),
])
mmu_guard_drop_src = item('impl Drop for VmJobGuard {', MMU_LIFETIME_SRC)

mmu_harness = r'''
#![allow(dead_code, unused_variables, unused_mut)]
use core::ops::{Deref, DerefMut, Range};
use core::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar as StdCondvar, Mutex as StdMutex, MutexGuard as StdMutexGuard};
use std::time::Duration;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Error(i32);
type Result<T = ()> = core::result::Result<T, Error>;
const EIO: Error = Error(-5);
const EINVAL: Error = Error(-22);
const ENOENT: Error = Error(-2);
const ENODEV: Error = Error(-19);
const EINTR: Error = Error(-4);
const EOVERFLOW: Error = Error(-75);
const ERESTARTSYS: Error = Error(-512);
const GFP_KERNEL: u32 = 0;
const ADMISSION_WAIT_MS: u32 = 10;
impl Error {
    fn from_errno(v: i32) -> Self { Self(v) }
    fn to_errno(self) -> i32 { self.0 }
}

struct KVec<T>(Vec<T>);
impl<T> Default for KVec<T> {
    fn default() -> Self { Self(Vec::new()) }
}
impl<T> KVec<T> {
    fn new() -> Self { Self(Vec::new()) }
    fn push(&mut self, v: T, _flags: u32) -> Result {
        self.0.push(v);
        Ok(())
    }
    fn is_empty(&self) -> bool { self.0.is_empty() }
    fn iter_mut(&mut self) -> core::slice::IterMut<'_, T> { self.0.iter_mut() }
}
impl<T> IntoIterator for KVec<T> {
    type Item = T;
    type IntoIter = std::vec::IntoIter<T>;
    fn into_iter(self) -> Self::IntoIter { self.0.into_iter() }
}

struct Mutex<T>(StdMutex<T>);
struct MutexGuard<'a, T>(Option<StdMutexGuard<'a, T>>);
impl<T> Mutex<T> {
    fn new(v: T) -> Self { Self(StdMutex::new(v)) }
    fn lock(&self) -> MutexGuard<'_, T> { MutexGuard(Some(self.0.lock().unwrap())) }
}
impl<T> Deref for MutexGuard<'_, T> {
    type Target = T;
    fn deref(&self) -> &T { self.0.as_ref().unwrap() }
}
impl<T> DerefMut for MutexGuard<'_, T> {
    fn deref_mut(&mut self) -> &mut T { self.0.as_mut().unwrap() }
}

enum CondVarTimeoutResult {
    Signal { jiffies: usize },
    Timeout,
    Woken { jiffies: usize },
}

struct CondVar(StdCondvar);
impl CondVar {
    fn new() -> Self { Self(StdCondvar::new()) }
    fn notify_all(&self) { self.0.notify_all(); }
    fn wait<T>(&self, guard: &mut MutexGuard<'_, T>) {
        let g = guard.0.take().unwrap();
        guard.0 = Some(self.0.wait(g).unwrap());
    }
    fn wait_interruptible<T>(&self, guard: &mut MutexGuard<'_, T>) -> bool {
        self.wait(guard);
        false
    }
    fn wait_interruptible_timeout<T>(&self, guard: &mut MutexGuard<'_, T>, jiffies: usize) -> CondVarTimeoutResult {
        let g = guard.0.take().unwrap();
        let (next, res) = self.0.wait_timeout(g, Duration::from_millis(jiffies.min(5) as u64)).unwrap();
        guard.0 = Some(next);
        if res.timed_out() {
            CondVarTimeoutResult::Timeout
        } else {
            CondVarTimeoutResult::Woken { jiffies: jiffies.saturating_sub(1) }
        }
    }
}

fn msecs_to_jiffies(ms: u32) -> usize { ms as usize }

mod gem {
    #[derive(Clone, Debug)]
    pub(crate) struct Object {
        pub(crate) id: u64,
    }
}

#[derive(Clone, Debug)]
struct GemRef(*const gem::Object);
unsafe impl Send for GemRef {}
unsafe impl Sync for GemRef {}
impl Deref for GemRef {
    type Target = gem::Object;
    fn deref(&self) -> &Self::Target {
        unsafe { &*self.0 }
    }
}
impl From<&gem::Object> for GemRef {
    fn from(obj: &gem::Object) -> Self { Self(obj as *const gem::Object) }
}

mod residency {
    pub(crate) struct Lease;
}

mod status {
    use super::*;
    pub(crate) struct VmStatus {
        err: AtomicI32,
        reported: AtomicI32,
    }
    impl VmStatus {
        pub(crate) fn new() -> Arc<Self> {
            Arc::new(Self {
                err: AtomicI32::new(0),
                reported: AtomicI32::new(0),
            })
        }
        pub(crate) fn get(&self) -> i32 { self.err.load(Ordering::Acquire) }
        pub(crate) fn reported_error(&self) -> i32 { self.reported.load(Ordering::Acquire) }
        pub(crate) fn record(&self, err: Error) {
            let _ = self.err.compare_exchange(0, err.to_errno(), Ordering::AcqRel, Ordering::Acquire);
            let _ = self.reported.compare_exchange(0, err.to_errno(), Ordering::AcqRel, Ordering::Acquire);
        }
    }
}
use status::VmStatus;

struct GpuvmInner {
    unmap_all_calls: usize,
}
impl GpuvmInner {
    fn unmap_all(&mut self, _f: fn(&mut ()) -> Result) -> Result {
        self.unmap_all_calls += 1;
        Ok(())
    }
}
struct Gpuvm {
    inner: StdMutex<GpuvmInner>,
}
impl Gpuvm {
    fn lock_inner(&self) -> StdMutexGuard<'_, GpuvmInner> { self.inner.lock().unwrap() }
}
struct VmInner;
impl VmInner {
    fn unmap_gpuva(_: &mut ()) -> Result { Ok(()) }
}

struct PreparedUnmap;
mod bind {
    pub(crate) type PreparedUserUnmap = super::PreparedUnmap;
}
struct DriverMappings;
struct KernelMapping;

#[derive(Clone, Debug)]
struct ClosedObject {
    gem: GemRef,
    bind_sequence: u64,
}

__MMU_STATE__
__MMU_LIFETIME_STRUCT__
__MMU_GUARD_STRUCT__
__MMU_GUARD_IMPL__

macro_rules! pr_err { ($($t:tt)*) => {} }

struct DummyDev;
#[derive(Clone)]
struct Vm {
    dev: Arc<DummyDev>,
    lifetime: Option<Arc<VmLifetime>>,
    status: Option<Arc<VmStatus>>,
    gpuvm: Arc<Gpuvm>,
    bind_seq: Arc<AtomicU64>,
    dropped_objs: Arc<StdMutex<Vec<u64>>>,
    untracked_ranges: Arc<StdMutex<Vec<(u64, u64)>>>,
    deferred_cleanups: Arc<AtomicUsize>,
}

impl Vm {
    fn new() -> Self {
        Self {
            dev: Arc::new(DummyDev),
            lifetime: Some(Arc::new(VmLifetime {
                state: Mutex::new(State {
                    active: 0,
                    commits: 0,
                    blocked: false,
                    quarantined: false,
                    quarantine_gen: 0,
                    draining: false,
                    closed: false,
                    cleanup_failed: false,
                    close_ranges: None,
                    unmaps: KVec::new(),
                    objects: KVec::new(),
                }),
                closed: AtomicBool::new(false),
                changed: CondVar::new(),
                driver: Mutex::new(None),
                retained: Mutex::new(KVec::new()),
            })),
            status: Some(VmStatus::new()),
            gpuvm: Arc::new(Gpuvm { inner: StdMutex::new(GpuvmInner { unmap_all_calls: 0 }) }),
            bind_seq: Arc::new(AtomicU64::new(1)),
            dropped_objs: Arc::new(StdMutex::new(Vec::new())),
            untracked_ranges: Arc::new(StdMutex::new(Vec::new())),
            deferred_cleanups: Arc::new(AtomicUsize::new(0)),
        }
    }

    fn current_bind_sequence(&self) -> u64 { self.bind_seq.fetch_add(1, Ordering::AcqRel) }
    fn enter_residency(&self) -> Result<Option<residency::Lease>> { Ok(Some(residency::Lease)) }
    fn enter_retirement_residency(&self) {}
    fn drop_mappings_now(&self, gem: &gem::Object) -> Result {
        self.dropped_objs.lock().unwrap().push(gem.id);
        Ok(())
    }
    fn drop_mappings_before(&self, gem: &gem::Object, _seq: u64) -> Result {
        self.dropped_objs.lock().unwrap().push(gem.id);
        Ok(())
    }
    fn unmap_prepared_cleanup(&self, _unmap: &mut PreparedUnmap) -> Result { Ok(()) }
    fn untrack_shared_range(&self, start: u64, len: u64) {
        self.untracked_ranges.lock().unwrap().push((start, len));
    }
    fn bo_deferred_cleanup(&self) {
        self.deferred_cleanups.fetch_add(1, Ordering::AcqRel);
    }

    __MMU_VM_METHODS__
}

__MMU_GUARD_DROP__

#[test]
fn exit_before_guard_drop_drains_close_and_objects_on_guard_release() {
    let vm = Vm::new();
    let mut guard = Some(vm.retain_job().unwrap());
    let bo = gem::Object { id: 0xbeef };

    // Process exits while job guard is still active: BO close & VM close defer cleanly.
    vm.drop_mappings(&bo).unwrap();
    vm.unmap_user_ranges(0x1000..0x5000, 0..0).unwrap();

    assert!(vm.dropped_objs.lock().unwrap().is_empty(), "BO unmap must defer while guard is live");
    assert_eq!(vm.gpuvm.lock_inner().unmap_all_calls, 0, "VM close must defer while guard is live");

    // Aborted retirement quarantines, records error, and drops guard while Engine::retained holds VmState.
    guard.as_mut().unwrap().quarantine();
    vm.status.as_ref().unwrap().record(EIO);
    drop(guard.take());

    assert_eq!(*vm.dropped_objs.lock().unwrap(), vec![0xbeef]);
    assert_eq!(*vm.untracked_ranges.lock().unwrap(), vec![(0x1000, 0x4000)]);
    assert_eq!(vm.gpuvm.lock_inner().unmap_all_calls, 1, "deferred close must drain when guard drops");
    assert!(vm.deferred_cleanups.load(Ordering::Acquire) >= 1);
    assert_eq!(vm.wait_for_user_map_admission(), Err(ENOENT), "closed VM remains closed after drain");
}

#[test]
fn guard_drop_before_exit_keeps_sticky_eio_admission_and_unmaps_immediately_on_close() {
    let vm = Vm::new();
    let mut guard = Some(vm.retain_job().unwrap());
    let bo = gem::Object { id: 0xcafe };

    // Aborted retirement quarantines, records error fence status, and drops guard while process is open.
    guard.as_mut().unwrap().quarantine();
    vm.status.as_ref().unwrap().record(EIO);
    assert_eq!(vm.wait_for_user_map_admission(), Err(EIO));
    drop(guard.take());

    assert_eq!(vm.wait_for_user_map_admission(), Err(EIO), "sticky VmStatus must keep denying maps");
    assert!(vm.dropped_objs.lock().unwrap().is_empty());

    // Process closes later: with active == 0, drop_mappings and unmap_user_ranges execute immediately.
    vm.drop_mappings(&bo).unwrap();
    vm.unmap_user_ranges(0x2000..0x6000, 0..0).unwrap();

    assert_eq!(*vm.dropped_objs.lock().unwrap(), vec![0xcafe]);
    assert_eq!(*vm.untracked_ranges.lock().unwrap(), vec![(0x2000, 0x4000)]);
    assert_eq!(vm.gpuvm.lock_inner().unmap_all_calls, 1);
}
'''


def strip_kernel_attrs(text):
    return text.replace('#[pin]\n', '').replace('super::bind::', 'bind::').replace('pub(super)', 'pub(crate)')


def render_retire_harness(poll_src_text):
    retire_src = fn_from('pub(crate) fn retire_oldest(', poll_src_text)
    return (
        harness
        .replace('__LOGIC_PATH__', str(LOGIC_PATH))
        .replace('__JOB_METHODS__', job_methods_src)
        .replace('__RETIRE_OLDEST__', retire_src)
    )


def render_mmu_harness():
    return (
        mmu_harness
        .replace('__MMU_STATE__', strip_kernel_attrs(mmu_state_src))
        .replace('__MMU_LIFETIME_STRUCT__', strip_kernel_attrs(mmu_lifetime_struct_src))
        .replace('__MMU_GUARD_STRUCT__', strip_kernel_attrs(mmu_guard_struct_src))
        .replace('__MMU_GUARD_IMPL__', strip_kernel_attrs(mmu_guard_impl_src))
        .replace('__MMU_VM_METHODS__', strip_kernel_attrs(mmu_vm_methods_src))
        .replace('__MMU_GUARD_DROP__', strip_kernel_attrs(mmu_guard_drop_src))
    )


def compile_and_run(name, source):
    unit = OUT / f'{name}.rs'
    bin_path = OUT / name
    unit.write_text(source)
    log = ''
    for command in [
        rustc() + ['--edition=2021', '--test', str(unit), '-o', str(bin_path)],
        [str(bin_path), '--nocapture', '--test-threads=1'],
    ]:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        log += result.stdout
        print(result.stdout, end='')
        (OUT / f'{name}.log').write_text(log)
        if result.returncode:
            raise SystemExit(result.returncode)


def run_mutations():
    retire_src = fn_from('pub(crate) fn retire_oldest(', POLL_SRC)
    mutations = [
        ('drop-job-release-guard', 'job.release_mapping_guard();', '/* MUTATED: job.release_mapping_guard(); */'),
        ('drop-group-release-guard', 'j2.release_mapping_guard();', '/* MUTATED: j2.release_mapping_guard(); */'),
        ('drop-not-aborted-terminal-guard', '!job.has_aborted()', 'true'),
        ('drop-failed-device-guard', 'job.has_aborted() && no_other_flights && self.recovery.failed().is_none()', 'job.has_aborted() && no_other_flights'),
        ('drop-group-failed-device-guard', 'j2.has_aborted() && no_other_flights && self.recovery.failed().is_none()', 'j2.has_aborted() && no_other_flights'),
    ]
    for mut_name, old, new in mutations:
        assert retire_src.count(old) == 1, f'{mut_name}: expected 1 occurrence of {old!r}, got {retire_src.count(old)}'
        mutated_poll = POLL_SRC.replace(retire_src, retire_src.replace(old, new, 1), 1)
        unit = OUT / f'mut-{mut_name}.rs'
        bin_path = OUT / f'mut-{mut_name}'
        unit.write_text(render_retire_harness(mutated_poll))
        comp = subprocess.run(
            rustc() + ['--edition=2021', '--test', str(unit), '-o', str(bin_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if comp.returncode:
            raise SystemExit(f'mutation {mut_name} failed to compile:\n{comp.stdout}')
        res = subprocess.run([str(bin_path), '--test-threads=1'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if res.returncode == 0:
            raise SystemExit(f'mutation {mut_name} unexpectedly PASSED!\n{res.stdout}')
        print(f'mutation {mut_name}: CAUGHT (exit {res.returncode})')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mutations', action='store_true', help='Verify single-line mutations fail')
    args = parser.parse_args()

    compile_and_run('abort-guard-release', render_retire_harness(POLL_SRC))
    compile_and_run('abort-mmu-drain', render_mmu_harness())
    if args.mutations:
        run_mutations()


if __name__ == '__main__':
    main()

(OUT / 'abort-guard-release.json').write_text(json.dumps({
    'passed': True,
    'cpu_only': True,
    'tests': 5,
    'scope': 'Extracted production poll.rs::retire_oldest() and job.rs guard/abort methods with mocked engine/slots/pools; no kernel MMU unmap or hardware recovery.',
    'source_sha256': {
        'poll.rs': sha(ROOT / 'drivers/gpu/drm/asahi/g16/poll.rs'),
        'job.rs': sha(ROOT / 'drivers/gpu/drm/asahi/g16/job.rs'),
        'logic.rs': sha(LOGIC_PATH),
    },
}, indent=2) + '\n')
