# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests for stale and duplicate GraphSieve update manifests."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api import routes


class _ManifestResponse:
    def __init__(self, manifest):
        self.payload = json.dumps(manifest).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class UpdateVersionComparisonTests(unittest.TestCase):
    def test_version_tuple_compares_numeric_components(self):
        self.assertGreater(routes._update_version_tuple("0.14.21"), routes._update_version_tuple("0.14.9"))
        self.assertEqual(routes._update_version_tuple("0.14"), routes._update_version_tuple("0.14.0"))

    def test_malformed_version_is_rejected(self):
        with self.assertRaises(ValueError):
            routes._update_version_tuple("latest")


class CachedUpdateManifestTests(unittest.TestCase):
    def test_get_settings_deletes_manifest_when_same_or_older_version_is_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            data = Path(tmp) / "data"
            service = Path(tmp) / "service"
            root.mkdir()
            data.mkdir()
            service.mkdir()
            (root / "version.json").write_text(json.dumps({"version": "0.14.21"}), encoding="utf-8")
            manifest_path = data / "update_available.json"
            manifest_path.write_text(json.dumps({"version": "0.14.21", "release_notes": "stale"}), encoding="utf-8")

            with (
                patch.object(routes, "_project_root", return_value=root),
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "resolve_data_path", return_value=data),
                patch.object(routes, "_update_preferences", return_value={"enabled": True, "mode": "ask"}),
            ):
                result = routes.get_update_settings()

            self.assertIsNone(result["available_update"])
            self.assertFalse(manifest_path.exists())
            self.assertEqual(result["current_version"], "0.14.21")

    def test_get_settings_only_exposes_a_strictly_newer_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            data = Path(tmp) / "data"
            service = Path(tmp) / "service"
            root.mkdir()
            data.mkdir()
            service.mkdir()
            (root / "version.json").write_text(json.dumps({"version": "0.14.21"}), encoding="utf-8")
            (data / "update_available.json").write_text(
                json.dumps({"version": "0.14.22", "release_notes": "next"}),
                encoding="utf-8",
            )

            with (
                patch.object(routes, "_project_root", return_value=root),
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "resolve_data_path", return_value=data),
                patch.object(routes, "_update_preferences", return_value={"enabled": True, "mode": "ask"}),
            ):
                result = routes.get_update_settings()

            self.assertEqual(result["available_update"]["version"], "0.14.22")


class UpdateInstallingBroadcastTests(unittest.TestCase):
    def test_manual_and_automatic_sources_broadcast_the_same_lifecycle_payload(self):
        manifest = {"version": "0.14.26", "release_notes": "Release notes"}
        for source in ("manual", "automatic"):
            with self.subTest(source=source), patch(
                "app.services.realtime.hub.publish", new_callable=AsyncMock
            ) as publish:
                asyncio.run(routes._broadcast_update_installing(
                    "0.14.26", manifest, f"attempt-{source}", source,
                    update_status_ws={"port": 51804, "token": "x" * 36, "path": "/ws"},
                ))
                publish.assert_awaited_once()
                event = publish.await_args.args[0]
                self.assertEqual(event["type"], "update.installing")
                self.assertEqual(event["version"], "0.14.26")
                self.assertEqual(event["attempt_id"], f"attempt-{source}")
                self.assertEqual(event["source"], source)
                self.assertEqual(event["release_notes"], "Release notes")
                self.assertEqual(event["update_status_ws"]["port"], 51804)
                self.assertEqual(event["update_status_ws"]["token"], "x" * 36)
                self.assertEqual(event["update_status_ws"]["path"], "/ws")
                self.assertNotIn("retain_key", event)


class SharedUpdateProgressBootstrapTests(unittest.TestCase):
    def test_authenticated_progress_bootstrap_returns_shared_socket_without_leaking_token_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            (root / "version.json").write_text(json.dumps({"version": "0.15.39"}), encoding="utf-8")
            token = "shared-progress-token-" + ("x" * 24)
            routes.write_update_progress(service, {
                "attempt_id": "attempt-shared",
                "status": "installing",
                "version": "0.15.40",
                "phase": "queued",
                "phase_label": "Подготовка",
                "progress_percent": 1,
                "status_ws_port": 51804,
                "status_ws_token": token,
            })
            with (
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "_project_root", return_value=root),
            ):
                result = routes.get_update_progress_for_authenticated_user()

            self.assertEqual(result["update_progress"]["attempt_id"], "attempt-shared")
            self.assertNotIn("status_ws_token", result["update_progress"])
            self.assertEqual(result["update_status_ws"], {
                "port": 51804,
                "token": token,
                "path": "/ws",
            })
            self.assertEqual(result["current_version"], "0.15.39")

    def test_terminal_progress_does_not_expose_a_live_websocket_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            (root / "version.json").write_text(json.dumps({"version": "0.15.39"}), encoding="utf-8")
            routes.write_update_progress(service, {
                "attempt_id": "attempt-terminal",
                "status": "failed",
                "version": "0.15.40",
                "phase": "failed",
                "progress_percent": None,
                "status_ws_port": 51804,
                "status_ws_token": "x" * 36,
            })
            with (
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "_project_root", return_value=root),
            ):
                result = routes.get_update_progress_for_authenticated_user()
            self.assertIsNone(result["update_status_ws"])
            self.assertNotIn("status_ws_token", result["update_progress"])


