# Repository instructions

## Pull requests and issues

Every fix or feature branch MUST have a GitHub issue describing the problem and
expected behavior; create one before starting work if none exists. Reference it in
the PR description with `Closes #N`. Feature PRs merge into candidate branches, where
GitHub does not close issues, so the candidate's promotion PR to `main` MUST repeat
a `Closes #N` line for every fully resolved issue.
