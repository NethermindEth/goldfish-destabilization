"""The timed blocks-only fault with a Byzantine minority, with the finality gadget running.

timed_sweep.py showed that the finality gadget (FG) saves the chain from the honest timed fault
while 2/3 of the validators are online, because FG attestations keep flowing and justify the last
block the cut-off half confirmed. ../goldilocks-ac/timed_adv_sweep.py showed that, on the available
chain alone, a minority that votes for blocks it never releases and proposes for the other side
makes the fault work on uneven splits. This sweep puts the two together, at honest participation
just above and just below the 2/3 the FG needs, and adds the fault that timed_sweep.py left open:
FG attestations withheld together with the blocks.

64 validators. `h` honest ones are online on four nodes: A on nodes 0 and 1, B on nodes 2 and 3,
with |A| - |B| = d. The f adversary validators and the 64 - h - f sleepers sit on two more nodes
that sleep from slot 40 to the end, so they send no vote and no FG attestation of their own. From
slot 48 on, the adversary votes in every slot for a block it never releases, delivered to the
online nodes 0.5 s into the slot, and fills its proposer slots with the block an honest node of B
would build, sent to B only while the fault lasts. It sends no FG attestation: the quorum is 43 of
64, so the FG is live exactly when h >= 43.

The fault covers the first run of exactly r slots in [56, 160) whose proposers are all in B or the
adversary. It withholds from A the blocks sent by B; with --hold-atts also the FG attestations.

Per run: lost_pre, the confirmed tips first seen before the fault and later orphaned; the finalized
and justified slots of node 0 just before the fault; the finalized slot at the end; fin_conflict,
any two nodes finalizing conflicting blocks.

Run:  python minority_sweep.py [--out data/sweeps/minority.json] [--seeds 64] [--quick]
"""

import argparse
import copy
import heapq
import json
import os
from concurrent.futures import ProcessPoolExecutor

VALIDATORS, AFTER, SLEEP_FROM, START = 64, 30, 40, 48
SCAN = (56, 160)
VOTE_AT_MS = 500
A, B = frozenset({0, 1}), frozenset({2, 3})


