# Developing Agent Memory

## Checks

```
python -m pytest -q tests
python -m ruff check .
python -m ruff format --check .
theme-sync check agent_memory/airgap-theme
```

The panel wears the shared airgap theme, vendored into `agent_memory/airgap-theme` with `theme-sync copy agent_memory/airgap-theme` (from the airgap-theme repository) and served at `airgap-theme/theme.css` and `airgap-theme/theme.js`, relative to the ingress path. `agent_memory/page.css` holds only this page's layout.

The header's theme toggle cycles dark (the first-visit mode), light and Home Assistant default, which takes the colors and font of the Home Assistant frontend around the panel.

`agent_memory/installer` is what a connected computer downloads as `/connect.pyz` and runs, under Python 3.8 or newer. It is standard library only, plus tomli's published wheel for a Python older than 3.11, so keep it to syntax Python 3.8 reads. `agent_memory/connect.py` is the app's side of it. `tests/test_installer.py` runs the pasted command against a live server in a home folder of its own. When you raise `WINDOWS_PYTHON`, take the hash from the release page on python.org.

`.github/workflows/ci.yml` runs these with yamllint, shellcheck, hadolint and the add-on linter, then builds the image for amd64 and aarch64 and runs `tests/run_image.sh` against each. `.gitea/workflows/validate.yml` runs the lint and tests on a Gitea or Forgejo runner, and `.gitea/workflows/image.yml` builds the image there for amd64 and aarch64 and starts each.
