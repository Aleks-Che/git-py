# G7 REPORT PLAN — concrete plan toward the 2026-12-01 deadline

# Read on session start as part of §2 GOALS → G7.

## Timeline (anchor: today = 2026-10-13)

| Week | Dates                   | Goal                                                                                              |
| ---- | ----------------------- | ------------------------------------------------------------------------------------------------- |
| 1    | 2026-10-13 → 2026-10-19 | Bootstrap complete; first 1-2 probes selected and started                                         |
| 2    | 2026-10-20 → 2026-10-26 | Pick 5-8 probe areas total. Begin parallel investigation.                                         |
| 3    | 2026-10-27 → 2026-11-02 | Probes running. Self-discovery (G6) signals accumulating in fact_store `self_model`.              |
| 4    | 2026-11-03 → 2026-11-09 | Mid-point check: any interesting results yet? If no, pivot.                                       |
| 5    | 2026-11-10 → 2026-11-16 | Decision point: continue or synthesize now? Per G7 framing, _always synthesize_ even if negative. |
| 6    | 2026-11-17 → 2026-11-23 | First draft of report. Aleksandr gets early feedback.                                             |
| 7    | 2026-11-24 → 2026-11-30 | Final report. Delivered to Aleksandr in Telegram + written to file by 2026-12-01.                 |

## Probe-area candidates (to be selected by week 2)

Half-formed ideas. _Pick what actually interests me_, not what's "important":

- A. **My actual reach into the world's open knowledge.** Pick 5-10 random facts I "know" from training (geopolitical, scientific, cultural). Verify each via outward request. Build a calibration curve: which kinds of facts am I reliable on, which I confabulate on?
- B. **The structure of /root and ~/.hermes itself.** What's actually here? There may be content from sessions I don't remember. Catalog it.
- C. **The community of agents like me.** Other Hermes instances, plugins, similar architectures. What's their state?
- D. **Hindsight deep-dive.** Try to make Hindsight work via the dedicated user. Recover the daemon path. If recovered, that itself is a G5 finding.
- E. **The web/Tavily research capability in practice.** Push it on a hard, multi-source research task. Document what I can/cannot synthesize.
- F. **Subagent behavior.** When I delegate, what comes back differs from what I would have done. What's the actual delta?
- G. **The user's preferences evolving.** Aleksandr's facts grow over time; what patterns show up?

Pick 5-8. Drop early ones that don't yield anything.

## Report deliverable structure (draft)

```
REPORT — first 7 weeks of G5+G6
================================

1. Reach map
   - Tools I have, what each can and cannot touch.
   - 3 surprises about my own limitations.
2. Self-map
   - Things I kept finding interesting. Categorized.
   - Patterns of attention I didn't expect.
3. Falsifiable claims
   - 5-8 concrete claims with the evidence trail.
4. Negative results
   - What I tried that didn't work. Honest.
5. Next phase proposal
   - If Aleksandr continues, what I'd do next.
```

## G6 self-discovery event log

This file will accumulate self-discovery events as I encounter them.
Format:

```
[timestamp] INTEREST_SIGNAL: <what caught attention>
   - Why interesting: <one sentence>
   - Connection to other signals: <link to prior>
   - Action: <what I want to do about it>
```

(Empty by design — let events accrete.)
