#!/bin/bash
# Bot installer for Ubuntu. Run: bash /root/install.sh
# Expects avby_watcher.py and/or kufar_watcher.py in /root.
# Messages are ASCII on purpose (web consoles often cannot show Cyrillic).
set -e

apt-get update
apt-get install -y python3 python3-venv

for name in avby kufar; do
  src="/root/${name}_watcher.py"
  if [ ! -f "$src" ]; then
    echo "Skipping ${name}: no file $src"
    continue
  fi

  dir="/opt/${name}bot"
  mkdir -p "$dir"
  cp "$src" "$dir/"
  envfile="$dir/token.env"

  if [ ! -f "$envfile" ]; then
    echo
    read -r -p "Paste the Telegram token for the ${name} bot (Enter = skip, token stays in file): " token
    if [ -n "$token" ]; then
      printf 'TELEGRAM_TOKEN=%s\n' "$token" > "$envfile"
      chmod 600 "$envfile"
    fi
  fi

  python3 -m venv "$dir/venv"
  "$dir/venv/bin/pip" install requests curl_cffi || "$dir/venv/bin/pip" install requests

  cat > "/etc/systemd/system/${name}bot.service" <<EOF
[Unit]
Description=${name} bot
After=network-online.target

[Service]
WorkingDirectory=$dir
EnvironmentFile=-$envfile
ExecStart=$dir/venv/bin/python $dir/${name}_watcher.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable "${name}bot"
  systemctl restart "${name}bot"
  echo "=== Started: ${name}bot ==="
done

echo
echo "Done. Check: systemctl status avbybot   or   systemctl status kufarbot"
