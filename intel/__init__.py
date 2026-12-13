"""Read-only market-intelligence research service.

Independent of the trading session: it never imports the runner, the engine,
the strategies, the broker websocket or any LLM client, and its configuration
is never parsed by `app.config.settings`. It records point-in-time observations
under C:\\NiftyData\\intel\\ for later research; nothing here feeds a trading
decision. See docs/STRATEGY_LAB.md and docs/INTEL.md.
"""
