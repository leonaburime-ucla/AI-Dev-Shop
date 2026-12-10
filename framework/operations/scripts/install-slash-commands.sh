#!/usr/bin/env bash
# AI Dev Shop slash-command installer — opt-in and collision-checked.
#
# Slash commands are NOT installed automatically. The agent must ASK the user
# first, then run this. Before installing anything it classifies every command
# against what already exists so it never silently clobbers a command the host
# already has (e.g. an existing /code-review):
#
#   NEW       no command of that name in the target dir            -> safe to install
#   IDENTICAL same name, byte-identical content                    -> already installed, skip
#   CONFLICT  same name, DIFFERENT content                         -> would override; needs a decision
#   UNSAFE    target is a symlink / dir / non-regular file         -> never touched
#   CLASH     source name is a Claude Code built-in command/skill  -> NEVER installed: a project
#             command shadows the built-in. --overwrite and --only cannot override it.
# Plus a user-level note: a same-named command in ~/.claude/commands is compared
# and flagged user-dup (same), USER-SHADOW (different), or USER-UNSAFE (symlink/
# non-regular). NEW installs are atomic create-if-absent (no clobber under races);
# conflict overwrites back up the original to a UNIQUE mktemp file first.
#
# CLASH guard: names come from framework/slash-commands/claude-code-builtins.txt
# (one per line, `#` comments). A missing or empty list fails closed (exit 2).
# --install still does all the safe work, then exits 1 if any selected source CLASHed.
#
# Pruning: commands ADS installed earlier that no longer exist in source. Candidates
# are manifest names with no source file plus the old names in
# framework/slash-commands/retired-commands.txt (`<old> <new>`; covers installs that
# predate the manifest). A name that still exists in source is never pruned.
#   STALE          content provably ADS-owned: sha256 = manifest hash, or git blob = a
#                  historical toolkit version of framework/slash-commands/<name>.md or
#                  .claude/commands/<name>.md -> --install removes it (reproducible; no backup)
#   STALE-MODIFIED anything else -> kept. Removed only by --install --overwrite --only <name>
#                  (named explicitly), after a unique *.ads-bak.* backup.
#   UNSAFE         symlink / dir / non-regular target -> never touched
# An absent target needs nothing (its manifest entry is dropped). --only scopes pruning
# too, and accepts retired/manifest names: --only plan prunes just /plan.
#
# Ownership manifest: --install writes <target>/.ads-installed-commands atomically
# (`<name> <sha256>` per line) for every source command now byte-identical in the
# target, keeping older entries whose file still exists. Claude Code loads only *.md
# from .claude/commands, so the dotfile is inert. A symlinked/non-regular manifest is
# never read or written (--install then exits 1).
#
# This is Claude Code-specific: only Claude Code reads <host>/.claude/commands/.
# Host resolution is name-agnostic and identical to ads-initialization.sh:
# --host-dir > $ADS_HOST_DIR > $CLAUDE_PROJECT_DIR > git toplevel > toolkit root.
#
# Usage:
#   install-slash-commands.sh --check                      # report only (no writes)
#   install-slash-commands.sh --install                    # install NEW, prune STALE; skip CONFLICT/project
#   install-slash-commands.sh --install --overwrite        # also replace CONFLICTs (unique backups)
#   install-slash-commands.sh --install --include-project  # also install gstack-* commands
#   install-slash-commands.sh --install --overwrite --only code-inspection  # exact scope (repeatable)
#   install-slash-commands.sh --install --overwrite --only plan  # remove a STALE-MODIFIED /plan (backup)
#   install-slash-commands.sh --host-dir /path/to/host ... # explicit host root
#
# Default action with no flags is --check (safe). Exit: 0 ok; 1 a write failed, or
# --install refused a CLASH; 2 bad usage or failed precondition (e.g. missing list).

set -uo pipefail

