#!/bin/sh
# Observe the queue kernel's write requests and releases on the same monotonic
# clock as frames.jsonl. This script never changes the capture or HDMI route.
set -eu
dir=${1:?expected trial evidence directory}
[ -d "$dir" ]
t=/sys/kernel/tracing
group=night_arc_slots_$$
instance=$t/instances/$group
if [ "${3:-}" = audit ]; then
    # The daily owner has released the IRQ and the trial has yet to request it.
    filter='name == "vdin0_wr_done"'
    identity=name=vdin0_wr_done
else
    irq=
    for file in /sys/kernel/irq/*/actions; do
        if grep -qw vdin0_wr_done "$file"; then
            [ -z "$irq" ] || exit 1
            irq=${file%/actions}
            irq=${irq##*/}
        fi
    done
    [ -n "$irq" ]
    filter="irq == $irq"
    identity="irq=$irq"
fi
grep -qw vdin_nac_queue_pop /proc/kallsyms
owned=''
mkdir "$instance"
cleanup() {
    echo 0 > "$instance/tracing_on"
    rmdir "$instance"
    for event in $owned; do echo "-:$group/$event" >> "$t/kprobe_events"; done
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
echo 0 > "$instance/tracing_on"
echo mono > "$instance/trace_clock"
echo 2048 > "$instance/buffer_size_kb"
add() {
    name=$1; shift
    echo "p:$group/$name $*" >> "$t/kprobe_events"
    owned="$name $owned"
    echo 1 > "$instance/events/$group/$name/enable"
}
add request vdin_frame_write_ctrl_set 'slot=+0(%x1):u32 desc=%x1:x64 dev=%x0:x64 rdma=%x2:u8'
add publish provider_vf_put 'slot=+0(%x0):u32 desc=%x0:x64'
add put vdin_vf_put 'slot=+0(%x0):u32 desc=%x0:x64'
event=$instance/events/irq/irq_handler_entry
echo "$filter" > "$event/filter"
echo 1 > "$event/enable"
if [ "${3:-}" = audit ] && grep -qw arc_wr_sample /proc/kallsyms; then
    echo "p:$group/qualified arc_wr_sample dev=%x0:x64 stage=+0(%x1):string" >> "$t/kprobe_events"
    owned="qualified $owned"
    q="$instance/events/$group/qualified"
    echo 'stage == "irq_checked"' > "$q/filter"
    echo 1 > "$q/enable"
    touch "$dir/expect-qualified"
fi
echo 1 > "$instance/tracing_on"
printf '%s\n' "$identity" > "$dir/slot-trace-ready"
if [ "${3:-}" = audit ]; then
    # A bounded owner can end early. Stop before reading the trace buffer.
    i=0
    while [ ! -e "$dir/stop" ] && [ "$i" -lt "${2:?}" ]; do sleep .1; i=$((i+1)); done
else
    sleep "${2:-40}"
fi
echo 0 > "$instance/tracing_on"
cat "$instance/trace" > "$dir/slot-trace.tmp"
for ev in request publish put irq_handler_entry; do
    grep -q ": $ev:" "$dir/slot-trace.tmp"
done
awk '/entries-in-buffer\/entries-written:/ {split($3,a,"/"); ok=(a[1]+0>0 && a[1]==a[2])} END {exit !ok}' "$dir/slot-trace.tmp"
mv "$dir/slot-trace.tmp" "$dir/slot-trace.txt"
