# Phase 4

GitHub and GitLab adapters implement the read side of `GitHosting`. An id outside the allowlist does not generate HTTP. Diffs stop at the token budget and the rest are listed as not reviewed. The reviewer profile does not include `publish_review_comment` until writes are enabled.

`agent git allow` records an integration and a repository allowance. `agent git repos` lists them. `agent review` starts a reviewer task bound to that repository and change request.

Fixtures live under `tests/contract/fixtures`. A manual smoke test against a personal repository is optional and should be recorded by the operator; CI does not call GitHub or GitLab.