mode="check"
overwrite=false
include_project=false
host_override=""
only_names=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --check)           mode="check"; shift ;;
    --install)         mode="install"; shift ;;
    --overwrite)       overwrite=true; shift ;;
    --include-project) include_project=true; shift ;;
    --only)
      if [ "$#" -lt 2 ]; then echo "install-slash-commands: --only requires a command name" >&2; exit 2; fi
      n="${2#/}"; n="${n%.md}"
      if [ -z "$n" ]; then echo "install-slash-commands: --only name is empty" >&2; exit 2; fi
      only_names+=("$n"); shift 2 ;;
    --host-dir)
      if [ "$#" -lt 2 ]; then echo "install-slash-commands: --host-dir requires a path" >&2; exit 2; fi
      host_override="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,57p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "install-slash-commands: unknown argument: $1" >&2; exit 2 ;;
  esac
done

# --- locate toolkit + resolve host root (name-agnostic) --------------------
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ads_root="$(cd "$script_dir/../../.." && pwd)"

resolve_host_dir() {
  if [ -n "$host_override" ]; then printf '%s' "$host_override"; return; fi
  if [ -n "${ADS_HOST_DIR:-}" ]; then printf '%s' "$ADS_HOST_DIR"; return; fi
  if [ -n "${CLAUDE_PROJECT_DIR:-}" ] && [ -d "${CLAUDE_PROJECT_DIR}" ]; then
    printf '%s' "$CLAUDE_PROJECT_DIR"; return
  fi
  local top
  top="$(git -C "$ads_root" rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$top" ] && [ -d "$top" ]; then printf '%s' "$top"; return; fi
  printf '%s' "$ads_root"
}
host_dir="$(resolve_host_dir)"
if [ ! -d "$host_dir" ] || [ -L "$host_dir" ]; then
  echo "install-slash-commands: resolved host dir is missing or a symlink: $host_dir (use --host-dir / \$ADS_HOST_DIR)" >&2
  exit 2
fi
host_dir="$(cd "$host_dir" && pwd -P)"

# Reject control characters in either operating path (keeps paths and any emitted
# diagnostics well-formed; a control-bearing path on a single-user box is
# self-inflicted, but we still refuse rather than act on a malformed path).
for p in "$host_dir" "$ads_root"; do
  if printf '%s' "$p" | LC_ALL=C grep -q '[[:cntrl:]]'; then
    echo "install-slash-commands: path contains control characters; refusing: $p" >&2
    exit 2
  fi
done

src_dir="$ads_root/framework/slash-commands"
dst_dir="$host_dir/.claude/commands"
manifest="$dst_dir/.ads-installed-commands"
builtins_file="$src_dir/claude-code-builtins.txt"
retired_file="$src_dir/retired-commands.txt"
if [ -n "${HOME:-}" ]; then user_dir="$HOME/.claude/commands"; else user_dir=""; fi

# Refuse to write through a symlinked or non-directory .claude / commands path.
# Rejecting an existing non-directory component up front keeps --check accurate
# (it would otherwise report child targets as NEW, then fail later at mkdir -p).
for d in "$host_dir/.claude" "$dst_dir"; do
  if [ -L "$d" ]; then
    echo "install-slash-commands: refusing to use symlinked directory: $d" >&2
    exit 2
  fi
  if [ -e "$d" ] && [ ! -d "$d" ]; then
    echo "install-slash-commands: refusing — path component exists and is not a directory: $d" >&2
    exit 2
  fi
done

if [ ! -d "$src_dir" ]; then
  echo "install-slash-commands: source missing: $src_dir" >&2
  exit 1
fi

is_project_cmd() { case "$1" in gstack-*) return 0 ;; *) return 1 ;; esac; }

# Exact membership: every element compared whole (no delimiter-joined strings).
# Callers pass arrays as ${a[@]+"${a[@]}"} so an empty array is safe under set -u
# on bash 3.2.
in_array() {  # args: needle elem... -> 0 if some elem equals needle
  local needle="$1" x; shift
  for x in "$@"; do [ "$x" = "$needle" ] && return 0; done
  return 1
}
# A prune candidate name becomes a path ($dst_dir/<name>.md), so names read from
# the retired list or the manifest must be a single plain path component.
valid_name() {
  case "$1" in ''|[![:alnum:]]*|*[![:alnum:]._-]*) return 1 ;; esac
  return 0
}
valid_hash() {
  [ "${#1}" -eq 64 ] || return 1
  case "$1" in *[!0-9a-f]*) return 1 ;; esac
  return 0
}
# Normalised list lines: strip `#` comments, drop blanks, print "<f1> <f2>".
read_list() { LC_ALL=C awk '{ sub(/#.*/, ""); if (NF >= 1) print $1, $2 }' "$1"; }

