cat << 'EOF' > /etc/systemd/system/bot-bimbo.service
[Unit]
Description=Discord Bot - Bimbo, The Friendly
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bots/bimbo
EnvironmentFile=/opt/bots/bimbo/.env
ExecStart=/opt/bots/bimbo/.venvs/MyEnv/bin/python -u bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF