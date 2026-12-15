# guest-q1.sh - runs inside the QNX 8.0 guest (ksh). Gate q1 for qps: long HOLD run, exit/kill cases,
# refusals, STOP warning, output file. Prints one "Q1-CASE <name> PASS|FAIL <details>" line per case.
# Usage: sh guest-q1.sh <bindir> <long_seconds>
B=${1:-/data/var/qperf}
LONG=${2:-600}
O=/dev/shmem
echo "Q1-BEGIN long=$LONG"
uname -a

# waitfor pid secs: poll (never block) up to secs; sets RC to the exit code, or 999 if still alive
waitfor() { n=0; while kill -0 $1 2>/dev/null && [ $n -lt $2 ]; do sleep 1; n=$((n+1)); done
  if kill -0 $1 2>/dev/null; then RC=999; echo "WATCHDOG pid=$1 alive after $2 s"; return 1; fi
  wait $1; RC=$?; return 0; }
field() { sed -n "s/.* $2=\([^ ]*\).*/\1/p" $1 | head -1; }
case_line() { echo "Q1-CASE $1 $2 $3"; }
# ready pid: wait (up to 10 s) until a just-started program is visible in /proc, so qps can open it; a fixed
# "sleep 1" was not always enough on a loaded host (qps then correctly reports "no such process")
ready() { n=0; while [ ! -e /proc/$1/ctl ] && [ $n -lt 10 ]; do sleep 1; n=$((n+1)); done; }
# started_ok FILE PATTERN: wait (up to 10 s) for the program's own start-up line. The /proc entry can exist while the
# program is still being started; a handle opened then failed once (C2: MAPINFO failed, target seen as gone).
started_ok() { n=0; while ! grep -q "$2" "$1" 2>/dev/null && [ $n -lt 10 ]; do sleep 1; n=$((n+1)); done; }

# ---- C1: long HOLD run on two targets (CPU-bound + thread churn), output discarded to keep the run small
echo "== C1 long hold run ${LONG}s"
$B/busy 3 $((LONG+15)) > $O/c1b.out & PB=$!
$B/churn $((LONG+15)) 0 2 > $O/c1c.out & PC=$!
sleep 2; ready $PB; ready $PC
$B/qps -p $PB,$PC -r 100 -d $LONG --cpu 1 -o /dev/null 2> $O/c1.err; QRC=$?
cat $O/c1.err
$B/qps --held $PB > $O/c1h1.out; H1=$?; $B/qps --held $PC > $O/c1h2.out; H2=$?
cat $O/c1h1.out $O/c1h2.out
waitfor $PB 40; RB=$RC; waitfor $PC 40; RCH=$RC
cat $O/c1b.out $O/c1c.out
E=$(field $O/c1.err errors); HA=$(field $O/c1.err held_after); S=$(field $O/c1.err samples); D=$(field $O/c1.err dur_s)
U=$(field $O/c1.err unstable); HZ=$(field $O/c1.err achieved_hz)
if [ $QRC -eq 0 ] && [ "$E" = 0 ] && [ "$U" = 0 ] && [ "$HA" = 0 ] && [ $H1 -eq 0 ] && [ $H2 -eq 0 ] && [ $RB -eq 0 ] && [ $RCH -eq 0 ] && [ "${S:-0}" -gt 0 ]
then case_line C1-long-hold PASS "dur_s=$D samples=$S achieved_hz=$HZ errors=$E unstable=$U held_after=$HA qps_rc=$QRC busy_rc=$RB churn_rc=$RCH"
else case_line C1-long-hold FAIL "dur_s=$D samples=$S achieved_hz=$HZ errors=$E unstable=$U held_after=$HA qps_rc=$QRC held_rc=$H1,$H2 busy_rc=$RB churn_rc=$RCH"; fi

# ---- C2: target calls exit(3) while being sampled
echo "== C2 target exits mid-run"
# churn exits after 10 s: starting qps in the busy guest has taken close to 4 s twice (12 Dec), so a 4 s exit could
# happen before or while qps attached; qps must still stop well before its own -d 20
$B/churn 24 10000 > $O/c2c.out & P=$!; started_ok $O/c2c.out CHURN-PID; ready $P
$B/qps -p $P -r 1000 -d 20 -o /dev/null 2> $O/c2.err & Q=$!
waitfor $Q 40; QRC=$RC; waitfor $P 25; PRC=$RC
cat $O/c2.err $O/c2c.out
E=$(field $O/c2.err errors); U=$(field $O/c2.err unstable); S=$(field $O/c2.err samples); D=$(field $O/c2.err dur_s)
# the exit must happen while qps samples: samples > 0 and qps stopped early (well before -d 20)
if [ $QRC -eq 0 ] && [ $PRC -eq 3 ] && [ "$E" = 0 ] && [ "$U" = 0 ] && [ "${S:-0}" -gt 0 ] && [ "${D%%.*}" -lt 16 ]
then case_line C2-target-exit PASS "qps_rc=$QRC target_rc=$PRC samples=$S dur_s=$D errors=$E unstable=$U"
else case_line C2-target-exit FAIL "qps_rc=$QRC target_rc=$PRC samples=$S dur_s=$D errors=$E unstable=$U"; fi

