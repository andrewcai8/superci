# Sourced by ssh.sh, dev.sh, identity.sh, build.sh and test.sh: every EC2 Instance Connect key push goes through ic_retry.
# The push (`aws ec2-instance-connect send-ssh-public-key`) is a call to a service that answers ServiceException or
# a throttle now and then (Nov 28: ServiceException "Service Failure. Please try again." after the CLI's own two
# retries failed verify-release.sh's listener check; a run a minute later passed). The CLI's own retries run inside
# the one call, so a service that stays down for longer than they last beats them.

# ic_transient <error code>: success when AWS says the same call may work if it is made again: the service failed or
# is busy (Instance Connect's ServiceException and ThrottlingException, EC2's RequestLimitExceeded, any InternalError,
# a 5xx status). Everything else (AccessDenied, InvalidArgsException, EC2InstanceNotFoundException, a key it
# refuses) is the same answer the next time, and is not retried.
ic_transient() {
  case $1 in
    ServiceException | ThrottlingException | Throttling | ThrottledException | RequestLimitExceeded | InternalError | InternalFailure | \
      InternalServerError | ServiceUnavailable | 5[0-9][0-9]) return 0 ;;
    *) return 1 ;;
  esac
}

# ic_retry <command>...: runs the push (`$A ec2-instance-connect send-ssh-public-key ...`) and, when it fails with a
# transient error, again: at most IC_TRIES (4) runs, waiting IC_BACKOFF (2) seconds before the second, and twice as
# long before each next (2, 4, 8 s: 14 s of waiting at most, short beside a release's minutes, and a service that
# stays down for longer still fails the run). Each retry says on stderr which attempt failed and its error code, never
# the key (a failure's message does not hold it, and the arguments are not printed). A permanent error, or the last
# attempt's, is the command's own stderr and exit status, so the caller's `set -e` and `||` see what they saw before.
# On success it is silent apart from what the command printed.
ic_retry() {
  local tries=${IC_TRIES:-4} delay=${IC_BACKOFF:-2} n=1 err rc code
  err=$(mktemp)
  while :; do
    "$@" 2> "$err" && rc=0 || rc=$?
    if [ "$rc" = 0 ]; then
      cat "$err" >&2; rm -f "$err"; return 0
    fi
    code=$(sed -n 's/.*An error occurred (\([A-Za-z0-9._]*\)).*/\1/p' "$err" | tail -1)
    if [ "$n" -ge "$tries" ] || ! ic_transient "$code"; then
      cat "$err" >&2; rm -f "$err"; return "$rc"
    fi
    echo "ic_retry: send-ssh-public-key attempt $n of $tries failed ($code); trying again in $delay s" >&2
    sleep "$delay"
    delay=$((delay * 2)); n=$((n + 1))
  done
}
