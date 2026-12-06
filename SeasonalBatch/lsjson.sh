#!/usr/bin/env bash
set -euo pipefail

command -v rclone >/dev/null 2>&1 || { echo "ERROR: rclone not installed" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq not installed" >&2; exit 1; }

TAX_YEAR="${1:-2025}"
OUT_JSON="inventory_${TAX_YEAR}.json"
OUT_CSV="inventory_${TAX_YEAR}.csv"

# Scan ALL files inside /*/${TAX_YEAR}/** (plus root client files /*/*) without hiding
# preparer subfolders or workpapers so we can audit real-world naming & depth patterns.
rclone lsjson "Company:" \
  --recursive \
  --files-only \
  --no-mimetype \
  --fast-list \
  --ignore-case \
  --filter '- **/.*/**' \
  --filter '- **/.*' \
  --filter '- **/~$*' \
  --filter '- **/thumbs.db' \
  --filter '- **/desktop.ini' \
  --filter "+ /*/${TAX_YEAR}/**" \
  --filter '+ /*/*' \
  --filter '- **' \
  | tee "$OUT_JSON" \
  | jq -r '
      ["ClientFolder","InTaxYear","Subfolder","Name","Ext","Size","ModTime","Path","ID"],
      (.[] |
        (.Path // "") as $p |
        ($p | split("/")) as $parts |
        ($parts[0] // "") as $client |
        (if ($parts | length) > 2 then $parts[1] else "[Root]" end) as $in_year |
        (if ($parts | length) > 3 then ($parts[2:-1] | join("/")) else "" end) as $sub |
        ((.Name // "") | capture("\\.(?<ext>[^.]+)$")? | .ext // "" | ascii_downcase) as $ext |
        [
          $client,
          $in_year,
          $sub,
          (.Name // ""),
          $ext,
          (.Size // 0),
          (.ModTime // ""),
          $p,
          (.ID // "")
        ]
      )
      | @csv
    ' > "$OUT_CSV"

ROW_COUNT=$(python3 -c "import csv, sys; print(sum(1 for _ in csv.reader(open(sys.argv[1]))) - 1)" "$OUT_CSV")
echo "Wrote ${ROW_COUNT} rows to ${OUT_CSV} (raw JSON: ${OUT_JSON})"