#!/bin/sh
set -eu

for migration in /migrations/[0-9][0-9][0-9]_*.sql; do
  [ -f "$migration" ] || continue
  version="$(basename "$migration" | cut -d_ -f1 | sed 's/^0*//')"
  [ -n "$version" ] || version=0

  applied="$(psql --tuples-only --no-align --command \
    "SELECT CASE WHEN to_regclass('public.schema_versions') IS NULL THEN 0 ELSE COALESCE((SELECT 1 FROM schema_versions WHERE version = ${version}), 0) END")"

  if [ "$applied" = "1" ]; then
    echo "Migration $(basename "$migration") already applied"
  else
    echo "Applying migration $(basename "$migration")"
    psql --set ON_ERROR_STOP=1 --file "$migration"
  fi
done

