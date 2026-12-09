"""Sim of the canvas rule (canvas_tick, ported to app.py as is) against what a push actually needs. No ffmpeg.

A push reads out.m3u8 with logo_input: it starts 3 pieces back from the end of the playlist as it is when it connects
and from then on reads at real time (-readrate 1, after ffmpeg's 0.5 s initial burst), whatever the canvas does. Its
margin is what is published beyond where its clock says it should be reading: margin(t) = edge(t) - (start + 0.5 + t -
connect); below 0 it runs dry ("Resumed reading", the row's 'ไม่เรียบ'). So margin = (3 pieces - 0.5) + e(t) - e(connect),
e = published edge - now: what keeps a push smooth is e never falling much below where it stood when the push connected.
Measured end to end before this rule: e +3.2..+6.3 during an instance (its start burst went out at once), +0.5 or less on
the slate, down to -2.7 under load: a push that joined during an instance ran dry on every slate.

The rule (canvas_tick gets e - LEAD):
- every piece, live or filler, goes out only while e is under LEAD: live pieces wait in the instance's queue, fillers
  likewise; e sits in [LEAD - tick, LEAD + one piece] in every state. The thresholds (late, hold wait) are relative to it.
- "ahead" is the instance's queue (more than AHEAD s waiting), not e; its start burst (~6 s) only waits.
- real time for the canvas starts at its first feed, the piece just published being the one playing: the lead is held
  from what the first instance actually delivers (a fixed anchor with no start burst would wait for content that never
  comes and cut the instance "late"; with a big burst it would hold back what the first push already counts on).
- fillers are one instance segment long (a GOP): with half-length fillers a push that joins on the slate starts only
  ~2.9 s back and the slate's own steps leave it ~1.2 s, nothing for a slow filler.
- the next piece is re-timed off the tick as soon as it is known (canvas_stage), so the gate lands it with a rename: a
  remux done at the gate comes off every push's margin (measured: 0.07 s idle, up to 1.6 s with an encode alongside).
The LEAD level itself changes no push's margin; only the swing does (try LEAD = 1 or 6: the same numbers).

Every scenario runs with a push connecting at EVERY sample after the first feed (at canvas birth right after the start
burst, mid-instance, mid-slate, at every join, right after an instance's short last piece) and asserts each one's margin
stays >= MARGIN_MIN, and scans fillers at 0.7x for 3 s starting anywhere from 4 s into an outage. What no rule fixes:
the canvas itself stalling (one publish blocked for seconds); fillers slower than real time for long (their deficit
grows 0.3 s every second at 0.7x); and a slowdown in the first ~4 s of an outage, before its first filler can be
re-timed ahead (the hold must be rendered first): 0.7x there dips a push by about one re-time (printed, not asserted).
Run: python3 docs/canvas/tick_sim.py"""
LEAD, LATE, AHEAD, HOLD_MAX, HOLD_WAIT, TICK = 3.0, 1.5, 10.0, 8.0, -1.5, 0.25
MARGIN_MIN = 1.0
READ_BURST = 0.5      # ffmpeg's -readrate_initial_burst default: the reader starts this far ahead of its clock


def canvas_tick(e, inst, hold, out):
    """The rule, as app.canvas_tick. e: published edge - now - LEAD (None before the first live publish). inst: None or
    {'alive', 'produced', 'ready': [durations], 'seg'}. hold: None|'rendering'|'ready'. out: None or {'hold_s','slate'}."""
    producing = bool(inst and inst['alive'] and inst['produced'])
    if producing and len(inst['ready']) * inst['seg'] > AHEAD:
        return [('cut', 'ahead')]       # its queue, before publishing: what a sender let out at once only adds delay
    if inst and inst['ready']:
        return [('live', 1)] if e is None or e < 0 else []      # the gate: a piece goes out only while under the lead
    acts = []
    if producing and e < -LATE:
        return [('cut', 'late')] + canvas_tick(e, None, hold, out)      # and what replaces it, in the same tick
    if producing and e < -0.5 and hold is None:
        acts.append(('hold',))          # speculative: the instance may be about to fall over
    if producing or e is None or e >= 0:
        return acts
    out = out or {'hold_s': 0, 'slate': False}
    if not out['slate'] and out['hold_s'] < HOLD_MAX:
        if hold == 'ready':
            return acts + [('fill', 'hold')]
        if hold is None:
            acts.append(('hold',))
            hold = 'rendering'
        if e > HOLD_WAIT:
            return acts + [('wait',)]
    return acts + [('fill', 'slate')]


