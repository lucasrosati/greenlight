#!/usr/bin/env bash
# tests/contracts/check-schemas.sh — structural check of the versioned contracts in schemas/v<N>/.
#
# Needs only bash and jq. It is NOT a JSON Schema validator (that arrives with the core in P1,
# ADR-0002); it checks what can go wrong without one:
#   - every schema parses, declares draft 2020-12 and an $id that matches its path;
#   - every $ref resolves to an existing definition;
#   - the public contracts of each version exist (REQUIRED_CONTRACTS), each with an example, and
#     every schema has an example (no orphan on either side);
#   - every public schema takes schema_version from common.schema.json, which pins the version;
#   - every example parses, has each required top-level field, no field outside "properties",
#     the right schema_version, and no credential-like key anywhere.
# Usage: bash tests/contracts/check-schemas.sh
# shellcheck disable=SC2016  # single-quoted strings are jq programs, expanded by jq
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
BASE_ID="https://github.com/lucasrosati/greenlight/schemas"
REQUIRED_CONTRACTS="common project event checkpoint"   # a contract can only leave with a new version
pass=0; fail=0
ok()  { echo "ok   - $1"; pass=$((pass + 1)); }
nok() { echo "FAIL - $1"; fail=$((fail + 1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else nok "$d"; fi; }

found=0
for vdir in "$ROOT"/schemas/v*/; do
  [[ -d "$vdir" ]] || continue
  found=1
  v="$(basename "$vdir")"; n="${v#v}"
  [[ "$n" =~ ^[0-9]+$ ]] || { nok "$v: directory name is v<integer>"; continue; }
  echo "# schemas/$v"
  for c in $REQUIRED_CONTRACTS; do
    check "$v/$c.schema.json exists" test -f "$vdir$c.schema.json"
    [[ "$c" == common ]] || check "$v/examples/$c.example.json exists" test -f "$vdir/examples/$c.example.json"
  done
  for s in "$vdir"*.schema.json; do
    f="$(basename "$s")"
    check "$v/$f parses" jq -e . "$s"
    check "$v/$f is draft 2020-12" jq -e '."$schema" == "https://json-schema.org/draft/2020-12/schema"' "$s"
    check "$v/$f \$id matches its path" jq -e --arg id "$BASE_ID/$v/$f" '."$id" == $id' "$s"
    # every $ref: "#/$defs/x" in this file, or "<file>#/$defs/x" in a sibling file
    refs_ok=1; nrefs=0
    if ! refs="$(jq -r '.. | objects | select(has("$ref")) | ."$ref" | tostring | @json' "$s" 2>/dev/null)" \
       || ! nrefs="$(jq '[.. | objects | select(has("$ref"))] | length' "$s" 2>/dev/null)"; then
      nok "$v/$f: could not extract \$ref"; refs_ok=0; refs=""; nrefs=0
    fi
    [[ "$nrefs" -gt 0 ]] || refs=""
    while IFS= read -r r; do
      [[ "$nrefs" -gt 0 ]] || continue   # no "$ref" key at all in this file
      r="${r#\"}"; r="${r%\"}"           # one JSON-quoted ref per line, so an empty "$ref" is never a lost line
      if [[ ! "$r" =~ ^([a-z]+\.schema\.json)?#/\$defs/[A-Za-z0-9_]+$ ]]; then
        nok "$v/$f: malformed \$ref '$r'"; refs_ok=0; continue
      fi
      file="${r%%#*}"; ptr="${r#*#/\$defs/}"
      target="$s"; [[ -n "$file" ]] && target="$vdir$file"
      if [[ ! -f "$target" ]] || ! jq -e --arg k "$ptr" '."$defs" | has($k)' "$target" >/dev/null 2>&1; then
        nok "$v/$f: \$ref $r does not resolve"; refs_ok=0
      fi
    done <<<"$refs"
    [[ $refs_ok -eq 1 ]] && ok "$v/$f: every \$ref resolves"
    if [[ "$f" != "common.schema.json" ]]; then
      check "$v/$f requires schema_version" jq -e '.required | index("schema_version")' "$s"
      check "$v/$f takes schema_version from common" jq -e '.properties.schema_version == {"$ref": "common.schema.json#/$defs/schema_version"}' "$s"
      check "$v/$f has an example" test -f "$vdir/examples/${f%.schema.json}.example.json"
    fi
  done
  check "$v/common.schema.json pins schema_version to $n" jq -e --argjson n "$n" '."$defs".schema_version.const == $n' "$vdir/common.schema.json"

  for e in "$vdir"examples/*.example.json; do
    [[ -f "$e" ]] || continue
    name="$(basename "$e" .example.json)"; s="$vdir$name.schema.json"
    if [[ ! -f "$s" ]]; then nok "$v/examples/$name: no matching schema"; continue; fi
    check "$v/examples/$name parses" jq -e . "$e"
    check "$v/examples/$name has every required field" \
      jq -e --slurpfile s "$s" '. as $d | $s[0].required | all(. as $k | $d | has($k))' "$e"
    check "$v/examples/$name has no field outside properties" \
      jq -e --slurpfile s "$s" '. as $d | ($s[0].properties | keys) as $p | $d | keys | all(. as $k | $p | index($k))' "$e"
    check "$v/examples/$name schema_version is $n" jq -e --argjson n "$n" '.schema_version == $n' "$e"
    check "$v/examples/$name carries no credential-like key" \
      jq -e '[.. | objects | keys[] | ascii_downcase | select(test("^(token|secret|password|api_?key|authorization|private_key)$"))] | length == 0' "$e"
  done
done
[[ $found -eq 1 ]] || nok "no schemas/v<N>/ directory found"

echo "contracts: $pass passed, $fail failed (structural check; full validation arrives with the core in P1)"
[[ $fail -eq 0 ]]
