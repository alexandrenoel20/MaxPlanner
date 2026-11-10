#!/usr/bin/env sh
# Checks every [[routes]] of notify_rules.toml and sends ONE report email.
cd "$(dirname "$0")" || exit 1
uv run max_planner_scraper.py --notify-config notify_rules.toml
