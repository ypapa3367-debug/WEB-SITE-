#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
. .venv/bin/activate
exec python bot.py