def sim(script, rule=canvas_tick, T=150, seg=1.92, hold_secs=0.5, burst=3, first=3.0,
        fill_cost=lambda t: 0.07, live_cost=lambda t: 0.14):
    """script(t) -> 'up' | 'down' | 'slow' | 'freeze' | 'burst' (the stage / instance at wall time t). An instance's
    first segment comes `first` s after it starts, then burst-1 more within 0.9 s (its start burst, measured), then real
    time. At EOF its last, partial segment comes out (0.2 s shorter: its picture trimmed to its sound). fill_cost(t) /
    live_cost(t): wall seconds one re-time (probe + remux) takes; a filler is re-timed off the tick as soon as it is
    known (canvas_stage), a live piece too while it waits in the queue - else at the gate, the tick blocked meanwhile."""
    now, edge, inst, hold, hold_at, out, k, ever, staged = 0.0, None, None, None, 0.0, None, 0, False, None
    pieces, samples, log = [], [], []

    def sample():       # (wall time, content published so far, the last 3 pieces, pieces, e)
        samples.append((now, sum(d for _, d, _ in pieces), sum(d for _, d, _ in pieces[-3:]), len(pieces), edge - now))

    def publish(dur, kind, ident, cost):
        nonlocal now, edge, staged
        if staged and staged[:3] == (len(pieces), kind, ident):
            cost = max(0.0, staged[3] - now) + 0.01     # re-timed ahead: waited for if need be, then a rename
        staged = None
        now += cost                      # the tick is blocked meanwhile: the piece appears at the end
        if edge is not None:
            sample()                     # just before it lands: the bottom
        edge = (now if edge is None else edge) + dur
        pieces.append((now, dur, kind))
        sample()
        log.append((now, kind, ident))

    while now < T:
        st = script(now)
        if inst is None and st != 'down':
            k += 1
            inst = {'alive': True, 'produced': False, 'ready': [], 'k': k, 'seg': seg, 'nxt': now + first, 'boost': burst - 1, 'last': None}
        if inst and inst['alive']:
            if st == 'down':
                inst['alive'] = False
                if inst['last'] is not None and min(seg, now - inst['last']) - 0.2 > 0:
                    inst['ready'].append(min(seg, now - inst['last']) - 0.2)
            elif st == 'freeze':
                inst['nxt'] = max(inst['nxt'], now + seg)
            elif now >= inst['nxt']:
                inst['ready'].append(seg)
                inst['last'] = now
                if inst['boost'] > 0:
                    inst['boost'] -= 1
                    inst['nxt'] += 0.45
                else:
                    inst['nxt'] += seg / {'slow': 0.9, 'burst': 2.0}.get(st, 1.0)
        if hold == 'rendering' and now >= hold_at:
            hold = 'ready'
        if edge is not None:
            sample()                                  # the bottom of the sawtooth, tick by tick
        if ever:
            acts = rule(edge - now - LEAD, inst, hold, out)
        else:
            acts = [('live', len(inst['ready']))] if inst and inst['ready'] else []     # before the first feed: as it comes
        for a in acts:
            if a[0] == 'live':
                for _ in range(a[1]):
                    publish(inst['ready'].pop(0), 'live', inst['k'], live_cost(now))
                inst['produced'], out, hold = True, None, None
                if not ever and len(pieces) >= 3:
                    ever = True               # real time for the canvas starts here: the last piece is the one playing now
                    edge = now + LEAD + pieces[-1][1]
            elif a[0] == 'cut':
                log.append((now, 'cut-' + a[1], inst['k']))
                inst = None
            elif a[0] == 'hold' and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
            elif a[0] == 'fill':
                out = out or {'hold_s': 0, 'slate': False}
                if a[1] == 'hold':
                    out['hold_s'] += seg
                else:
                    out['slate'] = True
                publish(seg, a[1], None, fill_cost(now))
        if inst and not inst['alive'] and not inst['ready']:
            inst = None                               # reaped once its last segment went out; its hold is of that one
            if ever and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
        if ever:                                      # canvas_next + canvas_stage
            if inst and inst['ready']:
                want = (len(pieces), 'live', inst['k'])
            elif inst and inst['alive'] and inst['produced'] and edge - now - LEAD >= -1:
                want = None
            else:
                want = next(((len(pieces), a[1], None) for a in rule(-1e-3, None, hold, out) if a[0] == 'fill'), None)
            if want and (not staged or staged[:3] != want):
                staged = want + (now + (live_cost if want[1] == 'live' else fill_cost)(now),)
        now += TICK
    return log, samples, pieces


def margins(samples, seg, window=60.0):
    """Every push that could connect (one per sample after the first feed): its lowest margin over the next window s.
    Not while the last 3 pieces are not whole (logo_feed: an instance's last piece can be 0.05 s, and a push starting
    from it would have ~2 s less to go on). -> [(connect time, lowest margin, when)]"""
    res = []
    first = next(i for i, s in enumerate(samples) if s[3] >= 3)       # the feed: 3 pieces published
    for i in range(first, len(samples)):
        tc, pos_c, last3, _, _ = samples[i]
        if last3 < 3 * seg - 0.5:
            continue
        start = pos_c - last3
        low = min(((pos - (start + READ_BURST + t - tc)), t) for t, pos, _, _, _ in samples[i:] if t - tc <= window)
        res.append((tc, *low))
    return res


