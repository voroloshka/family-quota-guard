# Family Quota Guard v5.0

- When the user asks to check family quotas, limits, Gemini/Claude usage, or open Family Quota Guard, call `open_quota_guard`.
- When the user asks to resync/calibrate quota with Agy, call `calibrate_quota`.
- Never claim the background sync script uses AI tokens — it reads local Antigravity status endpoints only (`0%` quota cost).
