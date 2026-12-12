#!/usr/bin/env bash
# Local mirror of .github/workflows/collect.yml "Collect all sources".
set -o pipefail

export CONTACT_EMAIL="chahat38@users.noreply.github.com"
export TENDERSCOUT_DB_PATH="collector/tenderscout.db"

cd "$(dirname "$0")/.." || exit 1
mkdir -p collector/logs

# Seed from the committed demo snapshot so today's crawl adds to the
# rows the demo already ships (CI starts empty; locally we keep history).
cp -f collector/demo/db.tenderscout collector/tenderscout.db

failed=0
for adapter in ppra_epms kppra_active_tenders epads ajk_ppra gb_ppra pakrail pia sindh_sppra punjab_eproc ptcl ndma pof world_bank; do
  echo "===== $adapter ====="
  if python collector/main.py --adapter "$adapter" --enrich-details --enrich-limit 25 --prune-expired 2>&1 | tee "collector/logs/collect-$adapter-local.log"; then
    :
  else
    echo "collect failed for $adapter"
    failed=1
  fi
done

echo "===== backfill taxonomy ====="
python collector/main.py --backfill-taxonomy || true
echo "===== prune ====="
python collector/main.py --prune-only || true
echo "===== documents ====="
python collector/main.py --documents --docs-limit 100 || true
echo "SOURCE_FAILURES=$failed"
echo "ALL_DONE"
