# The Action's lockfile (or --dist) check: action.yml's "Run wheelgap" step runs this file with
# `bash -eo pipefail`, as GitHub runs a `run:` block, with the inputs in WHEELGAP_* variables.
# WHEELGAP_ARGS is deliberately unquoted below so it splits into separate arguments.
set +e
fail() { echo "::error::wheelgap: $1"; exit 2; }
dist=$WHEELGAP_DIST
case "$dist" in
  -* | /* | .. | ../* | */.. | */../*) fail "dist must be a folder in the checkout, such as dist" ;;
esac
if [ -n "$dist" ] && [ ! -d "$dist" ]; then
  fail "dist isn't a folder in the checkout; the build step (uv build or python -m build) should make it"
fi
# --github-annotations marks each gap on its lockfile line in the PR diff. It goes first, like the summary
# run's flags, so a `--` in args can't turn it into a package name; but `diff` must stay the first argument
# to run `wheelgap diff`, which has no annotations. --dist has no input file to annotate either.
set -- $WHEELGAP_ARGS
annotate=--github-annotations
[ "${1:-}" = diff ] && annotate=
if [ -n "$dist" ]; then
  set -- --dist "$dist" "$@"
  annotate=
fi
pipx run --spec "$GITHUB_ACTION_PATH" wheelgap $annotate "$@"
code=$?
# The summary is a second, never-failing run; the step's result is the real run's exit code.
# Exit code 2 means bad input, which the log above already explains. The extra flags go first
# so a `--` in args can't turn them into package names, and only a real Markdown report is
# appended (not help, --version or --list-targets output).
if [ "$WHEELGAP_SUMMARY" = "true" ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ "$code" -le 1 ]; then
  report=$(pipx run --spec "$GITHUB_ACTION_PATH" wheelgap --markdown --no-quiet --exit-zero "$@" 2>/dev/null) \
    && [[ "$report" == "### wheelgap"* ]] && printf '%s\n' "$report" >> "$GITHUB_STEP_SUMMARY"
fi
exit "$code"
