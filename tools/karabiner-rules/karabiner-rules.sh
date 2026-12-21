# Usage:
#   karabiner-rules apply <rules.json>   install the Nix-declared rules
#   karabiner-rules list                 number every rule, nix or local
#   karabiner-rules show <n>             print rule <n> as JSON
#   karabiner-rules to-nix <n>           print rule <n> as a Nix expression
#
# Rules are told apart by description. Those Nix declares are "nix"; anything
# else in the selected profile was added from the GUI or by hand and is
# "local". apply drops every rule whose description Nix declares now or
# declared at the previous apply, then appends the Nix rules after the local
# ones. Karabiner takes the first manipulator that matches, so a local rule
# overrides a Nix one while it is being tried out, and porting it to Nix under
# the same description replaces the local copy on the next switch.

target=${KARABINER_JSON:-$HOME/.config/karabiner/karabiner.json}
state=${XDG_STATE_HOME:-$HOME/.local/state}/karabiner-rules/managed.json

selected_rules='.profiles[] | select(.selected) | .complex_modifications.rules // []'

managed() {
  if [ -f "$state" ]; then cat "$state"; else echo '[]'; fi
}

rule() {
  jq --argjson n "$1" "[$selected_rules][0][\$n - 1] // error(\"no rule \\(\$n)\")" "$target"
}

case ${1:-} in
  apply)
    rules=$2
    if [ ! -f "$target" ]; then
      echo "karabiner-rules: $target does not exist; start Karabiner-Elements once and switch again" >&2
      exit 0
    fi
    tmp=$(mktemp "$target.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    jq --slurpfile new "$rules" --argjson prev "$(managed)" '
      ($new[0]) as $new
      | ([$new[].description] + $prev) as $drop
      | .profiles |= map(
          if .selected then
            .complex_modifications.rules =
              [(.complex_modifications.rules // [])[]
                | select(.description as $d | $drop | index($d) | not)]
              + $new
          else . end)
    ' "$target" > "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$target"
    mkdir -p "$(dirname "$state")"
    jq '[.[].description]' "$rules" > "$state"
    ;;
  list)
    jq -r --argjson managed "$(managed)" "
      [$selected_rules] | first | to_entries[]
      | \"\(.key + 1)\t\(if (.value.description as \$d | \$managed | index(\$d)) then \"nix\" else \"local\" end)\t\(.value.description)\"
    " "$target"
    ;;
  show)
    rule "$2"
    ;;
  to-nix)
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    rule "$2" > "$tmp"
    nix-instantiate --eval --strict --expr "builtins.fromJSON (builtins.readFile $tmp)" | nixfmt -
    ;;
  *)
    sed -n '2,6s/^# //p' "$0" >&2
    exit 2
    ;;
esac
