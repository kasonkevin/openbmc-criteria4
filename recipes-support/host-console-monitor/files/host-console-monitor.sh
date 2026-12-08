#!/bin/bash
LOG_FILE="/var/log/host-console.log"
PATTERN="Kernel panic"
LINES_BEFORE=2
LINES_AFTER=3

touch "$LOG_FILE"

BUFFER=()
ACTIVE_MATCH=""
AFTER_COUNT=0
MATCHED_CONTEXT=()

echo "🚀 開始監控 $LOG_FILE ..."
tail -n 0 -F "$LOG_FILE" | while read -r line; do
    [ -z "$line" ] && continue
    if [ "$ACTIVE_MATCH" = "true" ]; then
        MATCHED_CONTEXT+=("$line")
        ((AFTER_COUNT--))
            if [ "$AFTER_COUNT" -eq 0 ]; then
            CONTEXT_STR=$(printf '%s\\n' "${MATCHED_CONTEXT[@]}")
            CONTEXT_PLAIN=$(printf '%s\n' "${MATCHED_CONTEXT[@]}")

            busctl call xyz.openbmc_project.Logging /xyz/openbmc_project/logging \
                xyz.openbmc_project.Logging.Create Create "ssa{ss}" \
                "HOST_PATTERN_MATCH|Rule=$PATTERN|Context=$CONTEXT_STR" \
                "xyz.openbmc_project.Logging.Entry.Level.Warning" \
                0 > /dev/null 2>&1

            if [ -f /sys/class/thermal/thermal_zone0/temp ]; then
                RAW_TEMP=$(cat /sys/class/thermal/thermal_zone0/temp)
                CPU_TEMP=$(awk "BEGIN {printf \"%.1f C\", $RAW_TEMP/1000}")
            else
                CPU_TEMP="45.5 C (Simulated)"
            fi

            SOS_FILE="/tmp/SOS_Report_$(date +%s).txt"

            cat << EOT > "$SOS_FILE"
==================================================
OpenBMC SOS Diagnostic Report
==================================================
Timestamp: $(TZ='CST-8' date '+%Y-%m-%d %H:%M:%S')
Triggered Pattern: $PATTERN
Current CPU Temp: $CPU_TEMP

[ Context Logs (Before & After) ]
$CONTEXT_PLAIN

[ Recent BMC System Logs ]
$(journalctl -n 5 --no-pager)
==================================================
EOT

            WEBHOOK_URL="https://discord.com/api/webhooks/1579882220745924763/KFJ6znMpi0JRLWpPD-0cXDMR-aLAQ_GPTBM7CXdfgvmCrYZFRWCo-2kRWSg2R5DS9RL0"

            ALERT_MSG="🚨 **OpenBMC Alert** 🚨\n發生致命錯誤: **$PATTERN**\n📁 **SOS 診斷包已自動生成並附加於下方！**"
            curl -s -H "Content-Type: application/json" \
                 -d "{\"content\": \"$ALERT_MSG\"}" \
                 "$WEBHOOK_URL"

            curl -s -F "file=@$SOS_FILE" "$WEBHOOK_URL"

            echo "🚨 已發送 Discord 告警與 SOS 診斷包！"

            ACTIVE_MATCH=""
            MATCHED_CONTEXT=()
        fi
    else
        if echo "$line" | grep -qiE "$PATTERN"; then
            ACTIVE_MATCH="true"
            MATCHED_CONTEXT=("${BUFFER[@]}" "$line")
            AFTER_COUNT=$LINES_AFTER
        else
            BUFFER+=("$line")
            if [ "${#BUFFER[@]}" -gt "$LINES_BEFORE" ]; then
                BUFFER=("${BUFFER[@]:1}")
            fi
        fi
    fi
done
