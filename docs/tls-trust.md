# Outbound HTTPS trust

Odysseus uses both Python package CA bundles and system trust. HTTPX uses certifi by default; the guarded web/PDF fetcher and webhook delivery explicitly use Python's system SSL context. A configured `LLM_CA_BUNDLE` adds certificates to system trust for model API calls, including configured image model endpoints. Downloads from image URLs use default certificate trust. Upgrading certifi alone cannot repair every outbound HTTPS path.

For the October 2026 eMudhra incident, use certifi 2026.10.23 or newer, pip 26.2.2 or newer, and uv 0.13.5 or newer wherever uv is used. Pip has its own vendored certifi and also loads system roots. Update the operating system's certificate package separately. See the [Python security announcement](https://discuss.python.org/t/109576) and [incident details](https://emudhra.we-have-a-problem.com/).

Before other pip installs, bootstrap the selected environment with the integrity-pinned wheels:

```sh
python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
python -m pip install -r requirements.txt
```

The pinned bootstrap protects package integrity even when the old installer's certificate bundle is affected. It is not an operating-system trust-store update. Native Windows/macOS trust and command-line OpenSSL PEM stores may differ; follow the platform vendor's remediation for every store in use. Restart Odysseus and its subprocesses after updating trust.

On Linux/OpenSSL deployments, inspect both the effective CA file and hashed CA directory, plus the two Python bundles:

```sh
python scripts/check_ca_trust.py --system --python --overrides --verbose
```

Explicit PEM bundles can also be passed as positional arguments. The check rejects the four published root fingerprints, all sixteen published intermediate certificates (including their cross-signs), the cross-signed G3 issuer in the published test chains, and malformed/empty bundles. Checking intermediates matters because adding one as a custom trust anchor can restore an affected chain even after its roots have been removed.

`--overrides` checks every nonempty `LLM_CA_BUNDLE`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `PIP_CERT`, `NODE_EXTRA_CA_CERTS` and `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH` setting in the checker's process environment, including configured fallback settings. Requests/pip hashed-directory overrides are inspected too; `--system` covers `SSL_CERT_DIR`. Run with the application's environment and filesystem access. The script does not load `.env` or application configuration files; pass any CA paths configured only there explicitly, for example `python scripts/check_ca_trust.py --system --python /path/to/private-ca.pem`. Missing or invalid configured files fail the check. Selecting only `--overrides` with no configured paths also fails instead of reporting that stores were validated.

`--verbose` reports the Python executable/prefix, user home, effective UID/GID where available, and resolved CA paths, including bundles selected from user-installed packages. Compare these with the running application's identity and interpreter. It does not dump environment variables or credentials.

This is an offline inventory check of known certificate fingerprints. It does not modify stores, reject requests at runtime, model native OS revocation, or detect arbitrary reissued certificates sharing the compromised keys. Chromium's policy separately matches public keys. Check mounted or replaced CA files again after deployment, remove affected trust through the owning platform/client configuration, and restart clients that cache SSL contexts. A passing build cannot validate custom files introduced later.

