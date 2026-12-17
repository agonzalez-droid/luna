# Regime gate

A simple classifier on rates direction, credit spreads, VIX term structure, and market breadth sorts the world into four regimes: expansion, late-cycle, stress, and recovery.

Each sleeve is only live in the regimes where it backtested positive. Value is throttled in liquidity-driven melt-ups. Momentum is throttled when cross-asset correlations spike.
