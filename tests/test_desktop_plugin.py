"""Desktop-half tests for hermes-a2a-ui: static disk-plugin constraints, a Node vm
registration/render smoke run (tests/desktop_plugin_smoke.mjs), and i18n vocabulary
consistency. Mirrors the hermes-memory-ui desktop test organization."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_PLUGIN = ROOT / "desktop" / "plugin.js"
SMOKE_HARNESS = Path(__file__).with_name("desktop_plugin_smoke.mjs")

ALLOWED_DESKTOP_IMPORTS = {
    "@hermes/plugin-sdk",
    "react",
    "react/jsx-runtime",
}


def _source() -> str:
    assert DESKTOP_PLUGIN.exists(), "desktop/plugin.js must provide the Hermes Desktop UI"
    return DESKTOP_PLUGIN.read_text(encoding="utf-8")


def test_desktop_plugin_source_obeys_disk_plugin_constraints():
    source = _source()
    imports = set(re.findall(r"from\s+['\"]([^'\"]+)['\"]", source))

    assert imports, "the plugin must import from the allowed SDK/react specifiers"
    assert imports <= ALLOWED_DESKTOP_IMPORTS
    assert "@hermes/plugin-sdk" in imports
    assert "react/jsx-runtime" in imports
    # The disk loader rejects anything else; these globals are the dashboard SDK's window.
    assert "window.__HERMES_PLUGIN_SDK__" not in source
    assert "window.__HERMES_PLUGINS__" not in source
    # All data flows through ctx.rest relative paths; the mount prefix is never spelled out.
    assert "/api/plugins/" not in source
    # No absolute peer addresses: targets come from config or user input at runtime.
    assert not re.search(r"https?://", source)
    # Untrusted peer content must never be spliced into HTML.
    assert "dangerouslySetInnerHTML" not in source
    assert "innerHTML" not in source
    assert "insertAdjacentHTML" not in source
    # No hardcoded colors: theme variables and the UI kit only.
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", source), "hex color literal found"
    assert not re.search(r"\brgba?\s*\(", source), "rgb()/rgba() literal found"
    assert not re.search(r"\bhsla?\s*\(", source), "hsl()/hsla() literal found"
    # Disk plugins load uncompiled: JSX syntax would not parse; ui is built with jsx() calls.
    assert not re.search(r"<[A-Za-z][^<>]*>", source), "JSX syntax found in a disk plugin"


def test_desktop_plugin_registers_native_surfaces_and_renders_all_states():
    completed = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(SMOKE_HARNESS),
            str(DESKTOP_PLUGIN),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr or completed.stdout
    result = json.loads(completed.stdout)

    assert result["plugin"] == {"id": "hermes-a2a-ui", "name": "Hermes A2A UI", "version": "0.2.3"}
    assert result["route"] == "/a2a"
    assert result["sidebar"] == {"path": "/a2a", "label": "A2A", "codicon": "comment-discussion"}
    assert result["palette"] == {
        "id": "hermes-a2a-ui.open",
        "label": "Open Hermes A2A UI",
        "navigation": "/a2a",
    }
    assert result["paletteZhLabel"] == "打开 Hermes A2A UI"
    assert result["localeSwitchReregistered"] is True
    # Register-time subscriptions: the query-refresh task.update handler, the
    # running-state engine's own task.update handler (with the payload), the
    # gateway.ready reconcile trigger, and traffic.
    assert sorted(result["eventSubscriptions"]) == [
        "gateway.ready",
        "plugin.hermes-a2a-ui.task.update",
        "plugin.hermes-a2a-ui.task.update",
        "plugin.hermes-a2a-ui.traffic.new",
    ]
    assert result["i18nLocales"] == ["en", "zh"]
    assert result["zhKeysMatchEn"] is True

    # The raw console dropdown stays inside the backend's method whitelist.
    allowed_methods = {
        "SendMessage", "message/send",
        "GetTask", "tasks/get",
        "ListTasks", "tasks/list",
        "CancelTask", "tasks/cancel",
        "CreateTaskPushNotificationConfig", "tasks/pushNotificationConfig/create",
        "GetTaskPushNotificationConfig", "tasks/pushNotificationConfig/get",
        "ListTaskPushNotificationConfigs", "tasks/pushNotificationConfig/list",
        "DeleteTaskPushNotificationConfig", "tasks/pushNotificationConfig/delete",
    }
    assert set(result["rpcMethods"]) <= allowed_methods

    # Every ctx.rest path is relative and lands on the backend's interface table.
    surface = {
        "/status", "/peers", "/discover", "/call", "/exchanges",
        "/traffic", "/conversations", "/tasks", "/audit", "/rpc", "/card",
    }
    for path in result["restPaths"]:
        assert path.startswith("/"), f"rest path must be relative: {path}"
        assert path.split("?")[0].split("/")[1] in {segment.strip("/") for segment in surface}

    # Probe endpoints (15 s backend budget) get a generous client timeout.
    probe_timeouts = [
        timeout for path, timeout in zip(result["restPaths"], result["restTimeouts"])
        if path.startswith("/peers") or path.startswith("/discover")
    ]
    assert probe_timeouts and all(timeout is not None and timeout >= 15_000 for timeout in probe_timeouts)

    assert result["renderSmoke"] == {
        "loadingSkeleton": True,
        "backendDownBanner": True,
        "emptyPeers": True,
        "dataStatusStrip": True,
        "untrustedTextAsText": True,
        "conversationsThread": True,
        "terminalReplyOnce": True,
        "workingExchange": True,
        "workingEmptyThread": True,
        "failedExchange": True,
        "replyBoxWhenThreadMissingReply": True,
        "selectedRowActiveBand": True,
        "runningArcLifecycle": True,
        "activeExchangeAdopted": True,
        "arcClearsWhenListFieldClears": True,
        "manualAdoptOnClick": True,
        "goneExchangeClearedQuietly": True,
        "newConversationSuppressesAdoption": True,
        "selectionStaysOnSwitchAway": True,
        "exchangePanelReturnsOnSwitchBack": True,
        "runningPanelScopedToOwnConversation": True,
        "terminalFollowMovesOnce": True,
        "terminalRefetchFiresOnce": True,
        "navRowRunningFlip": True,
        "conversationsTabArc": True,
        "listReconcileSeedsAndClears": True,
        "safetyPollDrainsSet": True,
        "localeSwitchWhileRunning": True,
        "firstSyncRetriesQuietly": True,
        "pollStopsWithoutFetch": True,
        "localTasksDegraded": True,
        "listRowTitlesAndShortIds": True,
        "hostileTitleAsText": True,
        "threadHeaderOnlyWhenSelected": True,
        "renameDialogWireShapeAndRefetch": True,
        "restoreAutoTitleSendsDelete": True,
        "namesUnavailableDisablesRename": True,
        "renameFailureKeepsDialogOpen": True,
        "headerSurvivesUnlistedSelection": True,
        "legacyBackendKeepsIdLabels": True,
        "listScrollContentContainment": True,
        "exchangeWarningNotice": True,
        "peerTasksWarningNotice": True,
        "redirectedWordingNotTemporaryOnly": True,
        "warninglessViewRenders": True,
    }


def test_desktop_plugin_i18n_keys_cover_every_translation_call():
    source = _source()
    used = set(re.findall(r"\bt\(\s*'([A-Za-z][A-Za-z0-9]*)'", source))
    assert used, "sanity: the UI must translate its labels (no hardcoded strings)"

    completed = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(SMOKE_HARNESS),
            str(DESKTOP_PLUGIN),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    en_keys = set(json.loads(completed.stdout)["enKeys"])

    missing = used - en_keys
    assert not missing, f"t() keys missing from the en bundle: {sorted(missing)}"


def test_desktop_plugin_version_matches_the_package():
    source = _source()
    plugin_yaml = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    package_init = (ROOT / "dashboard" / "hermes_a2a_ui" / "__init__.py").read_text(encoding="utf-8")

    assert re.search(r"^version:\s*0\.2\.3\s*$", plugin_yaml, re.MULTILINE)
    assert 'requires_hermes: ">=0.23.2"' in plugin_yaml
    assert manifest["version"] == "0.2.3"
    assert 'PLUGIN_VERSION = "0.2.3"' in package_init
    assert "const VERSION = '0.2.3'" in source
