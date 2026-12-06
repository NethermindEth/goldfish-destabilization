"""A Byzantine minority that holds a node on an abandoned branch under the confirmed anchor.

anchor_stuck_sweep.py found that, without an adversary, the confirmed anchor never keeps honest nodes
split after a cut: when the partition heals both sides still confirm the block their branches share,
and confirming it moves `sticky` forward on every node, so the anchors agree again. This sweep removes
that rescue. A minority of f validators, on no node, votes for a block it never releases in every slot
from the heal on. Those votes count as voters but support no block, so the shared block no longer
holds a strict majority of the voters and no online node confirms it. `sticky` then never advances
past each side's own last confirmed block, and the unlock rule cannot move it back, because that needs
half of all n validators to oppose it and fewer than that are even online. Each side keeps its own
branch for good.

Each run: 8 nodes of 8 validators; only the first m are online, the rest asleep for the whole run.
From slot START the online nodes are split into [0, a) and [a, m) for D slots, with no adversary, so
each side confirms its own blocks; the cut heals, the f adversary validators start voting for an
unreleased block every slot, and the run goes on for AFTER slots. Each setting runs under the spec
(confirmed_anchor off) and with the change. Per run: whether the online sides hold conflicting
confirmed blocks at the heal, whether the online heads agree at the end and since when, and whether
any two online heads conflict at the end.

Run:  python anchor_adv_sweep.py [--out data/sweeps/anchor_adv.json] [--seeds 32] [--quick]
"""

import argparse
import heapq
import json
import os
from concurrent.futures import ProcessPoolExecutor

NODES, VALIDATORS, START, AFTER = 8, 64, 24, 60
VOTE_AT_MS = 500


def run(job):
    m, a, D, f, seed, anchor = job
    from model import BLOCKS, Params, Vote, conflicts, prec
    from sim import Rule, Tracker, World

    P = Params(n=VALIDATORS, seed=seed, confirmed_anchor=anchor)
    P.check()
    sm = P.slot_ms
    A, B = frozenset(range(a)), frozenset(range(a, m))
    heal_slot = START + D
    rules = [Rule(START * sm, heal_slot * sm, A, B, None, None),
             Rule(START * sm, heal_slot * sm, B, A, None, None)] if D else []
    sleep = {i: [(0, 10 ** 9)] for i in range(m, NODES)}
    w = World(P, NODES, rules=rules, sleep=sleep, honest=VALIDATORS - f)
    tr = Tracker(w)
    adv = range(VALIDATORS - f, VALIDATORS)
    online = w.nodes[:m]
    end = heal_slot + AFTER
    heal = {}

    def observe(s, world):
        tr.observe(s, world)
        tr.states.clear()
        if s == heal_slot:  # the last confirmed blocks of the online nodes as the cut heals
            heal["conf"] = [n.ac.latest_confirmed for n in online]

    for s in range(end + 1):
        if f and s >= heal_slot:  # the minority votes for an unreleased block, only after the heal
            votes = tuple(Vote(v, s, f"ghost-{s}") for v in adv)
            for n in online:
                heapq.heappush(w.net.queue, (P.t(s) + VOTE_AT_MS, next(w.net.seq), n.id, "vote", votes))
        w.run_slot(s, observe)
    t = w.t
    heads = [n.head(t) for n in online]
    final = heads[0]
    lost = {c for n in online for c, first in tr.first_conf[n.id].items() if not prec(c, final)}
    since = tr.agree_since(1, heal_slot)
    return {"m": m, "a": a, "D": D, "f": f, "seed": seed, "anchor": anchor,
            "online_honest": sum(len(n.validators) for n in online),
            "conf_conflict_at_heal": any(conflicts(x, y) for x in heal["conf"] for y in heal["conf"]),
            "agree_end": len(set(heads)) == 1,
            "agree_after_heal": None if since is None else since - heal_slot,
            "head_conflict_end": any(conflicts(heads[i], heads[j]) for i in range(len(heads)) for j in range(i)),
            "head_end": [BLOCKS[h].slot for h in heads],
            "conf_end": [BLOCKS[n.confirmed(t)].slot for n in online],
            "lost": len(lost)}


def jobs(seeds, quick):
    out = []
    for m in ([4] if quick else [2, 3, 4, 5, 6]):
        for a in range(1, m // 2 + 1):
            for f in ([24] if quick else [8, 12, 16, 20, 21, 22, 24, 28]):
                for D in ([8] if quick else [4, 8, 16]):
                    for seed in range(seeds):
                        for anchor in (False, True):
                            out.append((m, a, D, f, seed, anchor))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="data/sweeps/anchor_adv.json")
    p.add_argument("--seeds", type=int, default=32)
    p.add_argument("--quick", action="store_true")
    args = p.parse_args()
    js = jobs(args.seeds, args.quick)
    with ProcessPoolExecutor(max_tasks_per_child=1) as ex:
        rows = list(ex.map(run, js, chunksize=1))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w") as fh:
        json.dump({"nodes": NODES, "validators": VALIDATORS, "start": START, "after": AFTER,
                   "vote_at_ms": VOTE_AT_MS, "rows": rows}, fh, indent=0)
    print(f"{len(rows)} runs -> {args.out}")


if __name__ == "__main__":
    main()
