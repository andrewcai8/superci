# Sourced by every script an operator runs that calls AWS (pull/deploy, pull/cache/deploy, pull/tools/disk): the one place that
# says which account they may act in, and the one check of it. An operator's shell may export keys of another account
# (a workstation's production keys: AWS_ACCESS_KEY_ID in the environment beats AWS_PROFILE, so `AWS_PROFILE=ci-runners` alone
# proves nothing), so each such script calls `require_ci_runners` before its first other AWS call and nothing else decides
# which account it acts in. The Python tools call the same check (tools/timeline/timeline.py's require_ci_runners).
#
#   . "$here/account-lib.sh"; A="aws --profile ci-runners"; require_ci_runners
#
# require_ci_runners [aws command words...]
#   Runs `aws sts get-caller-identity` through the caller's own invocation (the words given, else $A, else plain `aws`), so the
#   profile and region the script is about to use are the ones checked. Any account but ci-runners, or no answer, prints
#   "refusing: account <it or none> is not ci-runners (<ci-runners>)" on stderr (never a key) and exits non-zero.
#   Scripts that run on a machine under its instance role (boot, user data, image setup, systemd units, canaryd) do not source
#   this: pull/deploy/account_guard_test.py lists each with the reason.
#
# without_aws_env <command words...>
#   Runs a child with every AWS_* variable removed from ITS environment (this shell keeps them: they are the source of the ci-runners
#   profile, so `$A` needs them). The rule for an entry point: AWS is reached only as `aws --profile ci-runners` (A), and any child that
#   could read credentials itself (go, crane, python3, a binary built here, a repo script that is not an entry point) runs under this,
#   so a workstation's production keys never reach it. pull/deploy/account_guard_test.py (Structure) fails an entry point that does
#   otherwise. A child that needs AWS gets credentials exported from the checked profile (`$A configure export-credentials`), not these.
#   Its Python twin is timeline.without_aws_env().
#
# The account's number is pull/config.json's "account", written here once; account_guard_test.py checks they agree and that no
# other script holds an identity check.
CI_RUNNERS_ACCOUNT=243891825325

require_ci_runners() {
  local got
  # shellcheck disable=SC2086 # the aws invocation is words: `aws --profile ci-runners --region us-east-1`
  if [ $# -gt 0 ]; then got=$("$@" sts get-caller-identity --query Account --output text 2> /dev/null) || got=""
  else got=$(${A:-aws} sts get-caller-identity --query Account --output text 2> /dev/null) || got=""; fi
  [ "$got" = "$CI_RUNNERS_ACCOUNT" ] || { echo "refusing: account ${got:-none} is not ci-runners ($CI_RUNNERS_ACCOUNT)" >&2; exit "${CI_RUNNERS_EXIT:-1}"; }
}

without_aws_env() {
  local v u=()
  for v in $(compgen -e); do case $v in AWS_*) u+=(-u "$v") ;; esac; done
  env ${u[@]+"${u[@]}"} "$@"
}
