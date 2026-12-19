#!/usr/bin/env bash

if [[ -d .venvs ]]; then
	rm -rf .venvs
fi
mkdir -p .venvs
python3 -m venv .venvs/MyEnv

.venvs/MyEnv/bin/python -m pip install --upgrade pip
.venvs/MyEnv/bin/python -m pip install --upgrade discord.py redgifs Pillow yt_dlp aiohttp

.venvs/MyEnv/bin/python bimbo.py