def check(name, script, quiet=False, floor=MARGIN_MIN, seg=1.92, **kw):
    log, samples, pieces = sim(script, seg=seg, **kw)
    seen_slate, cut, ok = False, set(), True
    for t, kind, k in log:
        if kind.startswith('cut'):
            cut.add(k)
        if kind == 'live':
            ok = ok and k not in cut
            seen_slate = False
        seen_slate = seen_slate or kind == 'slate'
        ok = ok and not (kind == 'hold' and seen_slate)
    feed = next(i for i, s in enumerate(samples) if s[3] >= 3)
    es = [s[4] for s in samples[feed + 1:]]
    worst = min(margins(samples, seg), key=lambda x: x[1])
    kinds = [x[1] for x in log]
    if not quiet:
        print(f'{name:36s} e [{min(es):5.2f},{max(es):5.2f}]  push margin >= {worst[1]:5.2f} (joined {worst[0]:5.1f}s, low at {worst[2]:5.1f}s) '
              f'live={kinds.count("live")} hold={kinds.count("hold")} slate={kinds.count("slate")} cuts={[x for x in kinds if x.startswith("cut")]}')
    assert ok, f'{name}: a hold after the slate, or a cut instance on air'
    assert worst[1] >= floor, f'{name}: a push joining at {worst[0]:.1f}s runs to {worst[1]:.2f}s margin at {worst[2]:.1f}s'
    return kinds, worst[1]


def slow(t0, secs, seg, base=0.07):
    """Fillers produced at 0.7x real time for secs from t0: each one takes 1/0.7 of its length to re-time."""
    return lambda t: seg / 0.7 if t0 <= t < t0 + secs else base


def scenarios(seg):
    drop = lambda t: 'down' if 20 <= t < 60 else 'up'      # noqa: E731
    return [
        ('steady', lambda t: 'up', {}),
        ('drop 20-40 s', lambda t: 'down' if 20 <= t < 40 else 'up', {}),
        ('short drop 20-23 s (repull)', lambda t: 'down' if 20 <= t < 23 else 'up', {}),
        ('drop, slow hold render 3 s', lambda t: 'down' if 20 <= t < 40 else 'up', {'hold_secs': 3.0}),
        ('freeze 30-50 s', lambda t: 'freeze' if 30 <= t < 50 else 'up', {}),
        ('slow 0.9x', lambda t: 'slow', {}),
        ('flapping every 7 s', lambda t: 'down' if int(t) % 7 < 2 else 'up', {}),
        ('burst 2x 30-60 s', lambda t: 'burst' if 30 <= t < 60 else 'up', {}),
        ('no start burst', lambda t: 'down' if 30 <= t < 50 else 'up', {'burst': 1}),
        ('10 drops, one every 15 s', lambda t: 'down' if t > 15 and t % 15 < 6 else 'up', {}),
        ('drop, fillers 0.7x 3 s on the hold', drop, {'fill_cost': slow(24, 3, seg)}),
        ('drop, fillers 0.7x 3 s at the slate', drop, {'fill_cost': slow(30, 3, seg)}),
        ('drop, fillers 0.7x 3 s mid-slate', drop, {'fill_cost': slow(36, 3, seg)}),
        ('drops under load (1.6 s re-times)', lambda t: 'down' if 20 <= t < 40 or 70 <= t < 90 else 'up',
         {'fill_cost': lambda t: 1.6, 'live_cost': lambda t: 1.6}),
    ]


if __name__ == '__main__':
    for seg in (1.92, 2.1333):             # 25 fps (48 frames) and 30 fps (64 frames)
        print(f'--- pieces of {seg:.2f} s')
        for name, script, kw in scenarios(seg):
            check(name, script, seg=seg, **kw)
    for seg in (1.92, 2.1333):
        later = min(check('', lambda t: 'down' if 20 <= t < 60 else 'up', quiet=True, seg=seg, fill_cost=slow(t0, 3, seg))[1]
                    for t0 in [24 + i * 0.5 for i in range(32)])
        start = min(check('', lambda t: 'down' if 20 <= t < 60 else 'up', quiet=True, seg=seg, floor=-99, fill_cost=slow(t0, 3, seg))[1]
                    for t0 in [20 + i * 0.25 for i in range(16)])
        print(f'fillers at 0.7x for 3 s, pieces of {seg:.2f} s: starting 4-20 s into the outage, every push >= {later:.2f} s; '
              f'starting in its first 4 s (the limit): >= {start:.2f} s')
    k, _ = check('short drop (repull), again', lambda t: 'down' if 20 <= t < 23 else 'up', quiet=True)
    assert 'hold' in k and 'slate' not in k, 'a ~3 s re-pull is covered by the hold alone'
    assert 'cut-late' in check('freeze', lambda t: 'freeze' if 30 <= t < 50 else 'up', quiet=True)[0]
    assert 'cut-ahead' in check('burst', lambda t: 'burst' if 30 <= t < 60 else 'up', quiet=True)[0]
    print('tick_sim: every scenario, every push: margin >=', MARGIN_MIN)
