## Lightweight and straightforward mcp server for mail access
## For people who are too lazy to read official docs
## Currently made for codex and gmail for personalized use


# Gmail MCP Server

A basic [Model Context Protocol](https://modelcontextprotocol.io) server that exposes Gmail via the Gmail API.

## Tools

| Tool | Description |
|------|-------------|
| `search_emails` | Search using Gmail query syntax (`from:x is:unread newer_than:7d`) |
| `read_email` | Get full headers + body of a message |
| `send_email` | Send a plain-text email |
| `create_draft` | Create a draft without sending; optional attachments |
| `list_drafts` | List drafts (with optional Gmail search query) to find draft IDs |
| `add_attachments_to_draft` | Attach documents to an existing draft (keeps recipients, body, thread) |
| `list_labels` | List all labels |
| `modify_labels` | Add/remove labels (mark read, archive, star, …) |
| `trash_email` | Move a message to trash |

### Attachments

`create_draft` and `add_attachments_to_draft` accept either or both of:

- `file_paths`: local paths on the machine running the server, e.g. `["~/Documents/report.pdf"]`
- `files`: inline content, e.g. `[{"filename": "notes.txt", "content_base64": "aGk=", "mime_type": "text/plain"}]` (`mime_type` optional)

The whole draft must stay under Gmail's 35 MB upload limit.

> **Security:** with `file_paths`, the server can read any file your user can read. Set
> `GMAIL_ATTACHMENT_DIRS` to restrict which directories may be attached.

## Setup

1. **Google Cloud project**
   - Go to <https://console.cloud.google.com/>, create/select a project.
   - Enable the **Gmail API** (APIs & Services → Library).
   - Configure the **OAuth consent screen** (External, add yourself as a test user).
   - Create **OAuth client ID** credentials of type **Desktop app** and download the JSON.
   - Save it as `credentials.json` in this directory.

2. **Install dependencies**
   ```bash
   uv sync
   ```

3. **Authenticate once** (opens a browser, writes `token.json`):
   ```bash
   uv run server.py auth
   ```

## Use with an MCP client

Example config (Claude Desktop `claude_desktop_config.json`, Copilot CLI `~/.copilot/mcp-config.json`, VS Code, etc.):

```json
{
  "mcpServers": {
    "gmail": {
      "command": "uv",
      "args": ["--directory", "/Users/QTH2488/mcp_test", "run", "server.py"]
    }
  }
}
```

Test interactively with the MCP Inspector:

```bash
uv run mcp dev server.py
```

## Configuration

| Env var | Default |
|---------|---------|
| `GMAIL_CREDENTIALS_FILE` | `./credentials.json` |
| `GMAIL_TOKEN_FILE` | `./token.json` |
| `GMAIL_ATTACHMENT_DIRS` | unset (any path). `:`-separated list of allowed directories for `file_paths` |

Scope used: `gmail.modify` (read, send, label, trash — but not permanent delete).
Keep `credentials.json` and `token.json` private; they are git-ignored.
