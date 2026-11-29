#!/bin/bash
# alarms.sh end to end with AWS stubbed (testdata/aws): it writes every alarm testdata/alarms.names lists and none with an action (an alarm
# holds its state for the canary gate and notifies nobody), makes and subscribes no topic, drops the budget's notifications, and deletes the
# alarms' old SNS topic only when it has no subscription. ALARMS names the script under test (alarms.sh here by default).
# Run by alarms_scripts_test.go; needs bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
ALARMS=${ALARMS:-$here/alarms.sh}
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export PATH=$here/testdata:$PATH
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
# run <world setup...>: a fresh $FAKE_AWS, the world's files made by the setup words ("topic=1 0", "budget"), alarms.sh run on it.
run() {
  export FAKE_AWS=$T/aws; rm -rf "$FAKE_AWS"; mkdir -p "$FAKE_AWS"
  local w; for w in "$@"; do case $w in *=*) printf '%s' "${w#*=}" > "$FAKE_AWS/${w%%=*}" ;; *) : > "$FAKE_AWS/$w" ;; esac; done
  again
}
again() { OUT=$(bash "$ALARMS" 2>&1); RC=$?; }  # alarms.sh once more on the world as it is
calls() { cat "$FAKE_AWS/calls.log" 2>/dev/null; }
has() { calls | grep -qE -- "$1"; }
# The names of the alarms written, and the action flags any put-metric-alarm carried.
alarm_names() { python3 -I -c 'import json,sys; [print(a[a.index("--alarm-name")+1]) for a in map(json.loads, open(sys.argv[1]))]' "$FAKE_AWS/put-alarms.jsonl" 2>/dev/null | sort; }
action_flags() { python3 -I -c 'import json,sys; [print(f) for a in map(json.loads, open(sys.argv[1])) for f in a if f in ("--alarm-actions","--ok-actions","--insufficient-data-actions")]' "$FAKE_AWS/put-alarms.jsonl" 2>/dev/null; }

run                                       # no topic, no budget: the fresh account, and the rerun after the topic is gone
check $RC "alarms.sh succeeds with no topic (rc $RC)"; [ $RC = 0 ] || echo "$OUT" | tail -5 | sed 's/^/      /'
[ "$(alarm_names | wc -l)" -gt 30 ]; check $? "it writes the alarms"
[ -z "$(action_flags)" ]; check $? "no alarm is written with --alarm-actions, --ok-actions or --insufficient-data-actions (a put replaces the alarm's whole configuration, so none is cleared of its actions only if it is written without them)"
diff <(alarm_names) <(sort "$here/testdata/alarms.names") > "$T/diff"; check $? "it writes every alarm testdata/alarms.names lists (the names the base wrote), and no other"; head -5 "$T/diff" | sed 's/^/      /'
! has 'sns create-topic'; check $? "it makes no topic"
! has 'sns set-topic-attributes'; check $? "it sets no topic policy"
! has 'sns (subscribe|publish)'; check $? "it subscribes no one"
! has 'sns delete-topic'; check $? "with no topic it deletes none"
! has 'budgets create-notification'; check $? "the budget gets no notification"
has 'budgets create-budget' && ! calls | grep -q -- '--notifications-with-subscribers'; check $? "a new budget is made with no notifications"
[ ! -e "$FAKE_AWS/topic" ]; check $? "no topic exists afterwards"
! grep -qi 'subscribe' <<< "$OUT"; check $? "it prints no subscribe hint"

run "topic=0 0" budget                    # the dormant topic and the budget that published to it
check $RC "alarms.sh succeeds with an empty topic (rc $RC)"
has 'sns delete-topic .*superci-pull-alarms'; check $? "a topic with no confirmed and no pending subscription is deleted"
[ ! -e "$FAKE_AWS/topic" ]; check $? "and it is gone"
[ -z "$(action_flags)" ] && [ "$(alarm_names | wc -l)" = "$(wc -l < "$here/testdata/alarms.names")" ]; check $? "with the topic present the alarms are the same and carry no action"
! has 'sns create-topic' && ! has 'sns set-topic-attributes'; check $? "with the topic present it still makes none and sets no policy"
has 'budgets update-budget' && has 'budgets delete-notification .*Threshold=80,' && has 'budgets delete-notification .*Threshold=100,'; check $? "an existing budget loses its 80% and 100% notifications"
! has 'budgets create-notification'; check $? "and gets none"
n=$(calls | grep -n 'budgets delete-notification' | tail -1 | cut -d: -f1); d=$(calls | grep -n 'sns delete-topic' | head -1 | cut -d: -f1)
[ -n "$n" ] && [ -n "$d" ] && [ "$n" -lt "$d" ]; check $? "the budget's notifications are deleted before the topic they published to"

for subs in "1 0" "0 1" "2 3"; do
  run "topic=$subs" budget
  check $RC "alarms.sh succeeds with a topic that has subscriptions '$subs' (rc $RC)"
  ! has 'sns delete-topic'; check $? "a topic with subscriptions '$subs' (confirmed, pending) is not deleted"
  [ -e "$FAKE_AWS/topic" ]; check $? "and it is still there"
  grep -q 'superci-pull-alarms left in place' <<< "$OUT"; check $? "and a line names it"
  [ -z "$(action_flags)" ] && ! has 'sns create-topic'; check $? "its alarms still carry no action, and it is not made again"
done

run "topic=0 0" topic-denied budget
[ $RC != 0 ] && ! has 'sns delete-topic' && grep -q 'could not read the topic' <<< "$OUT"; check $? "a topic whose subscriptions cannot be read (AuthorizationError) is neither deleted nor taken for absent (rc $RC)"

run "topic=0 0" budget; again             # the rerun of the run above, now with no topic
[ $RC = 0 ] && [ "$(calls | grep -c 'sns delete-topic')" = 1 ]; check $? "the rerun after the delete is a no-op for the topic (one delete in all)"

run "polling-azs=us-east-1a"
[ $RC != 0 ] && [ ! -s "$FAKE_AWS/put-alarms.jsonl" ] && ! has 'sns delete-topic'; check $? "the identity alarms' refusal still stops it before any alarm or topic step (rc $RC)"
exit $failed
