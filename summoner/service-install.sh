cat << 'EOF' > /etc/systemd/system/bot-summoner.service
[Unit]
Description=Discord Bot - Summoner, Necromancer of Minions
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bots/summoner
EnvironmentFile=/opt/bots/summoner/.env
ExecStart=/opt/bots/summoner/.venvs/MyEnv/bin/python -u bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF