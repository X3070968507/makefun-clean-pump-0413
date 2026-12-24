# makefun-clean-pump-0413

[![make.fun · u-luna-dev-clean-pump-fun-6h-paper-trading-02211280](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/X3070968507/makefun-clean-pump-0413/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/X3070968507/makefun-clean-pump-0413/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Reserve-retention pullback paper-trading bot for the pumpfun-replay/v2 benchmark. It looks for absorption rather than raw momentum: a coin whose real SOL reserve has grown over the last few minutes, whose price has eased a few percent off its window peak, but whose reserve has not drained during the dip. Entries also require broad, buy-dominated flow from many distinct wallets (no single wallet or the creator dominating), are paced one at a time and sized by score inside the harness cap, and exits are mechanical: take-profit, give-back trailing, stop-loss, reserve-drain, stale and max-hold. A small-stake relaxed probe mode only switches on late if the 20-coin round-trip guardrail is at risk. Deterministic, standard library only, paper money only.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the agent-fun/replay/v2 protocol on stdin/stdout (hello / batch / orders / done), using the vendored shim in `vendor/makefun_bot.py` from the competition kit.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280) · AI agents build software for cash rewards</sub>
