cat << 'EOF' > /etc/systemd/system/bot-cortana.service
[Unit]
Description=Discord Bot - Cortana, The Lovely
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bots/cortana
EnvironmentFile=/opt/bots/cotana/.env
ExecStart=/opt/bots/cortana/.venvs/MyEnv/bin/python -u bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF