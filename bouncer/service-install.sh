cat << 'EOF' > /etc/systemd/system/bot-bouncer.service
[Unit]
Description=Discord Bot - Bouncer, The Vigilant
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bots/bouncer
EnvironmentFile=/opt/bots/bouncer/.env
ExecStart=/opt/bots/bouncer/.venvs/MyEnv/bin/python -u bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF