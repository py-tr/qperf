# guest-join.sh - runs inside the QNX 8.0 guest (ksh). Gate "join": the demo chain qd_client -> qd_gateway ->
# qd_worker runs under a wide kernel trace while qps samples all three; qjoin turns the trace into ipc records.
# All files are printed between markers for the host-side check (join_check.py).
# Usage: sh guest-join.sh <bindir> <seconds>
B=${1:-/data/var/qperf}
SECS=${2:-8}
O=/dev/shmem
export LD_LIBRARY_PATH=$B/lib:$LD_LIBRARY_PATH
echo "JOIN-BEGIN secs=$SECS"
uname -a
rm -f $O/j.kev $O/gtw.txt $O/gtg.txt $O/s.jsonl $O/ipc.jsonl
RUN=$((SECS+6))
$B/qd_worker $RUN 2 $O/gtw.txt > $O/w.out & PW=$!
$B/qd_gateway $RUN 3 $O/gtg.txt > $O/g.out & PG=$!
sleep 1
on -p 60 tracelogger -w -k 64 -b 256 -s $((SECS+3)) -f $O/j.kev > $O/tl.out 2>&1 & PT=$!
sleep 1
# three client threads: two at priority 10, one at 30 (the gateway and worker pools run at 10)
$B/qd_client $((SECS+1)) 10,10,30 50 > $O/c.out & PC=$!
sleep 0.5
$B/qps -p $PC,$PG,$PW -r 200 -d $SECS -s 0 -o $O/s.jsonl 2> $O/qps.err; QRC=$?
wait $PC; CRC=$?
wait $PT; TRC=$?
wait $PG; wait $PW
cat $O/w.out $O/g.out $O/c.out $O/qps.err; echo "-- tracelogger rc=$TRC"; tail -3 $O/tl.out; ls -l $O/j.kev
$B/qjoin -p $PG,$PW -o $O/ipc.jsonl $O/j.kev; JRC=$?
echo "JOIN-PIDS client=$PC gateway=$PG worker=$PW qps_rc=$QRC client_rc=$CRC qjoin_rc=$JRC"
for f in s.jsonl ipc.jsonl gtg.txt gtw.txt; do
  echo "JOIN-FILE-BEGIN $f"; cat $O/$f; echo "JOIN-FILE-END $f"
done
echo "JOIN-END"
