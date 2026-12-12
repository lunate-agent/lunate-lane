# Sourced by every non-interactive bash a lane session starts (the lane sets BASH_ENV to it, `harness.session_env`).
# A session never runs an eval (lunate-lane, after #1146): `bash scripts/eval.sh …` or a script under
# scripts/eval/ exits 126 with the lane's reason before its first command runs. `--help` alone starts nothing and
# is let through. Executing one directly is refused by the sandbox itself (`harness.EVAL_ENTRY`).
#
# While BASH_ENV is read, macOS's bash 3.2 has not yet set $0 to the script nor its arguments, so the check runs as
# a one-shot DEBUG trap: before the first command, when both are the script's. It removes itself at once.
__lane_eval_check() {
  trap - DEBUG
  local script=$0
  case "$script" in /*) ;; *) script="$PWD/$script" ;; esac
  case "$script" in
    */scripts/eval.sh | */scripts/eval/*)
      if [ "$#" -eq 1 ] && { [ "$1" = --help ] || [ "$1" = -h ]; }; then
        return 0
      fi
      printf '%s\n' "lane: $0 is an eval entry point, and a lane session never runs one (scripts/eval/*, scripts/eval.sh): an eval starts containers and spends the shared model allowance. If an acceptance check needs a measured run, say so in changes/<pr>.md and stop — the maintainer runs it." >&2
      exit 126
      ;;
  esac
}
trap '__lane_eval_check "$@"' DEBUG
