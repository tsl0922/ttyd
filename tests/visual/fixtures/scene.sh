#!/bin/sh
# Deterministic terminal scene for Playwright visual baselines:
# ANSI 16/256 colours, box drawing, CJK + emoji alignment, then stays open.
printf '\033[2J\033[H'
printf '\033[1;36m┌──────────────────────────────────────────┐\033[0m\n'
printf '\033[1;36m│\033[0m  \033[1;32mViaalink ttyd\033[0m  \033[33mVisual Baseline Suite\033[0m    \033[1;36m│\033[0m\n'
printf '\033[1;36m└──────────────────────────────────────────┘\033[0m\n'
printf 'ANSI: \033[31mRED\033[0m \033[32mGRN\033[0m \033[34mBLU\033[0m \033[35mMAG\033[0m \033[36mCYN\033[0m \033[7mREV\033[0m\n'
printf 'WIDE: |日本語|中文|한국어|🚀|✅|\n'
printf 'COLS: |123456|1234|123456|12|12|\n'
printf 'SCENE_READY\n'
exec sleep 60
