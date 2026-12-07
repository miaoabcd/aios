---
name: computer-use
description: Operate a granted project desktop through scoped MCP.
---

Inspect the desktop and its active window before input. Verify the resulting screen. Stop when the authorization is revoked or a human takes control. Report only the observed outcome.

Use the application names advertised by `open_application`. For Word documents, open `writer`, inspect the active dialog, then use Ctrl+O to open a file and Ctrl+S to save it. In the file chooser, Ctrl+L focuses the location field. Files on the virtual desktop are under `/home/desktop/Desktop`. Verify the saved document by reopening it when the task calls for confirmation.
