# Batch <name> — <one line: what this batch tests>

Written before any run starts; `date -u > stamp.txt` right after writing it.

## Goal
<the question this batch answers, and the commit it runs>

## Arms
- **<native tag>:** RocksDB as shipped (reused natives, if any).
- **<treatment tag>:** <what differs from the last accepted arm; every `set` edit that matters>.

## Settings
<T per machine, the L1 x K grid, workloads, priorities, 40M ops, beta* 10, ttl 0; preflight and smoke on or off,
and why>

## Predictions (written before running)
1. <per workload and priority: which way the cost moves against the native, and roughly how far>

## Bar
<what result would count as better, and what would count as no change>
