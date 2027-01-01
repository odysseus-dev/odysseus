[Moby's default seccomp profile](https://github.com/moby/profiles/blob/8c7b0d245fcc96dcb12ded02e1c2a976933cda90/seccomp/default.json) is distributed under the [Apache License 2.0](moby-LICENSE). The source used here was Git blob `9c0fcd1c2ab524e1044af172b003b8b5563388f5`.

`chromium-seccomp.json` adds one rule for Chromium user namespaces as described in [Playwright's Docker guide](https://playwright.dev/docs/docker). It allows clone, setns and unshare in the worker container. Other services keep the engine's default profile.
