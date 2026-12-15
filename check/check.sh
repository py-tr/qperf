#!/bin/bash
# check.sh - build qps and run its checks in a QNX 8.0 QEMU guest (x86_64 with KVM, or QPERF_ARCH=aarch64le).
# usage: check.sh build            build target binaries into $E3_WORK/bin
#        check.sh q1 [boot] [long] gate q1 (sampler robustness); boot = number for logs/MAC, long = seconds of C1
# Needs: QNX SDP 8.0 (QNX_SDP, default ~/qnx800), qemu-system-x86_64 with KVM (or qemu-system-aarch64), python3.
# Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
SDP=${QNX_SDP:-$HOME/qnx800}
W=${QPERF_WORK:-$HOME/qperf-work}
MACBASE=${QPERF_MAC:-52:54:00:e3:01}
SMP=${SMP:-2}
# Target architecture: QPERF_ARCH=x86_64 (default; QEMU with KVM) or aarch64le (QEMU virt board, full emulation)
ARCH=${QPERF_ARCH:-x86_64}
case "$ARCH" in
  x86_64)    QCCV=gcc_ntox86_64;    STRIP=ntox86_64-strip;  QEMU_BIN=qemu-system-x86_64 ;;
  aarch64le) QCCV=gcc_ntoaarch64le; STRIP=ntoaarch64-strip; QEMU_BIN=qemu-system-aarch64; W="$W-aarch64le" ;;
  *) echo "QPERF_ARCH must be x86_64 or aarch64le"; exit 2 ;;
esac
TLIB="$SDP/target/qnx/$ARCH"
# qemu_machine: CPU/board options; qemu_devices <netdev options> <mac>: disk, network and RNG devices
qemu_machine() {
  if [ "$ARCH" = x86_64 ]; then echo "-smp ${SMP:-2} -enable-kvm -cpu host"
  else echo "-machine virt-4.2 -cpu cortex-a57 -smp ${SMP:-2}"; fi
}
qemu_devices() {
  if [ "$ARCH" = x86_64 ]; then
    echo "-drive file=output/disk-qemu.vmdk,if=ide,id=drv0 -netdev $1 -device virtio-net-pci,netdev=net0,mac=$2 -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-pci,rng=rng0"
  else
    echo "-drive file=output/disk-qemu.vmdk,if=none,id=drv0 -device virtio-blk-device,drive=drv0 -netdev $1 -device virtio-net-device,netdev=net0,mac=$2 -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-device,rng=rng0"
  fi
}
mkdir -p "$W/bin" "$W/out"
# shellcheck disable=SC1091
source "$SDP/qnxsdp-env.sh" > /dev/null

build() (
  # reproducible: same directory and a fixed source path in the debug info, so the GNU build-id depends only on
  # the source and the flags (the report refuses a host binary whose build-id differs from the one that ran)
  cd "$REPO" || return 1
  local cc=(qcc "-V$QCCV" -O2 -g "-fdebug-prefix-map=$REPO=/qperf" -Wall -Wextra -Wno-unused-parameter)
  "${cc[@]}" -o "$W/bin/qps" "$REPO/target/qps.c" || return 1
  "${cc[@]}" -o "$W/bin/busy" "$REPO/tests/targets/busy.c" || return 1
  "${cc[@]}" -o "$W/bin/churn" "$REPO/tests/targets/churn.c" || return 1
  "${cc[@]}" -o "$W/bin/duty" "$REPO/tests/targets/duty.c" || return 1
  "${cc[@]}" -fomit-frame-pointer -o "$W/bin/chains" "$REPO/tests/targets/chains.c" || return 1
  $STRIP -o "$W/bin/chains.strip" "$W/bin/chains" || return 1
  mkdir -p "$W/stale/data/var/qperf"
  "${cc[@]}" -fomit-frame-pointer -DQPERF_STALE -o "$W/stale/data/var/qperf/chains" "$REPO/tests/targets/chains.c" || return 1
  "${cc[@]}" -o "$W/bin/qjoin" "$REPO/target/qjoin.c" -ltraceparser || return 1
  for p in qd_client qd_gateway qd_worker qd_sensor qd_reader; do "${cc[@]}" -I"$REPO/demo" -o "$W/bin/$p" "$REPO/demo/$p.c" || return 1; done
  ls -la "$W/bin"
)

