#!/bin/bash
# Install (or reinstall) the WITNESS wake relay as a launch daemon on this Mac.
# Run from anywhere:  bash macmini_relay/install.sh       (asks for your password)
# Remove it with:     bash macmini_relay/install.sh --uninstall
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
DEST=/Library/LaunchDaemons/com.witness.relay.plist

if [[ "${1:-}" == "--uninstall" ]]; then
  sudo launchctl bootout system "$DEST" 2>/dev/null || true
  sudo rm -f "$DEST"
  echo "Removed the WITNESS relay. relay.json and relay_state.json are left in $DIR."
  exit 0
fi

if [[ ! -f "$DIR/relay.json" ]]; then
  cp "$DIR/relay.example.json" "$DIR/relay.json"
  echo "Made $DIR/relay.json from the example. Fill in token and pc_host,"
  echo "set \"enabled\": true, then run this again."
  exit 0
fi
/usr/bin/python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$DIR/relay.json" \
  || { echo "relay.json isn't valid JSON"; exit 1; }

sed -e "s#__RELAY_DIR__#$DIR#g" -e "s#__USER__#$(id -un)#g" \
  "$DIR/com.witness.relay.plist" > "$DIR/.com.witness.relay.plist"
sudo launchctl bootout system "$DEST" 2>/dev/null || true
sudo cp "$DIR/.com.witness.relay.plist" "$DEST"
rm -f "$DIR/.com.witness.relay.plist"
sudo chown root:wheel "$DEST"
sudo chmod 644 "$DEST"
sudo launchctl bootstrap system "$DEST"
echo "WITNESS relay installed. Log: $DIR/relay.log"
