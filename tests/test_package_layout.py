"""Package-layout guards for things ``hermes plugins validate`` does not catch
but ``hermes plugins enable`` does: enabling a plugin makes Hermes sync its
environment, which treats a ``pyproject.toml`` that declares a build backend as
something to build and install.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_declares_no_build_backend():
    """The plugin is loaded in place, so its pyproject stays metadata-only.

    With a ``[build-system]`` table the environment sync builds the plugin as a
    distribution; setuptools then refuses this flat layout (``dashboard/`` and
    ``desktop/`` are both top-level dirs) and the enable is refused — observed
    live on 0.1.0. Plugins of the same layout ship no build backend for that
    reason.
    """
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "build-system" not in data
    assert "setuptools" not in data.get("tool", {})
    # Zero runtime dependencies is part of the package contract: everything the
    # backend needs comes from Hermes itself or the standard library.
    assert data["project"]["dependencies"] == []


def test_package_carries_the_files_enable_and_the_desktop_need():
    """The files Hermes touches when enabling and when loading the desktop half."""
    for relative in ("plugin.yaml", "__init__.py", "dashboard/manifest.json", "dashboard/plugin_api.py", "desktop/plugin.js"):
        assert (ROOT / relative).is_file(), f"missing {relative}"
