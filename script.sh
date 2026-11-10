#!/usr/bin/env sh
# Check both directions; each run emails the trains matching notify_rules.toml.
# SMTP credentials are read from .env by the script itself.
cd "$(dirname "$0")" || exit 1
uv run max_planner_scraper.py --origin "METZ" --destination "PARIS EST" --notify-config notify_rules.toml
uv run max_planner_scraper.py --origin "PARIS EST" --destination "METZ" --notify-config notify_rules.toml
