# Capture screenshots with `coban shot`

`coban shot` captures a task's local preview in headless Chromium and saves one
PNG per viewport width. Sheep and reviewers use it from their task worktree.
Çoban can call the MCP `shot` tool with an explicit task ID.

## Host setup

Install Coban with its `shot` extra and make its Playwright command available.
For a local checkout, run on the host:

```sh
uv tool install --with-executables-from playwright 'coban[shot] @ /path/to/coban'
playwright install chromium
```

The host needs bubblewrap with user and network namespace support. HTTP previews
also need `socat`. Playwright uses its managed Chromium. If it reports missing
system libraries, install the Chromium dependencies for the host distribution.
[Playwright setup](https://playwright.dev/python/docs/intro)

Add a `preview` block to the project's entry in `coban.yaml`:

```yaml
projects:
  - name: shared-ui
    path: ~/src/shared-ui
    preview:
      command: 'npm run build && npx next start -p "$PORT"'
      ready: /gallery
      env:
        NODE_ENV: production
```

Coban starts the configured command in the task worktree, gives it a free
loopback port via `PORT`, and polls `ready` for up to 90 seconds. Overlapping
captures for the same task reuse its ready preview. Coban stops it after the
last capture. The preview has access to the worktree, installed host tools,
and read-only mounts of `/etc/hosts`, `/etc/passwd`, `/etc/group` and
`/etc/nsswitch.conf` for hostname and user lookups. Bind the preview to IPv4
so the relay can reach it.
The preview runs in its own network namespace with no external network access,
so prepare project dependencies before requesting a capture. The readiness check
accepts a successful HTTP response or a redirect and follows no redirects.

Coban records stdout and stderr for the latest preview launch in
`.coban/preview-<task-id>.log` in the workspace. If the preview exits or times
out, the error includes up to 20 lines from the last 4 KiB of output, so
sandboxed sheep can read the failure in the outbox response. The error also
names the full log for host users. Chromium errors include the first line of
the Playwright message.

A sandboxed sheep submits through the outbox and receives the local PNG paths
or an error. A direct host CLI call infers the task from its current directory.

## Capture a page

```sh
coban shot http://127.0.0.1/gallery/button \
  --width 390 --width 1280 --selector '.preview' \
  --step 'click ".preview button"' --wait-for '.preview [role="status"]' \
  --name button-open
```

- HTTP URLs must use `localhost` or `127.0.0.1`. The URL's path, query and
  fragment select the page on the allocated port. Capture requests cannot
  choose a host command or destination port.
- Absolute `file://` URLs work without preview configuration. Files and assets
  must be inside the task worktree or its workspace `shots/` directory. Coban
  serves them to Chromium via a capture-only origin and rejects symlinks.
- Steps accept `click <css>`, `fill <css> <text>`, `press <key>`, and
  `wait <css|ms>`. Quote selectors and text that contain spaces. `--wait-for`
  runs after the steps. Use up to six steps, six widths from 200 to 2560 pixels,
  and waits of up to 5,000 milliseconds. The default width is 1280 pixels.

Each width gets a fresh context. Chromium runs with its sandbox enabled in a
private network namespace. The capture bridge serves only the selected origin.
External requests, WebSockets, downloads and service workers are blocked.

## Sign in once

For an OIDC-protected preview, use a test account and record the authenticated
state on the host with `playwright codegen --save-storage <path>`. Start the
recorder at the preview, complete sign-in and close it. Keep the JSON outside
both repositories and the Coban workspace, owned by the Coban user with mode
`0600`. Set its absolute path as `preview.storage_state`. Use the same hostname
for recording and capturing. Coban loads state for that hostname and maps the
saved preview origin to the allocated port. Re-record the state when the test
session expires. The preview must be able to use that session offline. Live
OIDC token refresh, key discovery and calls to external APIs require network
access and are unavailable during capture.
[Playwright sign-in state](https://playwright.dev/python/docs/auth)

## Find the PNGs

Coban saves PNGs in `scratch/sheep/T-<id>/shots/` and copies them into the
requesting worktree's ignored scratch folder. `coban task done` includes the
workspace paths in its summary. The reviewer receives staged PNGs and a prompt
to check them against the acceptance criteria. MCP `get_task` exposes the
workspace paths in `shots`.

The workspace copies survive worktree cleanup. `coban scratch clean` removes
the attachments for terminal tasks.
