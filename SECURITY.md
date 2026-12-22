# Security Policy

This project places phone calls, reads and sorts e-mail and drafts replies, sends a single reply after an
approval, manages a file area, runs its own locked-down Claude Code sessions and has a web app with sign-in.
Security reports are very welcome.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's
[private vulnerability reporting](../../security/advisories/new) for this repository instead.

Include what you found, how to reproduce it and what an attacker could achieve. You will get an answer
within a week. Fixes are released as soon as possible and credited if you wish.

## Supported versions

Only the latest release receives fixes while the project is below 1.0.

## Scope

Especially interesting:

- Ways for text from sessions, events, e-mails, files or callers to trigger an action (prompt or command injection)
- Bypassing the caller PIN, the webhook signature check or the bearer token
- Bypassing an approval, the send code, the web sign-in or the fresh second factor
- Reaching files outside the file area, or the mail passwords of the hardened mail worker
- Ways to make the agent call more often than its limits allow
- Secrets, PINs or full phone numbers ending up in logs or files

## Known limits of the file management

These are understood and accepted for now; a report that only restates one of them is welcome as a
"please close this" but is not a new finding.

- **Inode reuse after an outside change.** A file is identified by its device and inode inside the
  managed root. If something outside the app deletes a file and creates a new one that happens to get the
  same inode, the new file can inherit the labels of the old one. The ETag (inode, modification time, size)
  narrows this, but an old id inside a plan that was already approved is not ruled out. Only someone who can
  already write inside the managed root can cause it.
- **Folder rename without `renameat2`.** Renames use `renameat2` with `RENAME_NOREPLACE` and so never replace
  anything. Where the kernel, libc or file system does not support the flag, a folder falls back to
  "check, then rename", and an empty target folder created between the two steps could be replaced (files
  use a hard link and are not affected). Current Linux kernels with glibc 2.28 or later do not take the
  fallback.
- **The fresh second factor covers several permanent deletions for 5 minutes.** Deleting from the trash for
  good asks for the exact number above 20 files and sits in the narrow write rate limit, but within the 5-minute window
  of a fresh second factor a hijacked session could remove several entries. One-time confirmation per
  deletion is a design decision that is still open.

## Design rules

The security model is described in [docs/CONCEPT.md](docs/CONCEPT.md#security-model). Changes that
weaken one of its rules need a clear reason in the pull request.
