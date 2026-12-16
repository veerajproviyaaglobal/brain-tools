#!/bin/sh
# brain-setup: thin wrapper. Dry run by default; add --apply to write. See brain-setup.py --help.
exec python3 "$(dirname "$0")/brain-setup.py" "$@"