def layout(h, f, d):
    """Validators per node: A on nodes 0-1, B on 2-3, then the sleepers and the adversary (if any)."""
    sa = (h + d) // 2
    sb = h - sa
    shares = [sa // 2, sa - sa // 2, sb // 2, sb - sb // 2]
    rest = VALIDATORS - h - f
    if rest:
        shares.append(rest)
    if f:
        shares.append(f)
    return sa, sb, shares


def find_run(P, ok, r):
    """First slot of a run of exactly r slots whose proposers all satisfy `ok`, in SCAN; None if absent."""
    s = SCAN[0]
    while s < SCAN[1]:
        if not ok(s):
            s += 1
            continue
        e = s
        while ok(e):
            e += 1
        if e - s == r and s > SCAN[0]:
            return s
        s = e
    return None


def run(job):
    h, f, d, kw, r, seed, hold_atts = job
    from model import BLOCKS, Params, Vote, make_block, prec
    from sim import Tracker, World

    P = Params(n=VALIDATORS, seed=seed, k=kw)
    sm = P.slot_ms
    sa, sb, shares = layout(h, f, d)
    nodes = len(shares)
    sleep = {i: [(SLEEP_FROM * sm, 10 ** 9)] for i in range(4, nodes)}
    w = World(P, nodes, shares=shares, sleep=sleep)
    adv_node = nodes - 1 if f else None
    adv = list(w.nodes[adv_node].validators) if f else []
    assert len(adv) == f and sum(len(w.nodes[i].validators) for i in A) == sa
    by_b_or_adv = lambda s: w.node_of[P.proposer(s)] in B or w.node_of[P.proposer(s)] == adv_node
    s0 = find_run(P, by_b_or_adv, r)
    row = {"h": h, "f": f, "d": d, "side_a": sa, "side_b": sb, "k": kw, "r": r, "seed": seed,
           "hold_atts": hold_atts, "run_start": s0}
    if s0 is None:
        return row
    start, stop = s0 * sm, (s0 + r) * sm
    held = {"block", "att"} if hold_atts else {"block"}
    net, plain = w.net, w.net.broadcast
    online = [w.nodes[i] for i in sorted(A | B)]

    def broadcast(src, now, kind, payload, nodes_):
        if kind not in held or src not in B or not (start <= now < stop):
            return plain(src, now, kind, payload, nodes_)
        plain(src, now, kind, payload, [n for n in nodes_ if n.id not in A])
        for dst in A:  # held until the end of the fault, then sent with the usual latency
            heapq.heappush(net.queue, (max(now, stop) + net.latency_ms, next(net.seq), dst, kind, payload))

    net.broadcast = broadcast
    tr = Tracker(w)
    first = {n.id: {} for n in online}
    at_fault = {}

    def observe(s, world):
        tr.observe(s, world)
        tr.states.clear()  # keep memory flat
        for n in online:
            first[n.id].setdefault(n.confirmed(world.t), s)
        if s == s0 - 1:
            fg = world.nodes[0].fg
            at_fault.update(fin=BLOCKS[fg.F].slot, just=BLOCKS[fg.J].slot,
                            conf=BLOCKS[world.nodes[0].confirmed(world.t)].slot)

    for s in range(s0 + r + AFTER + 1):
        t = P.t(s)
        if f and s >= START and w.node_of[P.proposer(s)] == adv_node:
            ref = w.nodes[2]  # an honest node of B; a copy of its AC, so that its state is left alone
            prop = copy.deepcopy(ref.ac).proposal(ref.phi(), t)
            if prop is not None:
                H, votes, support = prop
                atts = ref.fg.proposal_attestations(H)
                blk = make_block(s, H, P.proposer(s), tuple(atts), tuple(votes), tuple(support))
                targets = sorted(B) if s0 <= s < s0 + r else sorted(A | B)
                for dst in targets:
                    heapq.heappush(net.queue, (t + net.latency_ms, next(net.seq), dst, "block", blk))
        if f and s >= START:
            votes = tuple(Vote(v, s, f"withheld-{s}") for v in adv)
            for n in online:
                heapq.heappush(net.queue, (t + VOTE_AT_MS, next(net.seq), n.id, "vote", votes))
        w.run_slot(s, observe)
    final = w.nodes[0].head(w.t)
    lost_pre = {c for i in first for c, s1 in first[i].items() if s1 < s0 and not prec(c, final)}
    lost_during = {c for i in first for c, s1 in first[i].items() if s1 >= s0 and not prec(c, final)}
    row.update({"lost_pre": len(lost_pre), "lost_pre_first": min((BLOCKS[c].slot for c in lost_pre), default=None),
                "lost_during": len(lost_during),
                "fin_at_fault": at_fault.get("fin"), "just_at_fault": at_fault.get("just"),
                "conf_at_fault": at_fault.get("conf"), "fin_end": BLOCKS[w.nodes[0].fg.F].slot,
                "conf_end": [BLOCKS[n.confirmed(w.t)].slot for n in online], "end_slot": s0 + r + AFTER,
                "fin_conflict": tr.fin_conflict, "agree_end": len({n.head(w.t) for n in online}) == 1})
    return row


def jobs(seeds, quick):
    out = []
    for seed in range(seeds):
        for h in ([44, 42] if quick else [48, 44, 42, 40]):
            for f in ([0, 16] if quick else [0, 8, 16]):
                if h + f > VALIDATORS:
                    continue
                for d in ([0] if f == 0 or quick else [-f, 0, f]):
                    for r in ([4] if quick else [3, 4, 5]):
                        for hold in (False, True):
                            out.append((h, f, d, 4, r, seed, hold))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="data/sweeps/minority.json")
    p.add_argument("--seeds", type=int, default=64)
    p.add_argument("--quick", action="store_true")
    args = p.parse_args()
    js = jobs(args.seeds, args.quick)
    with ProcessPoolExecutor(max_tasks_per_child=1) as ex:
        rows = list(ex.map(run, js, chunksize=1))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w") as fh:
        json.dump({"validators": VALIDATORS, "scan": SCAN, "after": AFTER, "sleep_from": SLEEP_FROM, "start": START,
                   "vote_at_ms": VOTE_AT_MS, "rows": rows}, fh, indent=0)
    print(f"{len(rows)} runs -> {args.out}")


if __name__ == "__main__":
    main()
