When the `family-quota-guard` plugin is active:
- If the user asks about their remaining quota, family limits, calibration, or admin quota settings, call `open_quota_guard` (on `family-quota-guard_quota_guard`).
- If the user shares a screenshot of Antigravity Usage or gives remaining `%` / reset timers to calibrate, call `calibrate_quota` (on `family-quota-guard_quota_guard`).
- Respect any quota block or heavy-model restriction emitted by `Family Quota Guard` without attempting to bypass hooks or token counters.
