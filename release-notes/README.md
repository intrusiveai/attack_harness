# Release notes

Store reviewed user-facing notes as `v<major>.<minor>.<patch>.md` in this directory.
Candidates may omit them; final releases require them. The same exact bytes are
used for the GitHub Release body and the releases site's version-specific notes.

Generate a draft from merged PRs using `.github/release.yml`, explicitly choosing
the previous qualified release tag. Review direct commits as well as the generated
list, edit for users, and commit the final file before final candidate qualification.
The [maintainer procedure](../.github/maintainers/CANDIDATE_RELEASES.md#3-prepare-and-review-release-notes)
contains the generation and verification commands.

Explain behavior changes, fixes, and necessary upgrade steps. Omit internal release
management details. Label process-only PRs `skip-release-notes`; a version with no
user-facing changes can say so without listing internal work. Never describe
unperformed testing as qualification.

Published final notes are immutable. Retry publication using the same file at the
same tag; use a later version for corrections. Do not hand-author catalog URLs or
hashes—the publisher derives them from these bytes.
