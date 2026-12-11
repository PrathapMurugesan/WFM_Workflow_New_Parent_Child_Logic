#!/usr/bin/env bash
# Push several RO lists one after the other, with a prod storage check before each RO.
#   bash run_ros.sh surveys/lucknow_27.txt surveys/hyderabad_21.txt ...
# Before each list: RDS status must be available / storage-optimization / backing-up (writes OK) and free space must be at least
# (surveys x GB_PER_SURVEY + SPARE_GB). If not, it waits for storage autoscaling (WAIT_TRIES x 10 min), then stops
# BEFORE pushing that RO (nothing half done).
# Output per list: reports/<list name>_push/ (results.csv, tables.csv), log /root/<list name>_push.log
set -u
cd "$(dirname "$0")"
PY=../.venv/bin/python; WITH_ENV=../logs/manual/with_env.py; PROD_ENV=/root/dhms-db-export-dic-prod/.env
DB_ID=${DB_ID:-nhai-dhms-prod-new-db}; GB_PER_SURVEY=${GB_PER_SURVEY:-0.5}; SPARE_GB=${SPARE_GB:-20}

free_gb() {
  aws cloudwatch get-metric-statistics --namespace AWS/RDS --metric-name FreeStorageSpace \
    --dimensions Name=DBInstanceIdentifier,Value=$DB_ID \
    --start-time "$(date -u -d '-15 min' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" --period 300 --statistics Minimum \
    --query "sort_by(Datapoints,&Timestamp)[-1].Minimum" --output text | awk '{printf "%d", $1/1e9}'
}
gate() {  # $1 = GB needed
  local s g
  s=$(aws rds describe-db-instances --db-instance-identifier $DB_ID \
      --query "DBInstances[0].[DBInstanceStatus,AllocatedStorage,MaxAllocatedStorage]" --output text)
  g=$(free_gb)
  echo "=== $(date -u '+%F %H:%M UTC')  status/allocGB/maxGB: $s   free: ${g:-?} GB   need: $1 GB"
  case "$s" in available*|storage-optimization*|backing-up*) ;; *) echo "STOP: status not available"; return 1;; esac
  [ -n "$g" ] && [ "$g" -ge "$1" ] || { echo "STOP: not enough free space"; return 1; }
}

for list in "$@"; do
  name=$(basename "$list" .txt); name=${name%_*}            # surveys/lucknow_27.txt -> lucknow
  n=$(grep -cvE '^\s*(#|$)' "$list")
  need=$(awk -v n=$n -v p=$GB_PER_SURVEY -v s=$SPARE_GB 'BEGIN{printf "%d", n*p+s+0.999}')
  echo; echo "##### $name: $n surveys ($list)"
  # not enough room: wait for RDS storage autoscaling (WAIT_TRIES x 10 min, default 9 = 90 min), then give up
  tries=0
  until gate "$need"; do
    tries=$((tries + 1))
    [ "$tries" -le "${WAIT_TRIES:-9}" ] || { echo "##### stopped before $name - remaining lists not pushed"; exit 1; }
    echo "    waiting 10 min for storage (try $tries/${WAIT_TRIES:-9}) ..."; sleep 600
  done
  $PY $WITH_ENV $PROD_ENV $PY batch_push.py --surveys "$list" --prefix-ids --fit-text image_name --copy --apply \
      --out "reports/${name}_push" 2>&1 | tee "/root/${name}_push.log"
  $PY - "reports/${name}_push/results.csv" <<'EOF'
import csv, sys, collections
r = list(csv.DictReader(open(sys.argv[1], newline="")))
print("##### result", sys.argv[1], len(r), "surveys", dict(collections.Counter(x["status"] + " " + x["verified"] for x in r)))
EOF
done
gate 0; echo "##### all lists done"