# ---- C3: target killed with SIGKILL while being sampled
echo "== C3 target killed -9 mid-run"
$B/busy 2 20 > /dev/null & P=$!; sleep 1; ready $P
$B/qps -p $P -r 1000 -d 8 -o /dev/null 2> $O/c3.err & Q=$!
sleep 3; kill -9 $P
waitfor $Q 15; QRC=$RC; waitfor $P 5; PRC=$RC
cat $O/c3.err
E=$(field $O/c3.err errors); G=$(field $O/c3.err gone_targets); S=$(field $O/c3.err samples)
if [ $QRC -eq 0 ] && [ $PRC -eq 137 ] && [ "$E" = 0 ] && [ "${S:-0}" -gt 0 ] && [ "$G" = 1 ]
then case_line C3-target-kill PASS "qps_rc=$QRC target_rc=$PRC samples=$S errors=$E gone_targets=$G"
else case_line C3-target-kill FAIL "qps_rc=$QRC target_rc=$PRC samples=$S errors=$E gone_targets=$G"; fi

# ---- C4: qps gets SIGTERM while sampling at 1 kHz: must release and exit cleanly
echo "== C4 qps SIGTERM"
$B/busy 2 10 > /dev/null & P=$!; sleep 1; ready $P
$B/qps -p $P -r 1000 -d 0 -o /dev/null 2> $O/c4.err & Q=$!
sleep 2; kill -TERM $Q
waitfor $Q 10; QRC=$RC
$B/qps --held $P > $O/c4h.out; H=$?
waitfor $P 20; PRC=$RC
cat $O/c4.err $O/c4h.out
if [ $QRC -eq 0 ] && [ $H -eq 0 ] && [ $PRC -eq 0 ]; then case_line C4-qps-sigterm PASS "qps_rc=$QRC held_rc=$H target_rc=$PRC"
else case_line C4-qps-sigterm FAIL "qps_rc=$QRC held_rc=$H target_rc=$PRC"; fi

# ---- C5: qps killed with SIGKILL at 1 kHz, 10 times; any held thread must be freed by qps --release
echo "== C5 qps SIGKILL x10 + --release"
i=0; stuck=0; bad=0
while [ $i -lt 10 ] || { [ $stuck -eq 0 ] && [ $i -lt 60 ]; }; do
  $B/busy 2 4 > /dev/null & P=$!; sleep 1; ready $P
  $B/qps -p $P -r 1000 -d 20 -o /dev/null 2> /dev/null & Q=$!
  sleep 1; kill -9 $Q; wait $Q 2>/dev/null
  o=$($B/qps --held $P); h=$?; echo "C5 iter=$i $o"
  if [ $h -ne 0 ]; then stuck=$((stuck+1)); $B/qps --release $P; fi
  $B/qps --held $P > /dev/null || bad=$((bad+1))
  waitfor $P 15; [ $RC -eq 0 ] || bad=$((bad+1))
  i=$((i+1))
done
# PASS needs at least one kill that left a thread held (otherwise qps --release was never exercised)
if [ $bad -eq 0 ] && [ $stuck -gt 0 ]; then case_line C5-qps-sigkill-release PASS "iterations=$i held_after_kill=$stuck all_released_and_exited=yes"
else case_line C5-qps-sigkill-release FAIL "iterations=$i held_after_kill=$stuck failures=$bad (release exercised: $([ $stuck -gt 0 ] && echo yes || echo no))"; fi

# ---- C6: refusals (pid 1, a devc-* console/serial driver)
echo "== C6 refusals"
$B/qps -p 1 -d 1 -o /dev/null 2> $O/c6a.err; R1=$?
DEVC=$(pidin -f an 2>/dev/null | awk '$2 ~ /devc-/ {print $1; exit}')
if [ -n "$DEVC" ]; then $B/qps -p $DEVC -d 1 -o /dev/null 2> $O/c6b.err; R2=$?; else R2=none; echo "" > $O/c6b.err; fi
cat $O/c6a.err $O/c6b.err
if [ $R1 -eq 2 ] && [ "$R2" = 2 ] && grep -q refusing $O/c6a.err && grep -q refusing $O/c6b.err
then case_line C6-refusals PASS "pid1_rc=$R1 devc_pid=$DEVC devc_rc=$R2"
else case_line C6-refusals FAIL "pid1_rc=$R1 devc_pid=$DEVC devc_rc=$R2"; fi

# ---- C7: STOP mode is opt-in and warns; leaves nothing stopped on a live target
echo "== C7 stop mode warning"
$B/busy 2 6 > /dev/null & P=$!; sleep 1; ready $P
$B/qps -p $P --mode stop -r 100 -d 2 -o /dev/null 2> $O/c7.err; QRC=$?
$B/qps --held $P > /dev/null; H=$?
waitfor $P 15; PRC=$RC
cat $O/c7.err
if [ $QRC -eq 0 ] && [ $H -eq 0 ] && [ $PRC -eq 0 ] && grep -q WARNING $O/c7.err
then case_line C7-stop-warning PASS "qps_rc=$QRC held_rc=$H target_rc=$PRC"
else case_line C7-stop-warning FAIL "qps_rc=$QRC held_rc=$H target_rc=$PRC"; fi

# ---- C8: output file: a short run written to a file and printed for the host-side format check
echo "== C8 output file"
$B/busy 2 6 > /dev/null & P=$!; sleep 1; ready $P
$B/qps -p $P -r 50 -d 2 -s 512 -o $O/c8.jsonl 2> $O/c8.err; QRC=$?
waitfor $P 15; PRC=$RC
cat $O/c8.err
echo "Q1-JSONL-BEGIN"; cat $O/c8.jsonl; echo "Q1-JSONL-END"
S=$(field $O/c8.err samples)
if [ $QRC -eq 0 ] && [ $PRC -eq 0 ]; then case_line C8-output-file PASS "qps_rc=$QRC samples=$S lines=$(wc -l < $O/c8.jsonl) (format checked on the host)"
else case_line C8-output-file FAIL "qps_rc=$QRC target_rc=$PRC"; fi

echo "Q1-END"
