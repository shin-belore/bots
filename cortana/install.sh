#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v ffmpeg >/dev/null 2>&1 || ! ldconfig -p 2>/dev/null | grep -q libopus; then
	echo "Installing system audio dependencies (ffmpeg, libopus0)..."
	apt-get update && apt-get install -y ffmpeg libopus0
fi

if [[ -d .venvs ]]; then
	rm -rf .venvs
fi
mkdir -p .venvs
python3 -m venv .venvs/MyEnv

.venvs/MyEnv/bin/python -m pip install --upgrade pip
.venvs/MyEnv/bin/python -m pip install --upgrade -r requirements.txt

.venvs/MyEnv/bin/python -c "import discord_ext_voice_recv, edge_tts, aiohttp; print('Voice deps OK')"

#.venvs/MyEnv/bin/python bot.py