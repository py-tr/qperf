# guest-bias.sh - runs inside the QNX 8.0 guest (ksh). Gate "bias": threads with a known duty cycle are sampled
# by qps while a wide kernel trace runs; two arms: target below the sampler's priority, and above it.
# Usage: sh guest-bias.sh <bindir>
B=${1:-/data/var/qperf}
O=/dev/shmem
export LD_LIBRARY_PATH=$B/lib:$LD_LIBRARY_PATH
echo "BIAS-BEGIN"
uname -a; pidin info 2>/dev/null | grep -i cpu | head -4

arm() { name=$1; tprio=$2; qprio=$3
  rm -f $O/b.kev $O/bs.jsonl $O/bi.jsonl
  # the duty threads run for the whole trace; the trace runs for the whole qps run
  $B/duty 9 $tprio 20,50 > $O/d.out & PD=$!
  sleep 1
  on -p 60 tracelogger -w -k 64 -b 256 -s 5 -f $O/b.kev > $O/tl.out 2>&1 & PT=$!
  sleep 0.5
  $B/qps -p $PD -r 200 -d 4 -s 0 --prio $qprio -o $O/bs.jsonl 2> $O/bq.err; QRC=$?
  wait $PT; TRC=$?
  wait $PD; DRC=$?
  $B/qjoin -p $PD -o $O/bi.jsonl $O/b.kev 2> $O/bj.err; JRC=$?
  cat $O/d.out $O/bq.err $O/bj.err
  echo "BIAS-ARM $name duty_pid=$PD target_prio=$tprio qps_prio=$qprio qps_rc=$QRC trace_rc=$TRC duty_rc=$DRC qjoin_rc=$JRC"
  for f in bs.jsonl bi.jsonl; do echo "BIAS-FILE-BEGIN $name $f"; cat $O/$f; echo "BIAS-FILE-END $name $f"; done
}
arm below 9 20
arm above 40 20
echo "BIAS-END"
