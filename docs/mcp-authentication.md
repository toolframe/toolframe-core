# MCP authentication

MCP uses an independent access policy. Existing applications default to public
MCP. Enable `toolframe-mcp-auth` with the SQLite provider, then use **MCP keys**
in Dashboard Auth to create a named key, select business permissions and optional
expiry, and explicitly choose **protected** MCP access. Creating or revoking a
key never changes access policy. Public mode grants anonymous business access
and ignores external authorization
headers, preserving existing clients. Key grants are enforced in protected mode.

```toml
[mcp_access]
mode = "protected"
auth_provider = "mcp-auth"

[plugins.mcp-auth]
source = "pypi:toolframe-mcp-auth>=0.3.1"
enabled = true
```

The package requirement selects a compatible published version on first install.
During local development, use the plugin checkout's absolute path. Apply reviewed TOML edits with
`toolframe apply`; the Dashboard policy control uses a revision-checked edit.
The feature does not silently add a plugin to existing applications or templates.

## Using a key

Each key uses 32 random bytes (256 bits), encoded as `tf_mcp_` plus 43 URL-safe
characters. Copy the 50-character key when it is shown: it cannot be retrieved
again. Configure the client with the public application's `/mcp` URL and send
`Authorization: Bearer <key>` on every HTTP request. Use HTTPS for remote access.
This path supports clients with preconfigured bearer tokens/custom headers.
For OAuth discovery and browser authorization, install the shared OIDC plugin;
see [OIDC authentication](oidc-authentication.md). Keys and delegated OAuth tokens
coexist in protected mode, with independent revocation.

Issue one key per client. Rotation is creating a replacement, updating the client,
then revoking the old key. Expired/revoked keys cannot be restored. There is no
refresh token or user-supplied key. Existing keys do not automatically acquire
new business scopes.

## Inspect and call tools from the CLI

The native launcher selects a separate client environment on the first
`mcp` command. For a direct wheel installation, install the matching
`toolframe-core[mcp]` extra and use `toolframe-core` in place of `toolframe`.
The base Core environment does not need a client or a server provider.
Keep the selected application running on loopback or a wildcard address.

```sh
toolframe --home ./my-app mcp list --json
toolframe --home ./my-app mcp describe entry-register__list_entries --json
printf '%s\n' '{"limit":5}' | toolframe --home ./my-app mcp call entry-register__list_entries --stdin --json
```

Each invocation reads the running endpoint and opens a fresh Streamable HTTP
connection to `/mcp`. Run `list` again after a reload. Discovery follows
pagination. Describe and call require an exact name visible to this identity.
Inspect the input schema first. A call may write data.

Leave `TOOLFRAME_MCP_KEY` unset for public access. For protected access, inject
an existing key from your secret manager into this variable for the CLI process
only. Keep it out of command arguments and shell history. The CLI neither
issues keys nor uses the management token. A management context report cannot
predict a key's tool list.

With `--json`, read one JSON object from stdout even on request failure.
`list` returns `tools`, `describe` returns a descriptor, and successful calls
preserve `content` and any `structuredContent`. Component metadata is omitted.
An `error.code` of `invalid_input` exits with 2. Connection failures
(`connection_error`), rejected credentials (`mcp_authentication`), hidden or
unknown tools (`mcp_tool_unavailable`) and tool failures (`mcp_tool_failed`)
exit with 4. Use `--timeout SECONDS` to change the 30-second deadline.
The CLI sends a tool call at most once. If `error.details.outcome_unknown` is
true, inspect the application's data or receipts before initiating another call.

## Administration and storage

Local Control and the management token retain their management authority.
Remote password administrators need `system.auth.mcp_keys`. Issuance, listing
and revocation are limited to grants within that administrator's own business
scopes and expiry; changing policy requires `system.settings.manage`.
Names identify grants/clients rather than user accounts. Issued keys are independent
of their creator; revoking a creator's password does not revoke its issued keys.

The protected core API is `POST /_toolframe/v1/mcp-auth/{action}`, where action is
`catalog`, `create`, `list`, `revoke` or `policy`. Create accepts `label`, `scopes`
and nullable `expires_at` (UTC Unix seconds) and returns `{key, token}` once. List
returns `{keys}` containing safe metadata; revoke accepts `{id}`. Policy accepts
`mode` and `expected_revision`. All responses disable caching. Keys cannot call
these management APIs or sign into the Dashboard.

The plugin owns its managed SQLite store. It saves SHA-256 digests, record IDs,
labels, business scopes, creator references, creation/expiry/revocation timestamps
and last use. Secrets and digests are excluded from metadata responses. Core
does not persist credential operations in the configuration/operation journal.
Back up the plugin's consistent managed store with the application's other data.

## Admission and failures

Core validates the external bearer key and exchanges it for an opaque, in-memory
request credential bound to the active MCP provider instance and current MCP
policy. The private MCP listener accepts only that credential, resolves it
through core, and carries it back in resource callbacks. External context headers
are stripped. Contexts are removed when their HTTP request/stream finishes.

Core filters tools, resources and prompts by the current catalog and caller.
A UI and its linked tool both require the union of the UI, tool and method
scopes. Every read, prompt request and tool call checks the active provider
generation, catalog epoch, binding, scopes, expiry and revocation again.
Static content follows the same path. Dynamic reads and prompts require
read-only business methods. Nested service calls inherit that principal. Successful admissions
update last use; authentication, listing and denied calls do not. Already admitted
roots finish. Stateful legacy MCP sessions bind to the key record and cannot be
used by a different key; every GET, POST and DELETE still authenticates.

Missing/invalid/expired/revoked keys return HTTP 401 with a Bearer challenge.
Missing tool permissions reject the call before its business method executes.
Protected mode with no keys stays closed. A missing, disabled, reloading or failed
auth provider returns 503 and never switches MCP to public. Loopback MCP clients
also require keys. Changing policy invalidates requests admitted under the previous
policy. Only an explicit operator policy change opens public MCP.

Dashboard public fallback, public business APIs and llms documents retain their
separate access policies. MCP bearer protection does not protect those entrances.

## Verification

`tests/test_mcp_auth.py` exercises real packaged workers, real FastMCP clients,
legacy session binding, direct-listener rejection, core scope enforcement,
delegation, expiry/revocation, failure, reload and complete host restart. The new
plugin's tests exercise storage and credential invariants; Dashboard Auth's
`tests/test_mcp_page.py` covers generation, one-time display, errors and revocation.
