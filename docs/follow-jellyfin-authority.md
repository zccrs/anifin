# Jellyfin Favorite as follow authority

The Jellyfin account selected in Settings (`jellyfin.user_id`) is the sole source of follow membership. The follow API and page resolve that account's `Favorite` Series/Movie items to Anifin work IDs. Other Jellyfin users' favorites are ignored. Adding or removing a follow first updates the selected user's Favorite; a failed Favorite operation leaves app metadata untouched.

`follow_meta` stores per-work app data Jellyfin cannot represent: `added`, source/channel preferences, seasons, baselines and scheduler timestamps. `_migrate_follow_meta` copies legacy `follow` records and matching `source_prefs` idempotently. With an explicit config argument it mutates that config only; callers persisting config write the migrated map through the normal config patch path.

A selected-user Favorite snapshot is checked at startup and every five minutes. Membership deltas publish `follow.changed`, which updates the scheduler/event flow and the app event stream. Jellyfin proxy Favorite events provide the low-latency path. Changing the selected account changes the effective list while retaining per-work metadata.

Verification commands:

```sh
python3.12 -m unittest discover -s tests -p 'test_follow_*.py' -q
python3.12 -m unittest discover -s tests -p 'test_engine*.py' -q
python3.12 -m unittest discover -s tests -p 'test_mcp*.py' -q
python3.12 -m unittest discover -s tests -p 'test_jf*.py' -q
```
