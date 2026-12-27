# Security & Privacy Policy

AirDive controls your foreground Windows desktop using visual perception and OS-level input (`SendInput`). Security, local privacy, and human-in-the-loop control are core design invariants.

## Built-in Safety Architecture

1. **Local-Only Credentials (BYOK)**
   - Your API keys and settings are stored exclusively on your local disk in `config/model_config.json` (git-ignored) and are sent only to the model API endpoint you explicitly configure.
   - AirDive includes zero telemetry, zero analytics, and zero third-party relay servers.

2. **Instant Human Takeover & Emergency Stop**
   - An isolated native Win32 hook subprocess monitors physical human input independently of the main UI thread.
   - Moving your physical mouse `>= 6px` or typing immediately yields control and pauses the agent.
   - Double-tapping `Esc` or pressing `Ctrl+Alt+Esc` triggers an immediate hard stop and releases all modifier keys.

3. **Sensitive Window & Password Guard**
   - Before uploading any screenshot, AirDive scans visible top-level windows across all monitors (including side-by-side windows) and can automatically block capture when password managers, banking portals, or password-focused fields are visible.

4. **High-Risk Confirmation Gate**
   - Destructive or irreversible actions (deletions, system commands, payments, sends) can require explicit on-screen confirmation with a single-use action lock.

5. **Transparent Release Builds**
   - Official Windows portable builds in GitHub Releases are compiled transparently from this repository's source via `.github/workflows/release-windows.yml` and ship with `SHA256SUMS.txt`.
   - Because this is an independent open-source project without a commercial EV code-signing certificate, Windows SmartScreen may display an "Unknown publisher" warning on first launch. You can verify the SHA-256 hash, inspect the workflow run logs, or run directly from source with `python app/main.py`.

## Reporting a Vulnerability

If you discover a security issue (e.g., prompt-injection bypass, unintended input dispatch, or credential handling flaw), please open a private security advisory on GitHub or report it responsibly rather than posting exploit payloads publicly.
