#!/bin/bash

# Ensure the script is run as root
if [ "$EUID" -ne 0 ]; then
  echo "Please run as root (e.g., sudo ./set_timezone.sh)"
  exit 1
fi

TIMEZONE="America/Los_Angeles"

echo "Setting system timezone to $TIMEZONE..."

# Method 1: Standard systemd approach (works on KVM VPS instances)
if command -v timedatectl &> /dev/null && pidof systemd &> /dev/null; then
  timedatectl set-timezone "$TIMEZONE"
else
  # Method 2: Fallback symlink approach (for minimal images or OpenVZ containers)
  if [ -f "/usr/share/zoneinfo/$TIMEZONE" ]; then
    ln -sf "/usr/share/zoneinfo/$TIMEZONE" /etc/localtime
    echo "$TIMEZONE" > /etc/timezone
  else
    echo "Error: Timezone file /usr/share/zoneinfo/$TIMEZONE not found."
    echo "Try installing the tzdata package first (e.g., apt install -y tzdata or yum install -y tzdata)."
    exit 1
  fi
fi

# Verify the change
echo "Timezone updated successfully. Current system time:"
date