# boot_guest <name> <guest script> <args> <timeout s> <boot no> <end marker>
boot_guest() {
  local name=$1 script=$2 args=$3 to=$4 boot=$5 marker=$6
  local vm="$W/vm-$name"; mkdir -p "$vm/local/snippets"
  local log="$W/out/serial-$name-boot$boot.txt"
  tr -d '\r' < "$script" > "$W/bin/guest-$name.sh"
  {
    for f in qps qjoin busy churn duty qd_client qd_gateway qd_worker qd_sensor qd_reader; do echo "[perms=755] var/qperf/$f = $W/bin/$f"; done
    echo "[perms=755] var/qperf/chains = $W/bin/chains.strip"
    echo "[perms=755] var/qperf/lib/libtraceparser.so.1 = $TLIB/usr/lib/libtraceparser.so.1"
    echo "[perms=755] var/qperf/guest-$name.sh = $W/bin/guest-$name.sh"
  } > "$vm/local/snippets/data_files.custom"
  printf 'sh /data/var/qperf/guest-%s.sh /data/var/qperf %s\nshutdown -b\n' "$name" "$args" > "$vm/local/snippets/post_start.custom"
  ( cd "$vm" && mkqnximage --type=qemu --arch=$ARCH --ssh-ident=none --noprompt --build > "$vm/build.log" 2>&1 ) \
    || { echo "image build failed (see $vm/build.log)"; tail -20 "$vm/build.log"; return 1; }
  rm -f "$log"
  local t0; t0=$(date +%s)
  echo "boot $boot: start $(date -u +%H:%M:%SZ), host qemus running before: $(pgrep -c qemu-system || true)"
  # shellcheck disable=SC2046
  ( cd "$vm" && exec timeout "$to" $QEMU_BIN $(qemu_machine) -m 1G -no-reboot \
      $(qemu_devices "user,id=net0" "$MACBASE:0$boot") \
      -kernel output/ifs.bin -nographic -serial file:"$log" -monitor none < /dev/null > /dev/null 2>&1 ) &
  local qp=$! stop=""
  # if check.sh itself is interrupted, stop this guest too (it would otherwise run until its timeout)
  trap "pkill -f 'serial file:$log' 2>/dev/null" EXIT; trap "pkill -f 'serial file:$log' 2>/dev/null; exit 130" INT TERM
  while :; do
    sleep 2
    if grep -q "$marker" "$log" 2>/dev/null; then stop="finished"; break; fi
    if ! kill -0 $qp 2>/dev/null; then wait $qp; local rc=$?
      if [ $rc -eq 124 ]; then stop="cap (timeout ${to}s)"; else stop="qemu exited rc=$rc before $marker"; fi; break; fi
  done
  for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 $qp 2>/dev/null || break; sleep 1; done
  if kill -0 $qp 2>/dev/null; then pkill -f "serial file:$log" ; stop="$stop; qemu stopped by PID after the end marker"
  else stop="$stop; qemu exited by itself"; fi
  tr -d '\r' < "$log" > "$log.tmp" && mv "$log.tmp" "$log"
  echo "boot $boot: STOP REASON: $stop; wall $(( $(date +%s) - t0 ))s; log $log"
  echo "$stop" > "$W/out/stop-$name-boot$boot.txt"
  trap - EXIT INT TERM
}

