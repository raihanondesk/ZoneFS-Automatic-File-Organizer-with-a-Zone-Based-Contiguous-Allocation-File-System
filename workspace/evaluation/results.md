# ZoneFS evaluation

3 seeds × 1500 operations on a 64 MB disk (4 KB blocks), kept 60–82% full. Mean of the seeds.

| Metric | ZoneFS | First-fit | Best-fit |
|---|---|---|---|
| External fragmentation, mean | 59.6% | 66.1% | 65.4% |
| External fragmentation, final | 51.4% | 54.7% | 58.0% |
| Free holes, mean | 4.7 | 25.3 | 23.9 |
| Failed: fragmentation | 0.0 | 11.7 | 7.7 |
| Failed: disk full | 0.0 | 0.0 | 0.0 |
| Blocks moved | 1,585,420 | 28,822 | 34,548 |
| Type spread (1.0 = grouped) | 1.00 | 3.82 | 7.34 |
| Time (s) | 4.69 | 0.65 | 0.64 |

## Reading the results

- ZoneFS refused 0 requests because of fragmentation; first-fit refused 11.7 and best-fit 7.7 per run, although enough free space existed.
- ZoneFS kept free space in 4.7 runs on average (at most a zone tail and a gap per zone); first-fit averaged 25.3 and best-fit 23.9 holes.
- Files of one type sit side by side in ZoneFS (spread 1.00); first-fit scatters them over 3.8x and best-fit over 7.3x the space they use.
- The cost: ZoneFS copied 1,585,420 blocks to keep zones packed and move zones, 55x first-fit's 28,822, and took 4.7 s against 0.7 s.
- The textbook fragmentation figure (1 - largest free run / free space) stays high for ZoneFS because each zone keeps its own free tail by design; those tails are still usable, because a full zone grows and takes them back.
