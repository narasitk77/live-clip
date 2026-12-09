"""Sanity sim of the canvas clock rules (design 1 + graft). Pure decision function + scripted instances. No ffmpeg."""
FILL_LEAD, LATE, AHEAD, HOLD_MAX, HOLD_WAIT, TICK, SEG, FILL = 0.5, 2.0, 8.0, 8.0, -1.5, 0.25, 2.0, 1.0


def canvas_tick(e, inst, hold, out):
    """e: published edge - now (None before the first live publish). inst: None or {'alive','produced','ready':[segs]}.
    hold: None|'rendering'|'ready'. out: None or {'hold_s','slate'} (this outage so far). -> list of actions."""
    producing = bool(inst and inst['alive'] and inst['produced'])
    if producing and e > AHEAD:
        return [('cut', 'ahead')]       # (before publishing: a burst must not run the reader out of the listed window)
    if inst and inst['ready']:
        return [('live', inst['ready'])]
    acts = []
    if producing and e < -LATE:
        return [('cut', 'late'), ('hold',)] if hold is None else [('cut', 'late')]
    if producing and e < -1 and hold is None:
        acts.append(('hold',))          # speculative: the instance may be about to fall over
    if producing or e is None or e >= FILL_LEAD:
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


def sim(script, T=90, hold_secs=1.0):
    """script(t) -> 'up' | 'down' | 'slow' | 'freeze' (what the stage/instance does at wall time t)."""
    now, e, inst, hold, hold_at, out, k, log, emin, emax = 0.0, None, None, None, 0, None, 0, [], 9, -9
    nxt_seg = None
    while now < T:
        st = script(now)
        # instance lifecycle: spawns when the stage is up and none runs; first segment after 4 s
        if inst is None and st != 'down':
            k += 1
            inst = {'alive': True, 'produced': False, 'ready': [], 'k': k}
            nxt_seg = now + 4.0
        if inst and st == 'down' and inst['alive']:
            inst['alive'] = False                     # EOF: the read ended
        if inst and st == 'freeze':
            nxt_seg = max(nxt_seg, now + SEG)      # frozen input: nothing comes, then real time again
        if inst and inst['alive'] and now >= nxt_seg and st != 'freeze':
            inst['ready'].append(SEG)
            nxt_seg += SEG / {'slow': 0.9, 'burst': 2.0}.get(st, 1.0)
        if hold == 'rendering' and now >= hold_at:
            hold = 'ready'
        for a in canvas_tick(e, inst, hold, out):
            if a[0] == 'live':
                for d in a[1]:
                    e = (e or 0) + d
                    log.append((now, 'live', inst['k']))
                inst['ready'], inst['produced'], out = [], True, None
                hold = None
            elif a[0] == 'cut':
                log.append((now, 'cut-' + a[1], inst['k']))
                inst = None
            elif a[0] == 'hold' and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
            elif a[0] == 'fill':
                out = out or {'hold_s': 0, 'slate': False}
                if a[1] == 'hold':
                    out['hold_s'] += FILL
                else:
                    out['slate'] = True
                e += FILL
                log.append((now, a[1], None))
        if inst and not inst['alive'] and not inst['ready']:
            inst = None                               # reaped after its last segment was published
            if hold is None:
                hold, hold_at = 'rendering', now + hold_secs
        if e is not None:
            emin, emax = min(emin, e), max(emax, e)
        now += TICK
        if e is not None:
            e -= TICK
    return log, emin, emax


def check(name, script, emax_ok=4.0, **kw):
    log, emin, emax = sim(script, **kw)
    kinds = [x[1] for x in log]
    # hold never after slate inside one outage; no live of an instance after it was cut
    cut = set()
    ok = True
    seen_slate = False
    for t, kind, k in log:
        if kind.startswith('cut'):
            cut.add(k)
        if kind == 'live':
            if k in cut:
                ok = False
            seen_slate = False
        if kind == 'slate':
            seen_slate = True
        if kind == 'hold' and seen_slate:
            ok = False
    holds = max((sum(1 for _ in g) for g in [[1]]), default=0)
    print(f'{name:28s} e in [{emin:5.2f},{emax:5.2f}]  rules ok={ok}  live={kinds.count("live")} hold={kinds.count("hold")} '
          f'slate={kinds.count("slate")} cuts={[x for x in kinds if x.startswith("cut")]}')
    assert emin > -2.6 and emax < emax_ok and ok, name


if __name__ == '__main__':
  check('steady', lambda t: 'up')
  check('drop 20-40 s', lambda t: 'down' if 20 <= t < 40 else 'up')
  check('short drop 20-23 s (repull)', lambda t: 'down' if 20 <= t < 23 else 'up')
  check('drop, slow hold render 3 s', lambda t: 'down' if 20 <= t < 40 else 'up', hold_secs=3.0)
  check('freeze 30-50 s', lambda t: 'freeze' if 30 <= t < 50 else 'up')
  check('slow 0.9x', lambda t: 'slow')
  check('flapping every 7 s', lambda t: 'down' if int(t) % 7 < 2 else 'up')
  check('burst 2x 30-60 s', lambda t: 'burst' if 30 <= t < 60 else 'up', emax_ok=10.5)