case "${1:-}" in
  build) build ;;
  q1)
    boot=${2:-1}; long=${3:-600}
    build > "$W/out/build-q1.log" 2>&1 || { cat "$W/out/build-q1.log"; exit 1; }
    boot_guest q1 "$HERE/guest-q1.sh" "$long" $((long + 400)) "$boot" "Q1-END" || exit 1
    python3 "$HERE/q1_check.py" "$W/out/serial-q1-boot$boot.txt" | tee "$W/out/result-q1-boot$boot.txt"
    exit "${PIPESTATUS[0]}"
    ;;
  join)
    boot=${2:-1}; secs=${3:-8}
    build > "$W/out/build-join.log" 2>&1 || { cat "$W/out/build-join.log"; exit 1; }
    boot_guest join "$HERE/guest-join.sh" "$secs" 600 "$boot" "JOIN-END" || exit 1
    python3 "$HERE/join_check.py" "$W/out/serial-join-boot$boot.txt" | tee "$W/out/result-join-boot$boot.txt"
    exit "${PIPESTATUS[0]}"
    ;;
  bias)
    # SMP=1 or SMP=2 (environment) selects the number of vCPUs
    boot=${2:-1}
    build > "$W/out/build-bias.log" 2>&1 || { cat "$W/out/build-bias.log"; exit 1; }
    boot_guest "bias" "$HERE/guest-bias.sh" "" 200 "$boot" "BIAS-END" || exit 1
    mv "$W/out/serial-bias-boot$boot.txt" "$W/out/serial-bias-smp$SMP-boot$boot.txt"
    python3 "$HERE/bias_check.py" "$W/out/serial-bias-smp$SMP-boot$boot.txt" "$SMP" | tee "$W/out/result-bias-smp$SMP-boot$boot.txt"
    exit "${PIPESTATUS[0]}"
    ;;
  join-rm)
    # the same exact-join gate on a resource manager: plain POSIX read() -> /dev/qd_sensor pool -> qd_worker
    boot=${2:-1}; secs=${3:-8}
    build > "$W/out/build-join-rm.log" 2>&1 || { cat "$W/out/build-join-rm.log"; exit 1; }
    boot_guest join-rm "$HERE/guest-join-rm.sh" "$secs" 600 "$boot" "JOIN-END" || exit 1
    python3 "$HERE/join_check.py" "$W/out/serial-join-rm-boot$boot.txt" | tee "$W/out/result-join-rm-boot$boot.txt"
    exit "${PIPESTATUS[0]}"
    ;;
  accuracy)
    boot=${2:-1}
    build > "$W/out/build-accuracy.log" 2>&1 || { cat "$W/out/build-accuracy.log"; exit 1; }
    mkdir -p "$W/sysroot/data/var"; ln -sfn "$W/bin" "$W/sysroot/data/var/qperf"
    boot_guest accuracy "$HERE/guest-accuracy.sh" "" 200 "$boot" "ACC-END" || exit 1
    python3 "$HERE/accuracy_check.py" "$W/out/serial-accuracy-boot$boot.txt" "$W/sysroot:$TLIB" "$W/stale" \
      | tee "$W/out/result-accuracy-boot$boot.txt"
    exit "${PIPESTATUS[0]}"
    ;;
  record|film)
    # film: the same image, booted interactively (QNX console in this terminal) for screen recording; the demo runs
    # QPERF_DEMO_SECS seconds (default 900) and ssh is forwarded, so `qperf record` can run from a second terminal
    mode=$1; DS=${QPERF_DEMO_SECS:-120}; [ "$mode" = film ] && DS=${QPERF_DEMO_SECS:-900}
    # end-to-end: an ssh-enabled guest runs the demo chain; `qperf record` samples it by name from the host
    boot=${2:-1}; port=${QPERF_SSH_PORT:-22301}
    build > "$W/out/build-record.log" 2>&1 || { cat "$W/out/build-record.log"; exit 1; }
    mkdir -p "$W/ssh" "$W/sysroot/data/var"; ln -sfn "$W/bin" "$W/sysroot/data/var/qperf"
    [ -f "$W/ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C qperf-test -f "$W/ssh/id_ed25519"
    vm="$W/vm-record"; mkdir -p "$vm/local/snippets"; log="$W/out/serial-record-boot$boot.txt"
    { for f in qd_client qd_gateway qd_worker qd_sensor qd_reader busy; do echo "[perms=755] var/qperf/$f = $W/bin/$f"; done; } > "$vm/local/snippets/data_files.custom"
    # QPERF_DEMO=zstd: third-party open-source software instead of the project's demo: zstd, built unmodified from
    # its upstream release by check/build-zstd.sh (stripped on the target; the host keeps the unstripped copy)
    if [ "${QPERF_DEMO:-}" = zstd ]; then
      [ -x "$W/oss/zstd.strip" ] && [ -x "$W/oss/datagen" ] || { echo "run check/build-zstd.sh first"; exit 1; }
      { echo "[perms=755] var/oss/zstd = $W/oss/zstd.strip"; echo "[perms=755] var/oss/datagen = $W/oss/datagen"; } >> "$vm/local/snippets/data_files.custom"
      ln -sfn "$W/oss" "$W/sysroot/data/var/oss"
    fi
    # QPERF_NONROOT=1: the demo runs as uid 1000 (its servers get only pathspace, to register their names) and
    # qperf samples it as uid 1000 with uid-limited abilities
    PROCS=qd_client,qd_gateway,qd_worker; [ "${QPERF_DEMO:-}" = rm ] && PROCS=qd_reader,qd_sensor,qd_worker
    [ "${QPERF_DEMO:-}" = zstd ] && PROCS=zstd
    if [ -n "${QPERF_NONROOT:-}" ]; then RUNAS="on -u 1000:1000"; SRVAB="-A nonroot,allow,pathspace"; ASU="--as-user 1000"; else RUNAS=""; SRVAB=""; ASU=""; fi
    if [ "${QPERF_DEMO:-}" = zstd ]; then
      # compress the same generated input with 4 worker threads, over and over (the guest is shut down after); one
      # priority below the ssh server (10), so a fully busy guest still answers `qperf record`
      { echo "/data/var/oss/datagen -g${QPERF_ZSTD_MB:-64}M -s1 > /dev/shmem/zin"
        echo "( while :; do on -p 9 $RUNAS /data/var/oss/zstd -q -f -T4 -${QPERF_ZSTD_LEVEL:-19} /dev/shmem/zin -o /dev/shmem/zin.zst; done ) > /dev/null 2>&1 &"
        echo "sleep 1"; echo "echo DEMO-READY"; } > "$vm/local/snippets/post_start.custom"
    else
    {
      echo "$RUNAS $SRVAB /data/var/qperf/qd_worker $DS 2 /dev/shmem/gtw.txt > /dev/null &"
      # non-root arm: one program as root, which the uid-1000 sampler must not be able to read (negative control)
      # (priority 1: it only has to exist; at the ssh server's priority it slowed every ssh connection so much
      # that the demo had ended before qps started)
      [ -n "${QPERF_NONROOT:-}" ] && echo "on -p 1 /data/var/qperf/busy 1 $DS > /dev/null &"
      # QPERF_DEMO_SLOW=1: qd_sensor keeps the device attribute lock for the whole read (the "before" picture)
      HL=""; [ -n "${QPERF_DEMO_SLOW:-}" ] && HL="QD_HOLD_LOCK=1 "
      if [ "${QPERF_DEMO:-}" = rm ]; then echo "$HL$RUNAS $SRVAB /data/var/qperf/qd_sensor $DS 3 /dev/shmem/gtg.txt > /dev/null &"
      else echo "$RUNAS $SRVAB /data/var/qperf/qd_gateway $DS 3 /dev/shmem/gtg.txt > /dev/null &"; fi
      echo "sleep 1"
      if [ "${QPERF_DEMO:-}" = rm ]; then echo "$RUNAS /data/var/qperf/qd_reader $((DS-10)) 10,10,30 > /dev/null &"
      else echo "$RUNAS /data/var/qperf/qd_client $((DS-10)) 10,10,30 50 > /dev/null &"; fi
      echo "echo DEMO-READY"
    } > "$vm/local/snippets/post_start.custom"
    fi
    ( cd "$vm" && mkqnximage --type=qemu --arch=$ARCH --ssh-ident="$W/ssh/id_ed25519.pub" --noprompt --build > "$vm/build.log" 2>&1 ) \
      || { echo "image build failed"; tail -20 "$vm/build.log"; exit 1; }
    if [ "$mode" = film ]; then
      echo "QNX 8.0 guest with the demo ($PROCS) for ${DS}s; console below (log in as root)."
      echo "Second terminal:  cd $REPO && ./qperf record --target root@127.0.0.1:$port --key $W/ssh/id_ed25519 \\"
      echo "    --ssh-option StrictHostKeyChecking=no --ssh-option UserKnownHostsFile=/dev/null -p $PROCS -d 10 \\"
      echo "    --bin $W/bin --sysroot $W/sysroot --sysroot $TLIB --collapse-system -o report.html"
      echo "Quit the guest with:  shutdown -b   (or Ctrl-A X)"
      # shellcheck disable=SC2046
      cd "$vm" && exec $QEMU_BIN $(qemu_machine) -m 1G -no-reboot \
        $(qemu_devices "user,id=net0,hostfwd=tcp:127.0.0.1:$port-:22" "$MACBASE:30") \
        -kernel output/ifs.bin -nographic
    fi
    rm -f "$log"
    echo "record boot $boot: start $(date -u +%H:%M:%SZ), qemus before: $(pgrep -c qemu-system || true)"
    VMMEM=1G; [ "${QPERF_DEMO:-}" = zstd ] && VMMEM=2G      # zstd: its input file and buffers live in RAM
    # shellcheck disable=SC2046
    ( cd "$vm" && exec timeout 240 $QEMU_BIN $(qemu_machine) -m $VMMEM -no-reboot \
        $(qemu_devices "user,id=net0,hostfwd=tcp:127.0.0.1:$port-:22" "$MACBASE:2$boot") \
        -kernel output/ifs.bin -nographic -serial file:"$log" -monitor none < /dev/null > /dev/null 2>&1 ) &
    qp=$!; ok=""
    trap "pkill -f 'serial file:$log' 2>/dev/null" EXIT; trap "pkill -f 'serial file:$log' 2>/dev/null; exit 130" INT TERM
    for _ in $(seq 1 60); do sleep 2; grep -q DEMO-READY "$log" 2>/dev/null && { ok=1; break; }; kill -0 $qp 2>/dev/null || break; done
    rc=1; stop="demo never became ready"
    if [ -n "$ok" ]; then
      for _ in $(seq 1 15); do ssh -p $port -i "$W/ssh/id_ed25519" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
          -o BatchMode=yes -o ConnectTimeout=5 root@127.0.0.1 true 2>/dev/null && break; sleep 2; done
      ( cd "$REPO/host" && python3 -m qperf record --target root@127.0.0.1:$port --key "$W/ssh/id_ed25519" \
          --ssh-option StrictHostKeyChecking=no --ssh-option UserKnownHostsFile=/dev/null \
          -p "$PROCS" -d 8 $ASU --bin "$W/bin" --traceparser "$TLIB/usr/lib/libtraceparser.so.1" \
          --sysroot "$W/sysroot" --sysroot "$TLIB" -o "$W/out/record-boot$boot.html" \
          --folded "$W/out/record-boot$boot.folded" --keep "$W/out/record-boot$boot" --title "demo chain" ) 2>&1 | tee "$W/out/result-record-boot$boot.txt"
      rc=${PIPESTATUS[0]}; stop="finished (record rc=$rc)"
      # the demos must show the join itself, not only a clean exit: at least one message seam in the folded stacks
      if [ "$rc" = 0 ] && [ "${QPERF_DEMO:-}" != zstd ] && ! grep -q "\[MsgSend → " "$W/out/record-boot$boot.folded" 2>/dev/null; then
        rc=1; stop="finished, but no message seam in the recording (join failed)"; fi
      if [ "$rc" = 0 ] && [ -n "${QPERF_NONROOT:-}" ]; then
        # negative control: as uid 1000, recording the root-owned busy must be refused
        ( cd "$REPO/host" && python3 -m qperf record --target root@127.0.0.1:$port --key "$W/ssh/id_ed25519"             --ssh-option StrictHostKeyChecking=no --ssh-option UserKnownHostsFile=/dev/null             -p busy -d 1 $ASU --bin "$W/bin" --traceparser "$TLIB/usr/lib/libtraceparser.so.1"             --sysroot "$W/sysroot" -o "$W/out/record-boot$boot-negative.html" ) > "$W/out/result-record-boot$boot-negative.txt" 2>&1
        nrc=$?
        if [ "$nrc" = 0 ]; then rc=1; stop="finished, but the non-root sampler could read a root-owned process (negative control)"
        else echo "non-root negative control: recording a root-owned process was refused (rc $nrc) -> PASS"; fi
      fi
      ssh -p $port -i "$W/ssh/id_ed25519" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes root@127.0.0.1 'shutdown -b' > /dev/null 2>&1 || true
    fi
    for _ in 1 2 3 4 5; do kill -0 $qp 2>/dev/null || break; sleep 2; done
    kill -0 $qp 2>/dev/null && { pkill -f "serial file:$log"; stop="$stop; qemu stopped by PID"; }
    echo "record boot $boot: STOP REASON: $stop"
    exit "$rc"
    ;;
  all|quick)
    # all: every gate on its required boots (about 50 min); quick: one boot of the main checks (about 10 min)
    self="$HERE/check.sh"; sum="$W/out/summary-$1-$(date -u +%Y%m%dT%H%M%SZ).txt"; fails=0
    trap 'echo "interrupted"; exit 130' INT TERM
    run() { local label=$1; shift; echo "=== $label"; if "$@" > "$W/out/last.txt" 2>&1; then r=PASS; else r=FAIL; fails=$((fails+1)); fi
            tail -12 "$W/out/last.txt"; printf '%-34s %s\n' "$label" "$r" >> "$sum"; }
    : > "$sum"
    if [ "$1" = all ]; then
      run "q1 (sampler, 600 s run)" bash "$self" q1 1 "${QPERF_LONG:-600}"
      for b in 1 2 3; do run "join boot $b" bash "$self" join "$b" 8; done
      for b in 1 2 3; do run "join-rm boot $b" bash "$self" join-rm "$b" 8; done
      for n in 1 2; do for b in 1 2 3; do run "bias ${n} vCPU boot $b" env SMP=$n bash "$self" bias "$b"; done; done
      for b in 1 2 3; do run "accuracy boot $b" bash "$self" accuracy "$b"; done
      run "record (root)" bash "$self" record 1
      run "record (non-root)" env QPERF_NONROOT=1 bash "$self" record 2
      run "record (resource manager)" env QPERF_DEMO=rm bash "$self" record 3
      if command -v qemu-system-aarch64 > /dev/null; then   # aarch64 (QEMU virt, full emulation)
        for b in 1 2 3; do run "aarch64 accuracy boot $b" env QPERF_ARCH=aarch64le bash "$self" accuracy "$b"; done
        # full emulation is slower: a 16 s traffic window keeps the per-hop sample count above the band on a busy host
        for b in 1 2 3; do run "aarch64 join-rm boot $b" env QPERF_ARCH=aarch64le bash "$self" join-rm "$b" 16; done
        run "aarch64 record (resource manager)" env QPERF_ARCH=aarch64le QPERF_DEMO=rm bash "$self" record 4
      fi
    else
      run "q1 (sampler, 60 s run)" bash "$self" q1 1 60
      run "join" bash "$self" join 1 8
      run "accuracy" bash "$self" accuracy 1
      run "record (root)" bash "$self" record 1
    fi
    echo; echo "SUMMARY ($sum):"; cat "$sum"
    [ $fails -eq 0 ] && echo "ALL PASS" || echo "$fails FAILED"
    exit $fails
    ;;
  *) echo "usage: $0 build | quick | all | q1 [boot] [long_seconds] | join [boot] [seconds] | join-rm [boot] [seconds] | [SMP=n] bias [boot] | accuracy [boot] | [QPERF_NONROOT=1] [QPERF_DEMO=rm [QPERF_DEMO_SLOW=1] | QPERF_DEMO=zstd] record [boot] | [QPERF_DEMO=rm [QPERF_DEMO_SLOW=1]] film"; exit 2 ;;
esac
