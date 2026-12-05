# Engineering challenge: Missing sessions in replay data

## What we found

We tested what happens when the app misses a market release and the next API response contains only one bar. The original merge joined that bar to older history even though four trading sessions were missing. Training could then treat a price move across several sessions as a next-day label.

## What we changed

The app keeps earlier bars only if the new snapshot overlaps them or the instructor’s previous response identifies the new bar as the next trading session. New API rows replace older copies. If the app cannot verify the join and has too little usable history, it sends an `INSUFFICIENT_DATA` abstention. A normal Friday-to-Monday transition still works. [Continuity fix](https://github.com/lioncovehx/nvda-22I-0783/commit/83e4fc8)

## How we checked

- The replay tests cover a missed release, corrections to earlier bars, and a valid weekend transition after restart. [History tests](tests/test_history.py)
- The adaptation tests verify that the trainer waits for enough labels, saves the exact input snapshot, and puts a passing candidate into service. A rejected candidate leaves the previous model active. [Mock adaptation evidence](evidence/mock-adaptation.json)
- A fresh checkout restored both DVC versions: 1,000 rows at `3724a5c` and 1,259 at `477f588`. [DVC pointer](data/nvda.csv.dvc)