Both Docker build stages use Python 3.14.10, refresh system CA certificates and explicit Debian base security packages, and bootstrap pip/certifi before dependency installation. The build fails if known affected CA certificates remain. Node uses the corrected system store through `--use-openssl-ca`. Python gRPC uses that same PEM file through `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`; updating certifi alone does not replace gRPC's independent wheel bundle. After dependency installation, the image checks gRPC's selected file as well. An explicit gRPC override must be readable and free of known affected CA certificates. [grpcio 1.84.1](https://github.com/grpc/grpc/releases/tag/v1.84.1) includes the upstream root-bundle correction and is the application minimum. Retain the checked override as a consistent image trust selection; older persisted Python environments and explicit client roots still need independent checks.

The image bundles Docker CLI [29.10.2](https://github.com/docker/cli/releases/tag/v29.10.2), built with [Go 1.27.5](https://go.dev/doc/devel/release#go1.27) and verified against Docker's published per-architecture SHA-256 checksums. Cookbook uses this client for optional Docker operations. Default Compose leaves the host socket unmounted. Local daemon access requires the explicit [host-Docker overlay](../docker/host-docker.yml), which normally connects over a Unix socket. Track the host daemon and other containers' clients and trust stores separately.

Chromium uses a separate trust store. The Docker image installs a managed `CADistrustedCertificates` policy for the eight compromised intermediate public keys, covering their cross-signs without depending on background revocation updates. It adds no trusted certificate and does not disable certificate verification. The policy and public-certificate provenance are documented in [the browser policy note](../docker/chromium-ca-policy.md). Native browser installations and independently managed profiles require their own platform policy or vendor update; this image policy does not configure host browsers.

To replace only Odysseus in an already running Compose stack, build from the corrected checkout with a distinct local image tag. Use the same Compose files and project name as the existing deployment for every command below:

```sh
export ODYSSEUS_IMAGE="odysseus-local:ca-$(git rev-parse --short=12 HEAD)"
docker compose build --pull --no-cache odysseus
docker compose up -d --no-deps --pull never --no-build odysseus
docker image inspect --format '{{.Id}}' "$ODYSSEUS_IMAGE"
docker inspect --format '{{.Image}}' "$(docker compose ps -q odysseus)"
```

The two image IDs must match. Keep the selected `ODYSSEUS_IMAGE` in the deployment configuration for subsequent recreations. Compose can prefer the registry image when both `image` and `build` are present; the explicit pull/build flags keep this replacement on the local build. `--no-deps` leaves the existing sidecars running and is intended for an existing stack. For registry deployments, select a verified corrected immutable tag or digest. A merge to `dev` publishes `:dev`; it does not update `:latest`, which is published from `main`.

Check the standard image as its configured app account, using the image's Python interpreter and the same user-bin PATH prefix as the entrypoint:

```sh
docker compose exec -T --user 0 odysseus sh -ec '
  gosu_bin=$(command -v gosu)
  app_user=$(getent passwd "${PUID:-1000}" | cut -d: -f1)
  test -n "$app_user"
  exec "$gosu_bin" "$app_user" env PATH="/app/.local/bin:$PATH" \
    /usr/local/bin/python /app/scripts/check_ca_trust.py \
    --system --python --grpc --overrides --verbose
'
```

`gosu` selects the account's HOME and drops privileges before Python runs, so the check includes its persisted user packages. The entrypoint itself is not rerun. Plain `docker compose exec ... python` uses the image's default root user and can miss `/app/.local` packages. A custom service user, entrypoint, virtual environment or launch command requires matching that deployment's actual user, HOME and Python interpreter instead of copying the standard command unchanged. Docker exec inherits container-creation environment, not variables exported later by the app or entrypoint: reproduce any additional Python/TLS settings with exec's `--env` options, and pass CA paths configured only in application files explicitly. Confirm the verbose identity and selected paths before accepting the result.

For containers started non-root or without the SETUID/SETGID capabilities needed by `gosu`, use `docker compose exec --user UID:GID --env HOME=/actual/app/home` with the deployment's actual numeric IDs, home, PATH and interpreter instead. Do not add capabilities merely to run this check.

SearXNG is a separate HTTPS client and image; updating the Odysseus image does not patch it. Inspect its effective CA path and update or rebuild that image independently. Also inspect persisted `/app/.local` packages, remote Cookbook environments, and externally configured MCP runtimes. Image replacement does not necessarily replace those environments.

For behavioral validation, all fourteen [published test chains](https://emudhra.we-have-a-problem.com/chains.zip), including the AAA cross-signs and two chains without Certificate Transparency entries, must fail certificate verification through the effective stores. Confirm that an ordinary known-good HTTPS request still succeeds. In Chromium, confirm the managed policy is loaded at `chrome://policy` and test the incident endpoints through the actual browser path with certificate verification enabled. The PEM checker cannot inspect Chromium's policy or its active verifier. Package versions and a successful image build alone do not prove that a running deployment selects the corrected store.

## Follow-up releases

The maintained bootstrap selects certifi 2026.10.23 and pip 26.3 with verified wheel hashes. The certifi update removes the C1/C3 roots in addition to the earlier incident changes, and pip 26.3 retains the eMudhra trust fix while updating its vendored urllib3 and msgpack libraries. CI uses uv 0.13.5, which adds verifier-level rejection of the compromised intermediate keys and updated managed CPython builds. Existing virtual environments do not update automatically. See the [certifi change](https://github.com/certifi/python-certifi/commit/b60466c9f2882d9cf088943c650b0faac06c080c), [uv release](https://github.com/astral-sh/uv/releases/tag/0.13.5), and [Python security releases](https://blog.python.org/2026/10/python-3151-3149-31317/). The pinned bootstrap still replaces the selected versions exactly; preserving newer installed versions and private-mirror support remain separate maintenance.

SearXNG remains an independent trust owner. Use the [upstream-image validation and rollout instructions](searxng-trust-image.md); updating these application packages does not repair an existing sidecar. Host daemons, native browser policy, optional compiled clients and independently managed integrations require their own effective-client checks.

CPython's [intermediate-key verifier block](https://github.com/python/cpython/pull/160042) and its [3.14 backport](https://github.com/python/cpython/pull/160569) merged on October 24. They are distinct from Python 3.14.9's bundled-pip update. No released 3.14 interpreter containing that verifier change was identified when this image pin was selected; retain the corrected effective trust stores and track the subsequent security release. hf-xet's [trust fix](https://github.com/huggingface/xet-core/pull/1038) is also merged but not included in the latest published 1.7.0 release at that check. Agent-browser 0.39.2 and primp 2.0.1 are not established incident fixes for their independent native trust paths. A version bump alone does not establish that the active client uses corrected trust.

## Private certificate authorities

To trust a private or self-signed CA (an internal model or embedding endpoint, a CardDAV/CalDAV server, a self-signed Dovecot or Postfix), set `SSL_CERT_FILE` to a PEM bundle in the Odysseus process environment and restart. The pinned model, embedding and CardDAV clients and IMAP/SMTP (including STARTTLS) also accept `SSL_CERT_DIR`, a hashed directory; CalDAV reads only `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE`. Certificate and hostname checks stay on either way.

`SSL_CERT_FILE` replaces the default bundle instead of adding to it, for certifi and for OpenSSL's default store alike. Build it from the public roots plus your CA, for example `cat "$(python -m certifi)" private-ca.pem > combined.pem`, otherwise public endpoints stop verifying. Check the result with `python scripts/check_ca_trust.py --overrides`.

## Outbound proxy policy

Set operator proxy and CA variables in the actual Odysseus process environment (or explicitly pass them to the application container), not only in the host shell. Restart the application and its children after changing them.

The DNS-pinned HTTP transports used by model endpoint probes, the shared model inference client, embedding probes and embedding runtime, CardDAV, CalDAV and Miniflux use direct connections. They keep certificate and hostname verification, validate resolved addresses at connection time, and do not delegate destination DNS resolution to an ambient HTTP(S) or SOCKS proxy. `NO_PROXY` does not switch these protected clients between direct and proxy routing. The embedding and model clients retain their respective private-address policy settings; model clients also retain the explicit `LLM_CA_BUNDLE` trust override. IMAP and SMTP are direct TCP protocols, not HTTP-proxy clients.

Native image generation and editing, the built-in image MCP service, gallery provider operations and provider-result downloads use the pinned transport as well. A fixed operator-configured image-ops backend follows its explicit deployment routing. Set `EMBEDDING_URL` to identify the origin for an environment `EMBEDDING_API_KEY`. An admin-saved embedding endpoint uses the key saved with that endpoint, or sends an anonymous request if the key is blank. Clearing the override restores the startup environment settings. Restart the affected embedding consumers after changing their endpoint configuration.

Shipped RAG/memory subprocesses receive the operator's proxy configuration for trusted service and model-cache clients. The browser package launcher/cache probe and Bitwarden CLI wrappers also receive only the conventional HTTP_PROXY, HTTPS_PROXY, ALL_PROXY and NO_PROXY variables (including lowercase forms), in addition to their scoped configuration. These clients retain their own proxy and bypass semantics. This is not a general proxy grant to arbitrary MCP servers: their explicitly configured environment remains separate, and ambient database, embedding, mailbox and proxy credentials are not inherited. Avoid placing proxy passwords in tool descriptions or command arguments.

A network that requires a forward proxy even for a DNS-pinned endpoint is not transparently supported by those transports. An ordinary proxy resolves the target itself, invalidating the local address decision and potentially receiving request credentials. Do not turn verification off or globally restore environment proxy discovery to work around that. A supported proxy design would need an explicitly authorized egress service that enforces the same destination policy, or a pinned tunnel with end-to-end TLS identity verification. That architecture is a separate operator decision; this policy does not claim proxy support for every provider-specific SDK or third-party integration.

The guarded webpage fetch path (`web_fetch` and Deep Research) has one explicit exception: setting `ODYSSEUS_FETCH_PROXY` routes those fetches through an operator-chosen HTTP(S) proxy. Target hostnames then resolve at the proxy, while Odysseus still rejects non-HTTP(S) URLs, URL credentials, private IP literals, internal/localhost names, single-label hosts and numeric IPv4 forms locally before every hop. The redirect and response-body caps stay in force. This opt-in requires the proxy itself to deny private destinations after DNS resolution (for example a Squid `dst` ACL covering loopback, RFC 1918, CGNAT and link-local ranges); without that proxy-side policy, DNS rebinding could reach private addresses. It does not enable proxying for model, embedding, CardDAV or other pinned clients.
