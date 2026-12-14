# Contributing to AnvilMCP

Contributions are welcome! Please keep these guidelines in mind:

1. **Run the unit tests** before opening a PR:
   ```bash
   python -m unittest discover -s tests -v
   ```
2. **Never commit secrets or personal infrastructure details** (`.env`, API keys, private IPs, or SSH configs).
3. **Preserve token-budgeted responses:** All scan/ask/diff endpoints and MCP tools must cap returned text (`max_return_chars` / `max_diff_chars`) so primary agent contexts stay lean.
4. **Preserve diff-first staging:** Never add code paths that overwrite live workspace files without staging, unified diff generation, and SHA-256 drift verification.
