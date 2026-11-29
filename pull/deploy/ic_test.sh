#!/bin/bash
# The EC2 Instance Connect key push of ssh.sh, dev.sh and test.sh against a fake aws (testdata/aws) that fails it as AWS
# did on Nov 28 (ServiceException, "reached max retries: 2", on the push verify-release.sh's listener check makes): a
# transient failure is tried again, a permanent one is not, the tries are bounded, each retry is logged without the
# key. build.sh's push is checked in build_test.sh, identity.sh's by identity_test.sh, verify-release.sh's in
# release_test.sh. Run by ic_script_test.go; needs bash, python3 and ssh-keygen.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export FAKE_AWS=$T/aws AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_ACCESS_KEY_ID= AWS_SECRET_ACCESS_KEY=
mkdir -p "$FAKE_AWS" "$T/bin"
ln -s "$here/testdata/aws" "$T/bin/aws"
# sleep, without sleeping: each wait is logged. ssh: logs the command it is given, takes whatever is piped to it.
printf '#!/bin/bash\necho "$*" >> "$FAKE_AWS/sleep.log"\n' > "$T/bin/sleep"
printf '#!/bin/bash\necho "${*: -1}" >> "$FAKE_AWS/ssh.log"\ncat > /dev/null\n' > "$T/bin/ssh"
chmod +x "$T/bin/sleep" "$T/bin/ssh"
export PATH=$T/bin:$PATH
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }

reset() { : > "$FAKE_AWS/calls.log"; : > "$FAKE_AWS/sleep.log"; : > "$FAKE_AWS/ssh.log"; rm -f "$FAKE_AWS/eic-fail" "$FAKE_AWS/eic-key"; }
fails() { printf '%s\n' "$@" > "$FAKE_AWS/eic-fail"; } # the next pushes fail with these codes, in order
pushes() { grep -c 'send-ssh-public-key' "$FAKE_AWS/calls.log" || true; }
sleeps() { tr '\n' ' ' < "$FAKE_AWS/sleep.log"; }
sshes() { grep -c . "$FAKE_AWS/ssh.log" || true; }
# run <command>...: the command's combined output in $out and its status in $rc, under a timeout
run() { out=$(timeout 60 "$@" 2>&1 < /dev/null); rc=$?; }
# leaks: the pushed key's body is nowhere in the output
leaks() { local body; body=$(awk '{print $2}' "$FAKE_AWS/eic-key"); [ -n "$body" ] && grep -qF -- "$body" <<< "$out"; }

# ---- ssh.sh ----
reset; run "$here/ssh.sh" true
[ $rc = 0 ] && [ "$(pushes)" = 1 ] && [ "$(sshes)" = 1 ] && [ -z "$(sleeps)" ] && ! grep -q ic_retry <<< "$out"
check $? "ssh.sh pushes the key once and runs the command when AWS answers"

reset; fails ServiceException; run "$here/ssh.sh" true
[ $rc = 0 ] && [ "$(pushes)" = 2 ] && [ "$(sshes)" = 1 ]; check $? "ssh.sh survives one ServiceException (the Nov 28 text) on the push: pushed again, then ssh ran"
grep -qF 'attempt 1 of 4 failed (ServiceException)' <<< "$out" && [ "$(sleeps)" = "2 " ]; check $? "and logged the retry with its attempt and error code, after waiting 2 s"
! leaks; check $? "and the log holds no part of the key"
[ -s "$FAKE_AWS/eic-key" ] && grep -q '^ssh-ed25519 ' "$FAKE_AWS/eic-key"; check $? "(the fake saw a real public key, so that last check looked for something)"

for code in ThrottlingException RequestLimitExceeded InternalError 503; do
  reset; fails $code; run "$here/ssh.sh" true
  [ $rc = 0 ] && [ "$(pushes)" = 2 ] && grep -qF "failed ($code)" <<< "$out"; check $? "ssh.sh tries a push again that failed with $code"
done

reset; fails ServiceException ServiceException ServiceException; run "$here/ssh.sh" true
[ $rc = 0 ] && [ "$(pushes)" = 4 ] && [ "$(sleeps)" = "2 4 8 " ] && [ "$(sshes)" = 1 ]; check $? "ssh.sh passes on the fourth push, after waits of 2, 4 and 8 s"

for code in AccessDeniedException InvalidArgsException EC2InstanceNotFoundException EC2InstanceStateInvalidException 403; do
  reset; fails $code ServiceException; run "$here/ssh.sh" true
  [ $rc != 0 ] && [ "$(pushes)" = 1 ] && [ "$(sshes)" = 0 ] && [ -z "$(sleeps)" ] && grep -qF "($code)" <<< "$out" && ! grep -q 'ic_retry' <<< "$out"
  check $? "ssh.sh does not try a push again that failed with $code: one push, its error shown, no ssh"
done

reset; fails ServiceException ServiceException ServiceException ServiceException ServiceException ServiceException; run "$here/ssh.sh" true
[ $rc != 0 ] && [ "$(pushes)" = 4 ] && [ "$(sleeps)" = "2 4 8 " ] && [ "$(sshes)" = 0 ]; check $? "ssh.sh gives up after 4 pushes and 14 s of waiting, and runs no ssh"
grep -qF 'An error occurred (ServiceException)' <<< "$out" && grep -qF 'attempt 3 of 4 failed' <<< "$out" && ! grep -qF 'attempt 4 of 4' <<< "$out"; check $? "with the last error shown and three retries logged"
! leaks; check $? "and no part of the key in that output either"

reset; fails ServiceException; run env IC_TRIES=1 "$here/ssh.sh" true
[ $rc != 0 ] && [ "$(pushes)" = 1 ]; check $? "IC_TRIES=1 makes the push a single try"

# ---- dev.sh ssh ----
reset; fails ServiceException; run "$here/dev.sh" ssh t1 true
[ $rc = 0 ] && [ "$(pushes)" = 2 ] && [ "$(sshes)" = 1 ]; check $? "dev.sh ssh survives one ServiceException on its push"
reset; fails AccessDeniedException; run "$here/dev.sh" ssh t1 true
[ $rc != 0 ] && [ "$(pushes)" = 1 ] && [ "$(sshes)" = 0 ]; check $? "and does not try a refused push again"

# ---- test.sh: its first push, on a stubbed instance ----
reset; fails ServiceException; run "$here/test.sh"
[ $rc = 0 ] && [ "$(pushes)" = 2 ] && grep -q 'terminated' <<< "$out"; check $? "test.sh survives one ServiceException on its push and terminates its instance"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'

# ---- every push is behind the retry ----
bare=$(grep -n 'send-ssh-public-key' "$here"/*.sh | grep -v '_test.sh:' | grep -v 'ic-lib.sh:' | grep -v 'ic_retry ' || true)
[ -z "$bare" ]; check $? "no script pushes a key without ic_retry"; [ -z "$bare" ] || echo "$bare" | sed 's/^/      /'
n=$(grep -l 'ic_retry ' "$here"/*.sh | grep -v '_test.sh$' | grep -v 'ic-lib.sh$' | wc -l)
m=$(grep -l 'ic-lib.sh"' "$here"/*.sh | grep -v '_test.sh$' | wc -l)
[ "$n" = 5 ] && [ "$m" = 5 ]; check $? "and the five scripts that push one source ic-lib.sh ($n use it, $m source it)"
exit $failed
