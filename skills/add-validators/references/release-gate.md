# Release gate for dev.yml / release.yml

start-kmp's current templates already contain this job. For a project generated before, add it to
each distribution workflow and add `needs: verify-quality` to every existing job. Use
`REQUIRE_MAIN: "true"` in `release.yml` (the released commit must be on `main`) and `"false"` in
`dev.yml`.

```yaml
  verify-quality:
    name: Quality gate passed for this commit
    runs-on: ubuntu-latest
    timeout-minutes: 100
    permissions:
      actions: read
      contents: read
    steps:
      - name: Wait for the "Quality gate" of the push CI run on this exact commit
        env:
          GH_TOKEN: ${{ github.token }}
          SHA: ${{ github.sha }}
          REQUIRE_MAIN: "true"
        run: |
          if [ "$REQUIRE_MAIN" = true ]; then
            status=$(gh api "repos/$GITHUB_REPOSITORY/compare/main...$SHA" --jq .status)
            case "$status" in identical|behind) ;; *) echo "::error::$SHA is not on main ($status): release only commits that went through main"; exit 1;; esac
          fi
          # Only CI runs triggered by a push count: a pull_request run can carry a rewritten ci.yml, and a manual
          # (workflow_dispatch) run must not turn a red push gate green.
          for i in $(seq 1 180); do
            run=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs?head_sha=$SHA&event=push&per_page=100" \
              --jq '[.workflow_runs[] | select(.path == ".github/workflows/ci.yml")] | sort_by(.run_started_at) | last | .id // ""')
            conclusion=""
            if [ -n "$run" ]; then
              conclusion=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/jobs?per_page=100" \
                --jq '[.jobs[] | select(.name == "Quality gate")] | last | .conclusion // ""')
            fi
            case "$conclusion" in
              success) echo "Quality gate passed for $SHA (push run $run)"; exit 0 ;;
              failure|cancelled|timed_out|action_required|skipped|neutral|stale) echo "::error::Quality gate is $conclusion for $SHA (push run $run)"; exit 1 ;;
            esac
            sleep 30
          done
          echo "::error::Timed out waiting for the Quality gate on $SHA"; exit 1
```

Why: the check must belong to the exact SHA that ships. A green pull request says nothing about the
merge commit or a tag pushed later. The job doesn't rerun the suite; it reads the result CI already
produced. CD keeps running on GitHub-hosted runners, so signing secrets never reach the self-hosted
quality runner. Protect `v*` tags and the release environments as well.
