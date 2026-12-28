---
name: state-machine-sync-testing
description: >-
  Guides the design of non-flaky integration and stress test suites for client-server,
  replicated-state, caching, batching, and event-synchronization systems under real
  latency, jitter, and subscription transitions: five concrete hazard scenarios
  (dual-channel races, missing namespace/scope keys, unsubscribe/resubscribe divergence,
  no-op traffic floods, wire-encoding edges), atomic batch snapshots, and safety-vs-bounded-liveness
  oracles that remain reliable without zero-latency assumptions.
license: Apache-2.0
---

# State-machine analysis and testing for synchronization systems

## When this skill fits (vs. formal model checking)

- **Use this skill** when you have (or are modifying) a live implementation that replicates,
  caches, or batches state across a network, thread, or process boundary, and you want
  **high-signal, non-flaky integration and stress tests** that catch real timing, ordering,
  batching, and subscription bugs under injected latency and jitter.
- **Reach for formal model checking (e.g. TLA+/TLC)** instead (or in addition) when you need
  exhaustive proofs across all protocol interleavings—such as designing new consensus,
  distributed locking, or crash-recovery protocols where empirical sampling cannot cover the
  state space.

## Step 1: Write down the abstract state and channels

Before writing test code, record four concrete groups of variables in a short design note or
top-of-test comment:

1. **Authority state**: ground truth per entity/key (value, type/schema, metadata,
   version/epoch).
2. **Router / batcher / subscription state**: pending coalesced deltas, dirty flags, active
   watcher/subscriber sets, flush triggers.
3. **Channels and message types**: ordering guarantees (FIFO vs. unordered), fault model
   (latency, jitter, spikes, disconnect/reconnect), and **every distinct message type** that
   mutates the replica (especially full-state snapshots vs. incremental deltas vs.
   lifecycle/membership events).
4. **Replica state**: loaded/subscribed keys, cached values, active scope/namespace (session,
   tenant, shard, dimension).

## Step 2: Derive five high-signal hazard scenarios

Inspect the state and channels for these recurring failure modes and turn each applicable one
into a dedicated test scenario:

- **Dual-channel ordering (full sync vs. delta sync)**: trigger both a full-state snapshot and
  a coalesced delta for the same key within the same tick/window (for example, clearing an
  entry and recreating it with a different type).  Assert `Inv_NoStaleMetadata`: a late delta
  from the prior generation never corrupts the new metadata.
- **Missing namespace / key disambiguation in deltas**: if incremental messages omit a
  higher-level scope (tenant, view, dimension, generation ID), place a static **same-key
  sentinel** in scope B at the exact same key/coordinates as an actively mutating entity in
  scope A, then switch scopes under jitter.  Assert `Inv_NoCrossScopePollution`.
- **Subscription / interest-management boundaries**: keep the authority actively mutating
  while the replica unsubscribes, leaves range, switches scope, or disconnects.  Verify
  (a) the replica actually unloads stale entries, (b) server traffic for unwatched keys stops,
  and (c) re-subscribing converges to exact authority state (`Live_ResubscribeResync`).
- **No-op suppression and steady-state overhead**: continuously apply mutations that produce
  no observable state change (clamped, saturated, or idempotent writes) and assert both state
  stability and near-idle channel traffic.
- **Wire-encoding boundary values**: drive values across encoding edges (zero, capacity limits,
  multi-byte VarInt thresholds, signed/unsigned edges, empty-to-non-empty transitions).

## Step 3: Split assertions into safety vs. bounded liveness

Under real latency and jitter, asserting `replica == authority` during live mutation is flaky
because normal propagation lag looks identical to corruption.  Classify every assertion into
one of three tiers:

1. **Safety invariants (checked on every sample, even mid-flight under jitter/spikes)**:
   - *Type and bounds*: `0 <= count <= capacity`, schema/null coherence, derived-field
     identities.
   - *Unidirectional monotonicity*: for an entity driven strictly upward (fill-only) or
     strictly downward (drain-only), consecutive replica observations must be monotonically
     non-decreasing or non-increasing.  Any regression exposes reordered, stale, or clobbered
     updates immediately.
   - *Conservation*: across a closed transfer graph (`sources + buffers + sinks`), total
     quantity on the authority is strictly invariant at every atomic tick and matches the
     replica at quiescence.
   - *Cross-scope non-interference*: static sentinels in untouched scopes never change.
2. **Causal bounded-staleness (checked during live churn)**:
   - Replica values advance within a bounded window (ruling out frozen/dropped streams).
   - Each observed replica value at time `t` falls within the min/max range of authority
     values recorded during `[t - T_lag, t]` (where `T_lag` covers `RTT + jitter + sampling
     overhead`).
3. **Quiescent exact agreement (bounded liveness)**:
   - Pause mutations cleanly, wait `>= max(margin, k * RTT)` accounting for injected spikes,
     and assert exact field-by-field equality between authority and replica across every
     subscribed entity.

## Step 4: Engineer clean observability and fault injection

- **Atomic batch snapshots**: never check multi-entity invariants (such as conservation) via
  N separate RPCs taken across different ticks.  Build a single atomic batch-snapshot
  primitive on both authority and replica so each check observes a consistent cut.
- **Controlled pause/resume**: wire an explicit, non-invasive pause switch for background
  mutators so tests alternate cleanly between live churn, background mutation while
  unsubscribed, and quiescent exact-agreement checks.
- **Seeded realistic latency, jitter, and spikes**: inject reproducible network delay (logged
  with its RNG seed on failure) rather than testing solely on zero-latency loopback or
  in-process mocks.
