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

echo "[sync] 2/4 CourtListener recent opinions (10 states + Federal circuits)"
if [ -n "${COURTLISTENER_API_TOKEN:-}" ]; then
  # CourtListener free tier allows 50 requests/hour: rotate 3 slices of courts (~40 reqs/run) so every run stays under the cap.
  DAY_MOD=$(( $(date -u +%j | sed 's/^0*//') % 3 ))
  case "$DAY_MOD" in
    0) V4_COURTS="colo,coloctapp,utah,utahctapp,wyo,nm,nmctapp,kan,kanctapp" ;;
    1) V4_COURTS="okla,oklacivapp,oklacrimapp,cal,calctapp,ny,nyappdiv,tex,texcrimapp" ;;
    *) V4_COURTS="texapp,fla,fladistctapp,scotus,ca2,ca5,ca9,ca10,ca11" ;;
  esac
  python3 tools/sync_courtlistener.py --sync-v4-opinions --delta-days 14 --per-court 4 --sleep 0.5 --courts "$V4_COURTS" --apply
else
  python3 tools/sync_courtlistener.py --sync-recent-opinions --courts colo,coloctapp,utah,utahctapp,wyo,nm,nmctapp,kan,kanctapp,okla,oklacivapp,oklacrimapp,cal,calctapp,ny,nyappdiv,tex,texcrimapp,texapp,fla,fladistctapp,scotus,ca2,ca5,ca9,ca10,ca11 --apply
fi

echo "[sync] 3/4 Official Federal eCFR regulations"
for spec in "27:478" "27:479" "12:1005" "12:1006" "16:312" "16:314" "29:541" "29:1604" "29:1630"; do
  title="${spec%%:*}"
  part="${spec##*:}"
  python3 tools/ingest_ecfr.py --title "$title" --part "$part" --apply
done

if [ -n "${OCTO_EMBED_URL:-}" ] && [ -n "${OCTO_QDRANT_URL:-}" ]; then
  echo "[sync] 4/4 Incremental Qdrant vector sync"
  python3 tools/sync_vectors.py --jurisdictions us,us-co,us-ut,us-wy,us-nm,us-ks,us-ok,us-ca,us-ny,us-tx,us-fl,us-fed-2,us-fed-5,us-fed-9,us-fed-10,us-fed-11 --node-types node:regulation,node:statute,node:case --limit 2500 --workers 2 --apply
fi

echo "[sync] complete"
