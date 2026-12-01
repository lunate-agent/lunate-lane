#!/bin/sh
# Run one feed and one review tick with --dry-run, and a probe of the process lookup, under the environment cron
# gives the lane: `env -i` with only HOME, LOGNAME, USER, SHELL=/bin/sh, and the PATH (and LANE) set in the
# *installed* crontab. A tick that works from a login shell and fails under cron — #85's bare `lsof`, which lives in /usr/sbin, off cron's PATH — fails
# here first. A dry run removes nothing, so it never reaches `lsof`: the probe runs `harness.processes_in` on an
# empty temporary directory (it lists processes and stops none) to cover that path too.
#
#   scripts/cron-smoke.sh            # the checkout named by the crontab's LANE= (the one cron runs)
#   scripts/cron-smoke.sh <checkout> # another checkout (a PR's worktree), still with the crontab's PATH
#
# Part of the merge procedure for every lane PR: run it on the PR's worktree before merging, and on the main
# checkout after pulling. A dry run takes its job's lock, as a real tick does: run it away from :x0 (feed) and :x5
# (review), or that cron tick is skipped as busy. Exit status: 0 when all three exit 0, 1 otherwise, 2 when the crontab cannot be read.
set -u
tab=$(crontab -l 2>/dev/null) || { echo "cron-smoke: the installed crontab could not be read" >&2; exit 2; }
# the last assignment of each before the first lane job line wins, as cron applies them top to bottom
cron_path=$(printf '%s\n' "$tab" | sed -n 's/^PATH=//p' | tail -1)
cron_lane=$(printf '%s\n' "$tab" | sed -n 's/^LANE=//p' | tail -1)
[ -n "$cron_path" ] || { echo "cron-smoke: the crontab sets no PATH" >&2; exit 2; }
lane=${1:-$cron_lane}
[ -n "$lane" ] || { echo "cron-smoke: the crontab sets no LANE and no checkout was given" >&2; exit 2; }
py=$lane/.venv/bin/python  # a PR's worktree has none: it runs on the cron checkout's, as the merged code will
[ -x "$py" ] || py=$cron_lane/.venv/bin/python
[ -x "$py" ] || { echo "cron-smoke: no .venv/bin/python in $lane or $cron_lane" >&2; exit 2; }
echo "cron-smoke: $lane at $(git -C "$lane" rev-parse --short HEAD), PATH=$cron_path, python $py"
status=0
under_cron() {
  env -i HOME="$HOME" LOGNAME="${LOGNAME:-$(id -un)}" USER="${USER:-$(id -un)}" SHELL=/bin/sh PATH="$cron_path" \
    LANE="$lane" PY="$py" /bin/sh -c "cd \"\$LANE\" && $1" 2>&1
}
for job in feed review; do
  echo "--- $job.py --dry-run"
  out=$(under_cron "\"\$PY\" scripts/$job.py --dry-run")
  rc=$?
  printf '%s\n' "$out"
  if printf '%s\n' "$out" | grep -q "$job: skipped — "; then  # a real tick held the lock: nothing was tested
    echo "--- $job.py did not run (its lock is busy) — try again away from the cron minute"
    status=1
  else
    echo "--- $job.py exited $rc"
    [ $rc -eq 0 ] || status=1
  fi
done
echo "--- process lookup (lsof) probe"
under_cron '"$PY" -c "
import pathlib, tempfile
from scripts import harness
with tempfile.TemporaryDirectory() as d:
    found = harness.processes_in(pathlib.Path(d))
print(f\"lsof at {harness.lsof_path()}: {len(found)} process(es) in an empty directory\")
"'
rc=$?
echo "--- probe exited $rc"
[ $rc -eq 0 ] || status=1
exit $status