# --- sha256 tool (fail closed: the manifest cannot be written or trusted without it)
if command -v shasum >/dev/null 2>&1; then sha_tool="shasum"
elif command -v sha256sum >/dev/null 2>&1; then sha_tool="sha256sum"
else
  echo "install-slash-commands: need shasum or sha256sum to verify install ownership; refusing" >&2
  exit 2
fi
sha256_file() {  # args: file -> prints lowercase hex digest
  local h
  if [ "$sha_tool" = "shasum" ]; then h="$(shasum -a 256 < "$1" 2>/dev/null)" || return 1
  else h="$(sha256sum < "$1" 2>/dev/null)" || return 1; fi
  h="${h%% *}"
  valid_hash "$h" || return 1
  printf '%s' "$h"
}

# --- built-in names (CLASH guard; fail closed) ------------------------------
builtins=()
if [ ! -f "$builtins_file" ] || [ ! -r "$builtins_file" ]; then
  echo "install-slash-commands: built-in name list missing or unreadable: $builtins_file" >&2
  echo "  refusing to run without the CLASH guard (a project command can shadow a Claude Code built-in)." >&2
  exit 2
fi
while read -r b _rest; do
  [ -n "$b" ] && builtins+=("$b")
done < <(read_list "$builtins_file")
if [ "${#builtins[@]}" -eq 0 ]; then
  echo "install-slash-commands: built-in name list has no names: $builtins_file (refusing; fail closed)" >&2
  exit 2
fi
is_builtin() { in_array "$1" "${builtins[@]}"; }

# --- retired names (<old> <new>; fail closed like the built-in list) ---------
retired_old=(); retired_new=()
if [ ! -f "$retired_file" ] || [ ! -r "$retired_file" ]; then
  echo "install-slash-commands: retired-command list missing or unreadable: $retired_file (refusing; fail closed)" >&2
  exit 2
fi
while read -r o nw _rest; do
  [ -n "$o" ] || continue
  if ! valid_name "$o"; then
    echo "install-slash-commands: ignoring malformed retired-commands entry: $o" >&2; continue
  fi
  if [ -n "$nw" ] && ! valid_name "$nw"; then
    echo "install-slash-commands: ignoring malformed replacement name for /$o: $nw" >&2; nw=""
  fi
  retired_old+=("$o"); retired_new+=("$nw")
done < <(read_list "$retired_file")
retired_replacement() {  # args: name -> prints replacement name (may be empty)
  local i=0
  while [ "$i" -lt "${#retired_old[@]}" ]; do
    if [ "${retired_old[$i]}" = "$1" ]; then printf '%s' "${retired_new[$i]}"; return 0; fi
    i=$((i + 1))
  done
  return 1
}

# --- ownership manifest (read) ---------------------------------------------
man_names=(); man_hashes=(); manifest_state="absent"
if [ -L "$manifest" ] || { [ -e "$manifest" ] && [ ! -f "$manifest" ]; }; then
  manifest_state="UNSAFE"
  echo "install-slash-commands: manifest is a symlink/non-regular file; ignoring it: $manifest" >&2
elif [ -f "$manifest" ]; then
  manifest_state="present"
  while read -r mn mh _rest; do
    [ -n "$mn" ] || continue
    if ! valid_name "$mn" || ! valid_hash "$mh"; then
      echo "install-slash-commands: ignoring malformed manifest line: $mn" >&2; continue
    fi
    in_array "$mn" ${man_names[@]+"${man_names[@]}"} && continue
    man_names+=("$mn"); man_hashes+=("$mh")
  done < <(read_list "$manifest")
