# guest-accuracy.sh - runs inside the QNX 8.0 guest (ksh). Gate "accuracy": qps samples chains (stripped on the
# target, unstripped on the host) and the host checks every unwound stack against the known call chains.
# Usage: sh guest-accuracy.sh <bindir>
B=${1:-/data/var/qperf}
O=/dev/shmem
echo "ACC-BEGIN"
$B/chains 9 > $O/ch.out & P=$!   # runs 2 s past qps (which samples 5 s), so no thread exits while sampled
sleep 1
$B/qps -p $P -r 50 -d 5 -s 4096 -o $O/a.jsonl 2> $O/a.err; QRC=$?
wait $P; CRC=$?
cat $O/ch.out $O/a.err
echo "ACC-RUN pid=$P qps_rc=$QRC chains_rc=$CRC"
echo "ACC-FILE-BEGIN"; cat $O/a.jsonl; echo "ACC-FILE-END"
echo "ACC-END"