class ApplyUpdateGuardTests(unittest.TestCase):
    def _apply(self, tmp, manifest):
        root = Path(tmp) / "project"
        service = Path(tmp) / "service"
        root.mkdir(exist_ok=True)
        service.mkdir(exist_ok=True)
        (root / "version.json").write_text(json.dumps({"version": "0.14.21"}), encoding="utf-8")
        with (
            patch.object(routes, "_read_service_state", return_value={"manager_alive": True}),
            patch.object(routes, "_project_root", return_value=root),
            patch.object(routes, "_service_dir", return_value=service),
            patch("urllib.request.urlopen", return_value=_ManifestResponse(manifest)),
            patch("app.services.realtime.hub.publish", new_callable=AsyncMock) as publish,
            patch.object(routes.processor, "stop"),
        ):
            result = asyncio.run(routes.apply_available_update())
            return result, service, publish

    def test_cannot_install_the_version_already_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HTTPException) as caught:
                self._apply(tmp, {"version": "0.14.21", "download_url": "https://github.com/RomanKarb/GraphSieve/archive/refs/heads/main.zip"})
            self.assertEqual(caught.exception.status_code, 409)
            self.assertFalse((Path(tmp) / "service" / "update.request").exists())
            self.assertFalse((Path(tmp) / "service" / "update-result.json").exists())

    def test_duplicate_update_request_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = Path(tmp) / "service"
            service.mkdir()
            (service / "update.request").write_text("requested\n", encoding="ascii")
            with self.assertRaises(HTTPException) as caught:
                self._apply(tmp, {"version": "0.14.22", "download_url": "https://github.com/RomanKarb/GraphSieve/archive/refs/heads/main.zip"})
            self.assertEqual(caught.exception.status_code, 409)
            self.assertEqual((service / "update.request").read_text(encoding="ascii"), "requested\n")


    def test_manual_update_persists_installing_marker_and_broadcasts_before_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, service, publish = self._apply(tmp, {
                "version": "0.14.22",
                "download_url": "https://github.com/RomanKarb/GraphSieve/archive/refs/heads/main.zip",
                "release_notes": "Update lifecycle regression",
            })
            marker = json.loads((service / "update-result.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["status"], "installing")
            self.assertEqual(marker["version"], "0.14.22")
            self.assertEqual(marker["attempt_id"], result["attempt_id"])
            publish.assert_awaited_once()
            event = publish.await_args.args[0]
            self.assertEqual(event["type"], "update.installing")
            self.assertEqual(event["attempt_id"], result["attempt_id"])
            self.assertTrue(1 <= event["update_status_ws"]["port"] <= 65535)
            self.assertGreaterEqual(len(event["update_status_ws"]["token"]), 24)
            self.assertNotIn("retain_key", event)
            self.assertTrue((service / "update.request").exists())




class UpdateProgressReconciliationTests(unittest.TestCase):
    def _stale_progress(self, attempt_id="attempt-42"):
        from datetime import datetime, timedelta, timezone
        return {
            "attempt_id": attempt_id,
            "status": "rolling_back",
            "phase": "rollback_health_check",
            "phase_label": "Проверка отката",
            "message": "Старый процесс отката",
            "progress_percent": 98,
            "updated_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        }

    def test_abandoned_update_is_finalized_and_backup_path_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            service = root / ".runtime" / "service"
            backup = root / ".runtime" / "updates" / "rollback-42"
            service.mkdir(parents=True)
            backup.mkdir(parents=True)
            (root / "version.json").write_text(json.dumps({"version": "0.14.27"}), encoding="utf-8")
            (service / "update-handoff.json").write_text(json.dumps({
                "version": "0.15.33",
                "attempt_id": "attempt-42",
                "snapshot": {"previous_version": "0.14.27", "backup_dir": str(backup)},
            }), encoding="utf-8")
            progress = self._stale_progress()
            with (
                patch.object(routes, "_project_root", return_value=root),
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "_update_handoff_process_alive", return_value=False),
                patch.object(routes, "_update_error_log", return_value=[]),
            ):
                finalized, result = routes._reconcile_orphaned_update_progress(progress, "0.14.27")

            self.assertEqual(finalized["status"], "failed")
            self.assertEqual(finalized["phase"], "orphaned_update")
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["attempt_id"], "attempt-42")
            self.assertEqual(result["rollback_backup"], str(backup))
            stored_result = json.loads((service / "update-result.json").read_text(encoding="utf-8"))
            self.assertEqual(stored_result["status"], "failed")
            stored_state = json.loads((service / "update-state.json").read_text(encoding="utf-8"))
            self.assertEqual(stored_state["last_attempt_id"], "attempt-42")
            self.assertEqual(stored_state["last_update_status"], "failed")

    def test_live_handoff_keeps_progress_active(self):
        progress = self._stale_progress()
        with (
            patch.object(routes, "_service_dir", return_value=Path("unused")),
            patch.object(routes, "_update_handoff_process_alive", return_value=True),
        ):
            returned, result = routes._reconcile_orphaned_update_progress(progress, "0.14.27")
        self.assertEqual(returned["status"], "rolling_back")
        self.assertIsNone(result)

    def test_existing_terminal_result_wins_over_stale_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = Path(tmp) / "service"
            service.mkdir()
            (service / "update-result.json").write_text(json.dumps({
                "status": "rolled_back",
                "attempt_id": "attempt-42",
                "version": "0.15.33",
                "installed_version": "0.14.27",
                "message": "Откат успешно завершён",
            }), encoding="utf-8")
            with (
                patch.object(routes, "_service_dir", return_value=service),
                patch.object(routes, "_update_handoff_process_alive", return_value=False),
            ):
                finalized, result = routes._reconcile_orphaned_update_progress(
                    self._stale_progress(), "0.14.27"
                )
            self.assertEqual(finalized["status"], "rolled_back")
            self.assertEqual(result["status"], "rolled_back")


if __name__ == "__main__":
    unittest.main()
