# Pump.fun 6H Paper Sprint (Dec 15)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/bal-mond/pump-dec15-20261215/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/bal-mond/pump-dec15-20261215/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard)

A deterministic paper-trading bot for the pumpfun-replay template, tightened from the Dec 14 entry whose dev-window slices were variance-heavy: it only buys deep dips (50–62% below the trailing high) on curves with at least 40 SOL of proven real reserve while buyers are actively stepping in (4 of the last 6 trades buys, non-negative 30-slot flow), sized 0.30 SOL with one confirmation add into proven strength, a +10% take-profit, −5% stop-loss, trailing stop and time stop. Tiny paced 0.011 SOL probes satisfy the 20-coin round-trip guardrail so the main book never churns against the 125 bps-per-side curve fees. Paper money only; no real funds are traded.
