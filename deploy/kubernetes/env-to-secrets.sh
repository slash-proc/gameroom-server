#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 077

usage() {
  cat <<'HELP'
Usage: env-to-secrets.sh --output FILE [--namespace NAME] ENV_FILE...

Writes Gameroom Kubernetes Secrets from literal .env assignments.
Later files override earlier files. Namespace defaults to gameroom.
HELP
}

namespace=gameroom
output=
inputs=()
while (($#)); do
  case "$1" in
    --output|-o|--namespace|-n)
      option=$1
      (($# >= 2)) || { printf 'Missing value for %s\n' "$option" >&2; exit 2; }
      if [[ "$option" == --output || "$option" == -o ]]; then output=$2; else namespace=$2; fi
      shift 2
      ;;
    --help|-h) usage; exit 0 ;;
    --) shift; inputs+=("$@"); break ;;
    -*) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
    *) inputs+=("$1"); shift ;;
  esac
done

[[ -n "$output" && "$output" != - && ${#inputs[@]} -gt 0 ]] || { usage >&2; exit 2; }
[[ ${#namespace} -le 63 && "$namespace" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || {
  printf 'Invalid Kubernetes namespace\n' >&2; exit 2;
}
[[ ! -L "$output" ]] || { printf 'Output must not be a symlink\n' >&2; exit 2; }
[[ ! -e "$output" || -f "$output" ]] || { printf 'Output must be a regular file\n' >&2; exit 2; }
for ((index=0; index<${#inputs[@]}; index++)); do
  input=${inputs[index]}
  [[ -f "$input" && -r "$input" ]] || { printf 'Input is not a readable file: %s\n' "$input" >&2; exit 2; }
  [[ ! "$output" -ef "$input" ]] || { printf 'Output must differ from input files\n' >&2; exit 2; }
  [[ "$input" == /* ]] || inputs[index]="./$input"
done
directory=$(dirname -- "$output")
[[ -d "$directory" ]] || { printf 'Output directory does not exist: %s\n' "$directory" >&2; exit 2; }
temporary=$(mktemp "$directory/.gameroom-secrets.XXXXXX")
trap 'rm -f -- "$temporary"' EXIT

awk -v kube_namespace="$namespace" '
function error(message) {
  printf "env-to-secrets: %s:%d: %s\n", FILENAME, FNR, message > "/dev/stderr"
  failed = 1
  exit 1
}
function trim(value) {
  sub(/^[ \t]+/, "", value)
  sub(/[ \t]+$/, "", value)
  return value
}
function parse_value(raw, quote, result, offset, char, next_char, tail) {
  raw = trim(raw)
  quote = substr(raw, 1, 1)
  if (quote == "\042" || quote == "\047") {
    result = ""
    for (offset = 2; offset <= length(raw); offset++) {
      char = substr(raw, offset, 1)
      if (char == quote) {
        tail = trim(substr(raw, offset + 1))
        if (tail != "" && substr(tail, 1, 1) != "#") error("Unexpected text after quoted value")
        return result
      }
      if (quote == "\042" && char == "\\") {
        next_char = substr(raw, ++offset, 1)
        if (next_char == "\042" || next_char == "\\") char = next_char
        else if (next_char == "n") char = "\n"
        else if (next_char == "r") char = "\r"
        else if (next_char == "t") char = "\t"
        else error("Unsupported escape in quoted value")
      }
      result = result char
    }
    error("Unterminated quoted value")
  }
  sub(/[ \t]+#.*/, "", raw)
  if (substr(raw, 1, 1) == "#") return ""
  return trim(raw)
}
function yaml_string(value, result, offset, char) {
  result = "\042"
  for (offset = 1; offset <= length(value); offset++) {
    char = substr(value, offset, 1)
    if (char == "\\") result = result "\\\\"
    else if (char == "\042") result = result "\\\042"
    else if (char == "\n") result = result "\\n"
    else if (char == "\r") result = result "\\r"
    else if (char == "\t") result = result "\\t"
    else if (char ~ /[[:cntrl:]]/) error("Control character in value")
    else result = result char
  }
  return result "\042"
}
function header(name) {
  print "apiVersion: v1\nkind: Secret\nmetadata:"
  print "  name: " name "\n  namespace: " kube_namespace "\ntype: Opaque\nstringData:"
}
{
  line = $0
  sub(/\r$/, "", line)
  line = trim(line)
  if (line == "" || substr(line, 1, 1) == "#") next
  sub(/^export[ \t]+/, "", line)
  if (line !~ /^[A-Za-z_][A-Za-z0-9_]*[ \t]*=/) error("Expected KEY=VALUE assignment")
  equals = index(line, "=")
  key = trim(substr(line, 1, equals - 1))
  if (key == "ADMIN_TOKEN" || key == "BOT_CONTROL_TOKEN" || key == "DISCORD_APPLICATION_ID" || key == "DISCORD_PUBLIC_KEY" || key == "DISCORD_BOT_TOKEN" || key == "DISCORD_GUILD_ID" || key == "DISCORD_GUILD_IDS") {
    values[key] = parse_value(substr(line, equals + 1))
  }
}
END {
  if (failed) exit 1
  if (values["ADMIN_TOKEN"] == "") error("ADMIN_TOKEN is required; include data/control/bootstrap.env")
  application = values["DISCORD_APPLICATION_ID"]
  public_key = values["DISCORD_PUBLIC_KEY"]
  if ((application == "") != (public_key == "")) error("Discord application ID and public key must both be supplied")
  if (application != "" && (application !~ /^[0-9]+$/ || length(public_key) != 64 || public_key !~ /^[A-Fa-f0-9]+$/)) {
    error("Invalid Discord application ID or public key")
  }
  guild_ids = values["DISCORD_GUILD_IDS"]
  guild_id = values["DISCORD_GUILD_ID"]
  if (guild_ids != "" || guild_id != "") {
    if (application == "") error("Discord enrollment requires an application ID and public key")
    count = split(guild_ids != "" ? guild_ids : guild_id, guilds, ",")
    if (guild_ids == "" && count != 1) error("DISCORD_GUILD_ID must be one Discord server ID")
    for (guild_index = 1; guild_index <= count; guild_index++) {
      id = trim(guilds[guild_index])
      if (id !~ /^[0-9]+$/ || length(id) > 32) error("Discord enrollment requires valid Discord server IDs")
    }
  }
  header("gameroom-server-secrets")
  print "  ADMIN_TOKEN: " yaml_string(values["ADMIN_TOKEN"])
  if (values["BOT_CONTROL_TOKEN"] != "") print "  BOT_CONTROL_TOKEN: " yaml_string(values["BOT_CONTROL_TOKEN"])
  if (application != "") {
    print "---"
    header("gameroom-discord")
    print "  DISCORD_APPLICATION_ID: " yaml_string(application)
    print "  DISCORD_PUBLIC_KEY: " yaml_string(public_key)
    if (values["DISCORD_BOT_TOKEN"] != "") print "  DISCORD_BOT_TOKEN: " yaml_string(values["DISCORD_BOT_TOKEN"])
    if (guild_ids != "") print "  DISCORD_GUILD_IDS: " yaml_string(guild_ids)
    else if (guild_id != "") print "  DISCORD_GUILD_ID: " yaml_string(guild_id)
  }
}
' "${inputs[@]}" > "$temporary"

chmod 600 "$temporary"
mv -f -- "$temporary" "$output"
printf 'Wrote %s\n' "$output"
