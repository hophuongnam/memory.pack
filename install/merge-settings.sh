#!/bin/bash
# Standalone filter, sharing exactly the same merge rules as install.sh.
exec python3 "$(dirname "$0")/manage.py" "$@"
