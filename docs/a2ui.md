# A2UI web client

> Files: [`a2ui/`](../a2ui/) · Design: [design/a2ui.md](design/a2ui.md)

A browser client (Lit + Vite, TypeScript) that chats with one A2A agent and
renders **A2UI** replies: structured UI the agent sends as data parts instead
of plain text. The agent must answer with `A2UIResponseFormatter`
([design/transport-a2a.md](design/transport-a2a.md)); with the default text
formatter you only get text. It started as Google's A2UI "contact" sample (its
package is still named `@a2ui/contact`) and is not part of the wheel.

agent-board does not use it: the board has its own page. This client is for
agents built to return UI.

## Set up

It builds against the A2UI renderers in Google's repository, which
`package.json` expects at `../../../A2UI` relative to `a2ui/` — that is, two
levels above this repository's root (for `~/code/declarative_agent_sdk`, at
`~/A2UI`):

```bash
git clone https://github.com/google/A2UI.git ~/A2UI      # adjust to your layout
cd ~/A2UI/renderers/lit && npm install && npm run build
cd ~/A2UI/renderers/markdown/markdown-it && npm install && npm run build
```

Then install the client:

```bash
cd a2ui
npm install
```

## Run

```bash
VITE_AGENT_URL=http://<agent-host>:<port> npm run dev
# → http://localhost:5173
```

The page never calls the agent itself: it posts to `/a2a` on the dev server,
and the Vite middleware (`middleware/a2a.ts`) forwards to `VITE_AGENT_URL`
(default `http://host.docker.internal:10004`, for the Docker setup).

## Custom components

Components live in [`a2ui/ui/custom-components/`](../a2ui/ui/custom-components/)
and are registered in `register-components.ts`, which the app calls at start:

| Name in A2UI JSON | File | What |
|---|---|---|
| `OrgChart` | `org-chart.ts` | an organisation chart |
| `TextField` | `premium-text-field.ts` | overrides the standard text field |
| `McpApp` | `mcp-apps-component.ts` | hosts an MCP app |
| `WebFrame` | `web-frame.ts` | an embedded web page |

To add one:

1. Write a Lit element in that folder.
2. Register it in `registerContactComponents()` with
   `componentRegistry.register("<Name>", <Class>, "<tag-name>", <schema>)`.
   The schema describes its properties, so the agent's JSON can be checked.
   Registering under a standard name (`TextField`) replaces the standard
   component.
3. Have the agent emit `"<Name>"` in its A2UI reply.

## Test pages

With `npm run dev` running:

- `http://localhost:5173/ui/custom-components/test/org-chart-test.html` —
  renders `OrgChart`;
- `http://localhost:5173/ui/custom-components/test/override-test.html` —
  checks that the `TextField` override is used.

## In Docker

`run_ui.sh` starts the dev server inside the `declarative-agent` image. The
image is not currently maintained (see [design/deploy.md](design/deploy.md));
running it locally as above is the supported way.
