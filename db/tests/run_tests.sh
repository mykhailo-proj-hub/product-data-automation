#!/bin/sh
set -eu

for test_file in /tests/[0-9][0-9][0-9]_*.sql; do
  [ -f "$test_file" ] || continue
  echo "Running $(basename "$test_file")"
  psql --set ON_ERROR_STOP=1 --file "$test_file"
done
