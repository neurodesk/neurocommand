#!/bin/bash
# List custom CVMFS tags older than DAYS days; --delete also removes them.

# --- Configuration ---
REPO="neurodesk.ardc.edu.au"
DAYS=30
# ---------------------

usage() {
    echo "Usage: $0 [--delete]"
    echo "  Lists custom tags in $REPO older than $DAYS days."
    echo "  --delete   Remove the listed tags. Without it, nothing is changed."
}

DELETE=false
for arg in "$@"; do
    case "$arg" in
        --delete) DELETE=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

# Calculate the epoch time for the cutoff
CUTOFF_EPOCH=$(date -d "${DAYS} days ago" +%s) || exit 1

echo "Scanning for custom tags in $REPO older than $DAYS days..."
echo "--------------------------------------------------------"

# Process the machine-readable tag list (-x)
# Format (CVMFS >= 2.10): Name Hash Timestamp Revision Description
# Format (CVMFS < 2.10):  Name Hash Channel Timestamp Revision Description
TAGS=$(sudo cvmfs_server tag -l -x "$REPO") || exit 1

STATUS=0
while read -r line; do
    # Extract the tag name (1st column)
    TAG_NAME=$(echo "$line" | awk '{print $1}')

    # Safely skip headers, empty lines, CVMFS's own trunk tags, and its
    # auto-generated generic tags (handled by CVMFS_AUTO_TAG_TIMESPAN)
    case "$TAG_NAME" in
        ""|Name|trunk|trunk-previous|generic-*) continue ;;
    esac

    # Extract the timestamp, accounting for different CVMFS version output formats
    COL3=$(echo "$line" | awk '{print $3}')
    if [[ "$COL3" =~ ^[0-9]{9,}$ ]]; then
        TAG_TIME=$COL3
    else
        TAG_TIME=$(echo "$line" | awk '{print $4}')
    fi

    # If we successfully parsed a timestamp, compare it against our cutoff
    if [[ "$TAG_TIME" =~ ^[0-9]+$ ]] && [ "$TAG_TIME" -lt "$CUTOFF_EPOCH" ]; then
        READABLE_DATE=$(date -d @"$TAG_TIME" "+%Y-%m-%d %H:%M:%S")
        echo "[MATCH] Tag '$TAG_NAME' from $READABLE_DATE is older than $DAYS days."

        if [ "$DELETE" = true ]; then
            # -f skips the confirmation prompt, which would otherwise read its
            # answer from the tag list; --delete is the confirmation.
            sudo cvmfs_server tag -f -r "$TAG_NAME" "$REPO" < /dev/null || STATUS=1
        fi
    fi
done <<< "$TAGS"

echo "--------------------------------------------------------"
if [ "$DELETE" = true ]; then
    echo "Done."
else
    echo "Done. This was a dry run; pass --delete to remove the tags listed above."
fi
exit "$STATUS"