fi
manifest_hash() {  # args: name -> prints recorded sha256 (empty if none)
  local i=0
  while [ "$i" -lt "${#man_names[@]}" ]; do
    if [ "${man_names[$i]}" = "$1" ]; then printf '%s' "${man_hashes[$i]}"; return 0; fi
    i=$((i + 1))
  done
  return 1
}

# Git history is only an ownership oracle when the toolkit itself is in a repo.
ads_git=false
if command -v git >/dev/null 2>&1 && git -C "$ads_root" rev-parse --git-dir >/dev/null 2>&1; then
  ads_git=true
fi
git_history_has_blob() {  # args: name blob -> 0 if blob is any committed toolkit version
  [ "$ads_git" = true ] || return 1
  git --literal-pathspecs -C "$ads_root" log --all -m --format= --raw --no-abbrev -- \
      "framework/slash-commands/$1.md" ".claude/commands/$1.md" 2>/dev/null \
    | LC_ALL=C awk -v b="$2" '$1 ~ /^:/ && ($3 == b || $4 == b) { f = 1 } END { exit f ? 0 : 1 }'
}

# --- source + prune candidate sets -----------------------------------------
src_names=()
for f in "$src_dir"/*.md; do
  [ -e "$f" ] || continue
  b="$(basename "$f")"; [ "$b" = "README.md" ] && continue
  src_names+=("${b%.md}")
done
is_source() { in_array "$1" ${src_names[@]+"${src_names[@]}"}; }

prune_names=()
while read -r pn; do
  [ -n "$pn" ] && prune_names+=("$pn")
done < <(
  { [ "${#man_names[@]}" -gt 0 ] && printf '%s\n' "${man_names[@]}"
    [ "${#retired_old[@]}" -gt 0 ] && printf '%s\n' "${retired_old[@]}"; } | LC_ALL=C sort -u
)
# A name still shipped in source is never pruned.
kept=()
for pn in ${prune_names[@]+"${prune_names[@]}"}; do is_source "$pn" || kept+=("$pn"); done
prune_names=(${kept[@]+"${kept[@]}"})

# --only is an exact set; validate every requested name equals a real source
# basename or a prune candidate. An exact per-name loop (not a space-delimited
# membership string) avoids a value spanning two adjacent names — e.g.
# "code-inspection consensus" — passing validation while selecting nothing.
if [ "${#only_names[@]}" -gt 0 ]; then
  for n in "${only_names[@]}"; do
    if ! is_source "$n" && ! in_array "$n" ${prune_names[@]+"${prune_names[@]}"}; then
      echo "install-slash-commands: --only: no such command (not in source, retired list, or manifest): /$n" >&2; exit 2
    fi
  done
fi
selected() {
  [ "${#only_names[@]}" -eq 0 ] && return 0
  in_array "$1" "${only_names[@]}"
}

# classify a project-level target path
classify() {  # -> NEW|IDENTICAL|CONFLICT|UNSAFE  (args: src target)
  local s="$1" t="$2"
  if [ -L "$t" ] || { [ -e "$t" ] && [ ! -f "$t" ]; }; then echo "UNSAFE"; return; fi
  if [ ! -e "$t" ]; then echo "NEW"; return; fi
  if cmp -s "$s" "$t"; then echo "IDENTICAL"; else echo "CONFLICT"; fi
}

# classify a prune candidate's target; sets stale_status + stale_why
classify_stale() {  # -> ABSENT|UNSAFE|STALE|STALE-MODIFIED  (args: name)
  local n="$1" t="$dst_dir/$1.md" h mh blob
  stale_why=""
  if [ -L "$t" ] || { [ -e "$t" ] && [ ! -f "$t" ]; }; then
    stale_status="UNSAFE"; stale_why="symlink/non-regular — never touched"; return
  fi
  if [ ! -e "$t" ]; then stale_status="ABSENT"; return; fi
  h="$(sha256_file "$t")" || h=""
  mh="$(manifest_hash "$n")" || mh=""
  if [ -n "$h" ] && [ -n "$mh" ] && [ "$h" = "$mh" ]; then
    stale_status="STALE"; stale_why="ADS-owned (matches install manifest)"; return
  fi
  if [ "$ads_git" = true ] && [ -r "$t" ]; then
    blob="$(git -C "$ads_root" hash-object --stdin < "$t" 2>/dev/null)" || blob=""
    if [ -n "$blob" ] && git_history_has_blob "$n" "$blob"; then
      stale_status="STALE"; stale_why="ADS-owned (matches toolkit git history)"; return
    fi
  fi
  stale_status="STALE-MODIFIED"; stale_why="not provably ADS-owned (local edits?)"
}
stale_notes() {  # args: name -> prints the NOTES column for a prune row
  local n="$1" r out="$stale_why"
  r="$(retired_replacement "$n")" || r=""
  if [ -n "$r" ]; then out="$out; renamed → /$r"
  elif ! in_array "$n" ${retired_old[@]+"${retired_old[@]}"}; then out="$out; removed from source"; fi
  is_builtin "$n" && out="$out; shadows built-in /$n"
  printf '%s' "$out"
}

# atomic create-if-absent via hardlink: never clobbers an existing target.
# returns 0 installed, 1 error, 2 target appeared (treat as conflict)
install_new_noclobber() {  # args: src dst
  local s="$1" d="$2" tmp
  tmp="$(mktemp "${d}.tmp.XXXXXX" 2>/dev/null)" || return 1
  if ! cp "$s" "$tmp"; then rm -f "$tmp" 2>/dev/null; return 1; fi
  if ln "$tmp" "$d" 2>/dev/null; then rm -f "$tmp" 2>/dev/null; return 0; fi
  rm -f "$tmp" 2>/dev/null
  # Distinguish "target appeared" (conflict, 2) from a genuine ln failure
  # (unsupported hardlinks, permissions, ENOSPC) so we don't report a real
  # failure as a benign conflict and exit 0 having installed nothing.
  if [ -e "$d" ] || [ -L "$d" ]; then return 2; fi
  return 1
}
# atomic replace (overwrite path); verifies a regular file landed.
atomic_replace() {  # args: src dst
  local s="$1" d="$2" tmp
  tmp="$(mktemp "${d}.tmp.XXXXXX" 2>/dev/null)" || return 1
  if ! cp "$s" "$tmp"; then rm -f "$tmp" 2>/dev/null; return 1; fi
  if ! mv -f "$tmp" "$d"; then rm -f "$tmp" 2>/dev/null; return 1; fi
  [ -f "$d" ] && [ ! -L "$d" ] || return 1
  return 0
}
# unique, never-clobbering backup (always a fresh mktemp file)
backup_target() {  # args: target -> prints backup path on success
  local t="$1" bak
  bak="$(mktemp "${t}.ads-bak.XXXXXX" 2>/dev/null)" || return 1
  if cp -p "$t" "$bak"; then printf '%s' "$bak"; return 0; fi
  rm -f "$bak" 2>/dev/null; return 1
}
# remove a pruned target; verifies it is gone
remove_target() {  # args: target
  rm -f -- "$1" 2>/dev/null || return 1
  [ ! -e "$1" ] && [ ! -L "$1" ]
}
# atomic manifest rewrite: every source command now byte-identical in the target,
# plus earlier entries whose target still exists (unresolved prune / unsafe / kept).
# returns 0 written or unchanged, 1 error
write_manifest() {
  local n t h i tmp body=""
  for n in ${src_names[@]+"${src_names[@]}"}; do
    t="$dst_dir/$n.md"
    if [ -f "$t" ] && [ ! -L "$t" ] && cmp -s "$src_dir/$n.md" "$t"; then
      h="$(sha256_file "$t")" || return 1
      body="${body}${n} ${h}
"
    fi
  done
  i=0
  while [ "$i" -lt "${#man_names[@]}" ]; do
    n="${man_names[$i]}"; t="$dst_dir/$n.md"
    case "
$body" in *"
$n "*) ;; *)
      if [ -e "$t" ] || [ -L "$t" ]; then body="${body}${n} ${man_hashes[$i]}
"; fi ;;
    esac
    i=$((i + 1))
  done
  body="$(printf '%s' "$body" | LC_ALL=C sort)"
  manifest_text() {
    echo "# AI Dev Shop ownership manifest — written by install-slash-commands.sh; do not edit."
    echo "# <command-name> <sha256 of the installed .md>. Lets a later run prune a command"
    echo "# ADS installed once its source is renamed or removed. Not loaded by Claude Code."
    if [ -n "$body" ]; then printf '%s\n' "$body"; fi
  }
  if [ -L "$manifest" ] || { [ -e "$manifest" ] && [ ! -f "$manifest" ]; }; then return 1; fi
  # Unchanged -> no write at all (not even a temp file), so a re-run is a true no-op.
  if [ -f "$manifest" ] && manifest_text | cmp -s - "$manifest"; then return 0; fi
  tmp="$(mktemp "${manifest}.tmp.XXXXXX" 2>/dev/null)" || return 1
  manifest_text > "$tmp" || { rm -f "$tmp" 2>/dev/null; return 1; }
  if ! mv -f "$tmp" "$manifest"; then rm -f "$tmp" 2>/dev/null; return 1; fi
  [ -f "$manifest" ] && [ ! -L "$manifest" ]
}

echo "Host root: $host_dir"
echo "Target   : $dst_dir"
[ "${#only_names[@]}" -gt 0 ] && echo "Filter   : --only ${only_names[*]}"
case "$manifest_state" in
  present) echo "Manifest : $manifest (${#man_names[@]} entries)" ;;
  UNSAFE)  echo "Manifest : UNSAFE (symlink/non-regular) — ignored, never written: $manifest" ;;
  *)       echo "Manifest : none yet (written by --install)" ;;
esac
echo ""
printf '%-22s %-10s %-9s %s\n' "COMMAND" "STATUS" "SCOPE" "NOTES"
printf '%-22s %-10s %-9s %s\n' "-------" "------" "-----" "-----"

new=0; identical=0; conflict=0; unsafe=0; clash=0; project_sel=0; user_shadow=0

for f in "$src_dir"/*.md; do
  [ -e "$f" ] || continue
  base="$(basename "$f")"
  [ "$base" = "README.md" ] && continue
  name="${base%.md}"
  selected "$name" || continue

  target="$dst_dir/$base"
  status="$(classify "$f" "$target")"
  scope="core"; is_project_cmd "$base" && scope="project"
  notes=""

  # user-level shadow comparison; enter even for dangling symlinks ([-e] is false
  # for those, so also test [-L]); only cmp a real regular file (a FIFO would hang).
  if [ -n "$user_dir" ] && { [ -e "$user_dir/$base" ] || [ -L "$user_dir/$base" ]; }; then
    if [ -L "$user_dir/$base" ] || [ ! -f "$user_dir/$base" ]; then
      notes="USER-UNSAFE: ~/.claude/commands/$base is a symlink/non-regular file"
      user_shadow=$((user_shadow + 1))
    elif cmp -s "$f" "$user_dir/$base"; then
      notes="user-dup (same content in ~/.claude/commands)"
    else
      notes="USER-SHADOW: different ~/.claude/commands/$base — precedence ambiguity"
      user_shadow=$((user_shadow + 1))
    fi
  fi

  if is_builtin "$name"; then
    # CLASH outranks every other status and every flag: never installed.
    [ -n "$notes" ] && notes="$notes; "
    notes="${notes}shadows Claude Code built-in /$name — never installed; rename the source"
    [ "$status" != "NEW" ] && notes="$notes; target already has $base ($status) — remove it manually"
    status="CLASH"
    clash=$((clash + 1))
  elif [ "$scope" = "project" ] && [ "$include_project" != true ]; then
    project_sel=$((project_sel + 1))
    [ -n "$notes" ] && notes="$notes; "
    notes="${notes}needs --include-project"
  else
    case "$status" in
      NEW)       new=$((new + 1)) ;;
      IDENTICAL) identical=$((identical + 1)) ;;
      CONFLICT)  conflict=$((conflict + 1)) ;;
      UNSAFE)    unsafe=$((unsafe + 1)) ;;
    esac
  fi

  printf '%-22s %-10s %-9s %s\n' "/$name" "$status" "$scope" "$notes"
done

# --- stale (prune) report ----------------------------------------------------
p_stale=0; p_modified=0; p_unsafe=0; p_rows=""
for n in ${prune_names[@]+"${prune_names[@]}"}; do
  selected "$n" || continue
  classify_stale "$n"
  case "$stale_status" in
    ABSENT) continue ;;
    STALE) p_stale=$((p_stale + 1)) ;;
    STALE-MODIFIED) p_modified=$((p_modified + 1)) ;;
    UNSAFE) p_unsafe=$((p_unsafe + 1)) ;;
  esac
  p_rows="${p_rows}$(printf '%-22s %-15s %s' "/$n" "$stale_status" "$(stale_notes "$n")")
"
done
echo ""
if [ -n "$p_rows" ]; then
  echo "Stale installed commands (ADS installed them; no longer in source):"
  printf '%-22s %-15s %s\n' "COMMAND" "STATUS" "NOTES"
  printf '%-22s %-15s %s\n' "-------" "------" "-----"
  printf '%s' "$p_rows"
  echo ""
fi

echo "Actionable now: ${new} new to install, ${identical} identical (skip), ${conflict} conflict, ${unsafe} unsafe (never touched), ${clash} clash (refused)."
echo "Held back: ${project_sel} project-specific (need --include-project), ${user_shadow} user-level shadow(s) to review."
echo "Prune: ${p_stale} stale (ADS-owned; --install removes), ${p_modified} stale-modified (kept), ${p_unsafe} unsafe (never touched)."
if [ "$conflict" -gt 0 ]; then
  if [ "$overwrite" = true ]; then
    echo "Conflicts WILL be overwritten (--overwrite set); each original is backed up to a unique *.ads-bak.* file."
  else
    echo "Conflicts are NOT installed unless you pass --overwrite (each original backed up to a unique *.ads-bak.* file)."
    echo "Scope a single conflict with --only <command> to avoid replacing others."
  fi
fi
[ "$unsafe" -gt 0 ] && echo "UNSAFE targets (symlink/dir/non-regular) are never written — inspect them manually."
if [ "$clash" -gt 0 ]; then
  echo "CLASH: ${clash} source command(s) reuse a Claude Code built-in name and are NEVER installed"
  echo "  (a project command shadows the built-in; no flag overrides this). Rename the source;"
  echo "  --install does the safe work and then exits 1."
fi
if [ "$p_modified" -gt 0 ]; then
  echo "STALE-MODIFIED files are kept. Remove one with --install --overwrite --only <name> (unique *.ads-bak.* backup first)."
fi

if [ "$mode" = "check" ]; then
  echo ""
  echo "No changes made (--check). Re-run with --install to apply."
  exit 0
fi

# --- install mode ----------------------------------------------------------
if ! mkdir -p "$dst_dir" 2>/dev/null || [ -L "$dst_dir" ]; then
  echo "install-slash-commands: cannot use target dir: $dst_dir" >&2
  exit 1
fi
installed=0; already=0; skipped_conflict=0; skipped_project=0; skipped_unsafe=0; failed=0
refused_clash=0; pruned=0; kept_modified=0; prune_unsafe=0

for f in "$src_dir"/*.md; do
  [ -e "$f" ] || continue
  base="$(basename "$f")"
  [ "$base" = "README.md" ] && continue
  name="${base%.md}"
  selected "$name" || continue
  target="$dst_dir/$base"

  if is_builtin "$name"; then
    echo "REFUSED CLASH: /$name is a Claude Code built-in name; not installing $target" >&2
    refused_clash=$((refused_clash + 1)); continue
  fi

  if is_project_cmd "$base" && [ "$include_project" != true ]; then
    skipped_project=$((skipped_project + 1)); continue
  fi

  case "$(classify "$f" "$target")" in
    UNSAFE)
      echo "skip UNSAFE (symlink/non-regular): $target" >&2
      skipped_unsafe=$((skipped_unsafe + 1)) ;;
    NEW)
      install_new_noclobber "$f" "$target"; rc=$?
      if [ "$rc" -eq 0 ]; then installed=$((installed + 1))
      elif [ "$rc" -eq 2 ]; then
        echo "skip: $target appeared during install (now a conflict)" >&2
        skipped_conflict=$((skipped_conflict + 1))
      else echo "FAILED to install: $target" >&2; failed=$((failed + 1)); fi ;;
    IDENTICAL)
      already=$((already + 1)) ;;
    CONFLICT)
      if [ "$overwrite" != true ]; then
        skipped_conflict=$((skipped_conflict + 1))
      else
        bak="$(backup_target "$target")"
        if [ -z "$bak" ]; then
          echo "FAILED to back up, NOT overwriting: $target" >&2; failed=$((failed + 1))
        elif atomic_replace "$f" "$target"; then
          installed=$((installed + 1)); echo "overwrote $target (backup: $bak)"
        else
          echo "FAILED to overwrite (backup kept at $bak): $target" >&2; failed=$((failed + 1))
        fi
      fi ;;
  esac
done

# Prune: re-classify each candidate immediately before acting on it.
for n in ${prune_names[@]+"${prune_names[@]}"}; do
  selected "$n" || continue
  target="$dst_dir/$n.md"
  classify_stale "$n"
  case "$stale_status" in
    ABSENT) ;;
    UNSAFE)
      echo "skip UNSAFE stale target (symlink/non-regular): $target" >&2
      prune_unsafe=$((prune_unsafe + 1)) ;;
    STALE)
      if remove_target "$target"; then
        pruned=$((pruned + 1)); echo "removed stale $target ($stale_why)"
      else echo "FAILED to remove stale: $target" >&2; failed=$((failed + 1)); fi ;;
    STALE-MODIFIED)
      # Retired names are generic (plan, tasks, code-review): a host may own an
      # unrelated command by that name, so a blanket --overwrite never deletes one.
      if [ "$overwrite" = true ] && [ "${#only_names[@]}" -gt 0 ]; then
        bak="$(backup_target "$target")"
        if [ -z "$bak" ]; then
          echo "FAILED to back up, NOT removing: $target" >&2; failed=$((failed + 1))
        elif remove_target "$target"; then
          pruned=$((pruned + 1)); echo "removed stale-modified $target (backup: $bak)"
        else
          echo "FAILED to remove (backup kept at $bak): $target" >&2; failed=$((failed + 1))
        fi
      else
        kept_modified=$((kept_modified + 1))
      fi ;;
  esac
done

if [ "$manifest_state" = "UNSAFE" ]; then
  echo "FAILED to record ownership: manifest is a symlink/non-regular file: $manifest" >&2
  failed=$((failed + 1))
elif ! write_manifest; then
  echo "FAILED to write ownership manifest: $manifest" >&2
  failed=$((failed + 1))
fi

echo ""
echo "Installed ${installed}, already present ${already}, conflicts skipped ${skipped_conflict}, project skipped ${skipped_project}, unsafe skipped ${skipped_unsafe}, failed ${failed}."
echo "Pruned ${pruned}, stale-modified kept ${kept_modified}, stale unsafe skipped ${prune_unsafe}, clash refused ${refused_clash}."
echo "Target: $dst_dir"
if [ "$skipped_conflict" -gt 0 ]; then
  echo "Re-run with --overwrite (optionally --only <command>) to replace specific conflicts."
fi
if [ "$kept_modified" -gt 0 ]; then
  echo "Remove a kept stale-modified command with --install --overwrite --only <name> (backed up first)."
fi
[ "$failed" -gt 0 ] && exit 1
if [ "$refused_clash" -gt 0 ]; then
  echo "Exit 1: refused ${refused_clash} CLASH command(s) that would shadow a Claude Code built-in." >&2
  exit 1
fi
exit 0
