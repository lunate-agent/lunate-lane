#!/bin/zsh
# Run the full unit suite N times and keep every run's output, to catch a flaky test in the act.
#
#   tests/soak.sh [runs] [out-dir]        # defaults: 20 runs, ~/.local/state/lunate-lane-soak/<timestamp>
#
# Each run's output is saved as run-NNN.txt (failing runs also as run-NNN.FAILED.txt). At the end a tally of
# every test that errored or failed, and in how many runs, is printed and written to summary.txt.
# Exit status: 0 if every run passed, 1 otherwise.
set -u
runs=${1:-20}
root=${0:A:h:h}
out=${2:-$HOME/.local/state/lunate-lane-soak/$(date +%Y%m%d-%H%M%S)}
python=${LANE_PYTHON:-$root/.venv/bin/python}
[[ -x $python ]] || python=$HOME/dev/lunate-lane/.venv/bin/python
mkdir -p "$out" || exit 2
echo "soak: $runs run(s) of $root at $(git -C "$root" rev-parse --short HEAD), output in $out"
failed=0
for i in $(seq -f %03g 1 "$runs"); do
  log=$out/run-$i.txt
  (cd "$root" && "$python" -m unittest discover -s tests) >"$log" 2>&1
  rc=$?
  if (( rc != 0 )); then
    failed=$((failed + 1))
    cp "$log" "$out/run-$i.FAILED.txt"
    echo "run $i: FAILED ($(grep -E '^(ERROR|FAIL):' "$log" | sed -E 's/^(ERROR|FAIL): //' | tr '\n' ' '))"
  else
    echo "run $i: $(tail -1 "$log")"
  fi
done
{
  echo "$failed of $runs run(s) failed"
  grep -hE '^(ERROR|FAIL):' "$out"/run-[0-9][0-9][0-9].txt | sort | uniq -c | sort -rn
} | tee "$out/summary.txt"
(( failed == 0 ))
