"""A minority that votes twice per slot, alone and on top of the faults of the earlier sweeps.

The spec treats a validator with two different votes in a slot's pool as an equivocator: it counts
as a voter, it adds to the score of every block in the head walk, it opposes every lock in the
unlock rule, and it supports no block in the confirmation count. timed_adv_sweep.py ran a minority
that votes for blocks it never releases, which only counts as voters. This sweep asks what changes
when the same f validators equivocate instead, and in particular whether opposing every lock lets
the timed blocks-only fault work in fewer than k slots.

Setup, as in timed_adv_sweep.py: 64 validators, the 64 - f honest ones on 8 online nodes, A the
first a of them, B the rest. From slot 48 on, each adversary validator sends two votes per slot to
every honest node, 0.5 s into the slot: one for the head of a node of A and one for the head of a
node of B, both read at the start of the slot. When the two heads are equal, the second vote is for
a block that is never released.

Faults (--fault):
  none       synchrony; the equivocation runs for AFTER slots.
  partition  every message between A and B is held for r slots from slot 48.
  blocks     the timed fault: the blocks of B are held from A, votes flow, during the first run of
             exactly r slots in [48, 160) without a proposer in A.

With --propose the adversary also fills its own proposer slots as in timed_adv_sweep.py: it builds
the block an honest node of B would build and sends it to B only while the fault lasts.

Run:  python equiv_sweep.py --fault blocks [--propose] [--seeds 64] [--out data/sweeps/equiv_blocks.json]
"""

import argparse
import copy
import heapq
import json
import os
from concurrent.futures import ProcessPoolExecutor

from timed_adv_sweep import AFTER, NODES, SCAN, START, VALIDATORS, VOTE_AT_MS, find_run


def run(job):
    fault, f, a, kw, r, seed, propose = job
    from model import BLOCKS, Params, Vote, make_block, prec
    from sim import Rule, Tracker, World

    P = Params(n=VALIDATORS, seed=seed, k=kw)
    P.check()
    sm = P.slot_ms
    A = frozenset(range(a))
    Bn = frozenset(range(NODES)) - A
    probe = World(P, NODES, honest=VALIDATORS - f)
    owner = {v: n.id for n in probe.nodes for v in n.validators}
    side_a = sum(len(n.validators) for n in probe.nodes[:a])
    del probe
    s0 = find_run(P, owner, A, r) if fault == "blocks" else START
    row = {"fault": fault, "f": f, "a": a, "side_a": side_a, "side_b": VALIDATORS - f - side_a, "k": kw, "r": r,
           "seed": seed, "run_start": s0, "propose": propose}
    if s0 is None:
        return row
    start, stop = s0, s0 + r
    if fault == "blocks":
        rules = [Rule(start * sm, stop * sm, Bn, A, frozenset({"block"}), None)]
    elif fault == "partition":
        rules = [Rule(start * sm, stop * sm, Bn, A, None, None), Rule(start * sm, stop * sm, A, Bn, None, None)]
    else:
        rules = []
    w = World(P, NODES, rules=rules, honest=VALIDATORS - f)
    tr = Tracker(w)
    adv = range(VALIDATORS - f, VALIDATORS)
    lat = w.net.latency_ms
    for s in range(stop + AFTER + 1):
        if propose and f and s >= START and P.proposer(s) >= VALIDATORS - f:
            ref = w.nodes[a]  # an honest node of B; a copy, so that its state is left alone
            prop = copy.deepcopy(ref.ac).proposal(ref.phi(), P.t(s))
            if prop is not None:
                H, votes, support = prop
                blk = make_block(s, H, P.proposer(s), (), tuple(votes), tuple(support))
                targets = range(a, NODES) if start <= s < stop else range(NODES)
                for dst in targets:
                    heapq.heappush(w.net.queue, (P.t(s) + lat, next(w.net.seq), dst, "block", blk))
        if f and s >= START:
            x, y = w.nodes[0].head(P.t(s)), w.nodes[a].head(P.t(s))
            if x == y:
                y = f"equivocation-{s}"  # never released
            votes = tuple(Vote(v, s, H) for v in adv for H in (x, y))
            for n in w.nodes:
                heapq.heappush(w.net.queue, (P.t(s) + VOTE_AT_MS, next(w.net.seq), n.id, "vote", votes))
        w.run_slot(s, tr.observe)
    final = w.nodes[0].head(w.t)
    lost_pre, lost_during = set(), set()
    for n in w.nodes:
        for c, first in tr.first_conf[n.id].items():
            if not prec(c, final):
                (lost_pre if first < start else lost_during).add(c)
    heal = tr.agree_since(1, stop)
    max_eq = max((e["equivocators"] for e in w.log_events if e["kind"] == "vote"), default=0)
    row.update({"lost_pre": len(lost_pre), "lost_pre_first": min((BLOCKS[c].slot for c in lost_pre), default=None),
                "lost_during": len(lost_during), "agree_end": len({n.head(w.t) for n in w.nodes}) == 1,
                "heal_slots": None if heal is None else heal - stop,
                "conf_end": [tr.prev[n.id]["conf_slot"] for n in w.nodes], "end_slot": stop + AFTER,
                "lock_conflict_slots": len(tr.lock_conflicts),
                "conf_reversals": sum(len(v) for v in tr.conf_reversals.values()),
                "seen_as_equivocators": max_eq})
    return row


def jobs(fault, seeds, quick, propose):
    if fault == "none":
        rs, As = [0], ([4] if quick else [4])
    elif fault == "partition":
        rs, As = ([2] if quick else [1, 2, 3, 4, 6]), ([2, 4] if quick else range(1, NODES))
    else:
        rs, As = ([3, 4] if quick else [1, 2, 3, 4, 5, 6]), ([2, 4] if quick else range(1, NODES))
    return [(fault, f, a, 4, r, seed, propose)
            for seed in range(seeds)
            for f in ([0, 8] if quick else [0, 4, 8, 12, 16])
            for a in As
            for r in rs]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--fault", choices=["none", "partition", "blocks"], default="blocks")
    p.add_argument("--out")
    p.add_argument("--seeds", type=int, default=64)
    p.add_argument("--propose", action="store_true", help="the adversary fills its proposer slots for B")
    p.add_argument("--quick", action="store_true")
    args = p.parse_args()
    out = args.out or f"data/sweeps/equiv_{args.fault}{'_propose' if args.propose else ''}.json"
    js = jobs(args.fault, args.seeds, args.quick, args.propose)
    with ProcessPoolExecutor(max_tasks_per_child=1) as ex:
        rows = list(ex.map(run, js, chunksize=1))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as fh:
        json.dump({"nodes": NODES, "validators": VALIDATORS, "scan": SCAN, "after": AFTER, "start": START,
                   "vote_at_ms": VOTE_AT_MS, "rows": rows}, fh, indent=0)
    print(f"{len(rows)} runs -> {out}")


if __name__ == "__main__":
    main()
