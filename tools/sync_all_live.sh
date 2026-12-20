#!/usr/bin/env bash
# Daily automated live sync for Precedent on vps (zero API key needed for public feeds).
# Discovers current Docker IPs for octo-embed and octo-qdrant dynamically, updates .hack_env
# only if an IP shifted, syncs CourtListener hierarchy + recent opinions + eCFR parts, and
# runs incremental SHA-256 vector syncing (skipping unchanged passages).
set -euo pipefail

REPO_DIR="${PRECEDENT_DIR:-/home/ubuntu/precedent}"
ENV_FILE="${PRECEDENT_ENV:-/home/ubuntu/.hack_env}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

cd "$REPO_DIR"

EMBED_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' octo-embed 2>/dev/null || true)"
QDRANT_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' octo-qdrant 2>/dev/null || true)"

if [ -n "$EMBED_IP" ] && [ -n "$QDRANT_IP" ]; then
  export OCTO_EMBED_URL="http://${EMBED_IP}:11434"
  export OCTO_QDRANT_URL="http://${QDRANT_IP}:6333"
  if [ -f "$ENV_FILE" ]; then
    python3 - "$ENV_FILE" "$OCTO_EMBED_URL" "$OCTO_QDRANT_URL" <<'PY'
import os, pathlib, sys
env_path = pathlib.Path(sys.argv[1])
updates = {"OCTO_EMBED_URL": sys.argv[2], "OCTO_QDRANT_URL": sys.argv[3]}
lines = env_path.read_text().splitlines()
changed = False
out, seen = [], set()
for line in lines:
    s = line.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        kn = k.strip().removeprefix("export ")
        if kn in updates:
            seen.add(kn)
            if v.strip() != updates[kn]:
                changed = True
            out.append(f"{kn}={updates[kn]}")
            continue
    out.append(line)
for kn, val in updates.items():
    if kn not in seen:
        out.append(f"{kn}={val}")
        changed = True
if changed:
    tmp = env_path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(env_path)
    print("Updated container URLs in env file")
PY
  fi
fi

echo "[sync] 1/4 CourtListener court hierarchy"
python3 tools/sync_courtlistener.py --sync-courts --apply

echo "[sync] 2/4 CourtListener recent opinions (Colorado + Federal)"
python3 tools/sync_courtlistener.py --sync-recent-opinions --courts colo,coloctapp,scotus,ca10 --apply

echo "[sync] 3/4 Official Federal eCFR regulations"
for spec in "27:478" "27:479" "12:1006" "29:541"; do
  title="${spec%%:*}"
  part="${spec##*:}"
  python3 tools/ingest_ecfr.py --title "$title" --part "$part" --apply
done

if [ -n "${OCTO_EMBED_URL:-}" ] && [ -n "${OCTO_QDRANT_URL:-}" ]; then
  echo "[sync] 4/4 Incremental Qdrant vector sync"
  python3 tools/sync_vectors.py --jurisdictions us,us-co,us-fed-10 --node-types node:regulation,node:statute,node:case --limit 1500 --workers 2 --apply
fi

echo "[sync] complete"
