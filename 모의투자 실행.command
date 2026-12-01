#!/bin/zsh
cd -- "${0:A:h}" || exit 1
url='http://127.0.0.1:8000'
if /usr/bin/curl --noproxy '*' --silent --fail --max-time 2 "$url/state" | /usr/bin/grep -Eq '^(setup|live|ended)-[0-9]+$'; then
  exec /usr/bin/open "$url/welcome"
fi
exec python3 app.py --host 0.0.0.0 --port 8000 --open-browser
