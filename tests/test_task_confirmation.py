import os
import sys
import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest import mock

# The production agent runs on Linux. Allow these unit tests to import it on Windows.
if os.name == "nt":
    sys.modules["fcntl"] = mock.MagicMock()

import orbit_agent as agent


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.journal = Path(self.directory.name) / "journal.json"
        self.patch = mock.patch.object(agent, "JOURNAL_FILE", self.journal)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.block = Path(self.directory.name) / "update_block.json"
        log_patch = mock.patch.object(agent, "UPDATE_LOG_FILE", Path(self.directory.name) / "output.log")
        log_patch.start()
        self.addCleanup(log_patch.stop)
        block_patch = mock.patch.object(agent, "UPDATE_BLOCK_FILE", self.block)
        block_patch.start()
        self.addCleanup(block_patch.stop)
        plan_patch = mock.patch.object(agent, "prepare_recovery_plan", return_value=None)
        plan_patch.start()
        self.addCleanup(plan_patch.stop)
        if os.name == "nt":
            sync = mock.patch.object(agent, "sync_journal_directory")
            sync.start()
            self.addCleanup(sync.stop)

    def test_lost_ack_retries_result_without_reexecution(self):
        task = {"task_id": "task-1"}
        with mock.patch.object(agent, "execute_task", return_value=("update", "success", "done")) as execute, \
             mock.patch.object(agent, "api_request", side_effect=[None, {"status": "acknowledged"}]) as request:
            self.assertFalse(agent.process_task(task)[2])
            self.assertTrue(self.journal.exists())
            self.assertTrue(agent.deliver_journal())
            self.assertFalse(self.journal.exists())
            execute.assert_called_once_with(task)
            self.assertEqual(request.call_args_list[0], request.call_args_list[1])

    def test_interrupted_execution_is_not_repeated(self):
        agent.write_journal({"phase": "running", "task_id": "task-2"})
        with mock.patch.object(agent, "execute_task") as execute, \
             mock.patch.object(agent, "api_request", return_value={"status": "acknowledged"}) as request:
            self.assertTrue(agent.deliver_journal())
            execute.assert_not_called()
            result = request.call_args[1]["payload"]
            self.assertEqual(result["status"], "failed")
            self.assertIn("Outcome unknown", result["log"])

    def test_failed_delivery_stops_remaining_tasks(self):
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request", return_value={"tasks": [{"task_id": "1"}, {"task_id": "2"}]}), \
             mock.patch.object(agent, "process_task", return_value=("update", "success", False)) as process, \
             mock.patch.object(agent, "send_node_report") as report:
            self.assertEqual(agent.run_agent(), 1)
            process.assert_called_once_with({"task_id": "1"})
            report.assert_not_called()

    def test_failed_update_leaves_persistent_block(self):
        with mock.patch.object(agent.shutil, "which", return_value="/usr/bin/dnf"), \
             mock.patch.object(agent.subprocess, "Popen", return_value=mock.Mock(pid=123, returncode=1, **{"poll.return_value": 1})), \
             mock.patch.object(agent, "process_identity", return_value=None), \
             mock.patch.object(agent, "save_last_state"):
            action, status, log = agent.execute_task({"task_id": "update-1", "action": "update", "packages": ["test"]})
        self.assertEqual((action, status), ("update", "failed"))
        self.assertTrue(self.block.exists())
        self.assertIn("code 1", log)
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request") as request:
            self.assertEqual(agent.run_agent(), 1)
            request.assert_not_called()

    def test_completed_update_clears_guard(self):
        with mock.patch.object(agent.shutil, "which", return_value="/usr/bin/dnf"), \
             mock.patch.object(agent.subprocess, "Popen", return_value=mock.Mock(pid=123, returncode=0, **{"poll.return_value": 0})), \
             mock.patch.object(agent, "process_identity", return_value=None), \
             mock.patch.object(agent, "verify_package_state", return_value=(True, "verified")), \
             mock.patch.object(agent, "api_request", return_value={"status": "acknowledged"}), \
             mock.patch.object(agent, "save_last_state"):
            self.assertTrue(agent.process_task({"task_id": "update-2", "action": "update", "packages": ["test"]})[2])
        self.assertFalse(self.block.exists())

    def test_slow_update_is_observed_without_termination(self):
        proc = mock.Mock(pid=123, returncode=0)
        proc.poll.side_effect = [None, None, 0]
        with mock.patch.object(agent.subprocess, "Popen", return_value=proc), \
             mock.patch.object(agent, "process_identity", return_value={"pid": 123}), \
             mock.patch.object(agent, "report_update_progress") as progress, \
             mock.patch.object(agent.time, "sleep") as sleep, \
             mock.patch.object(agent, "verify_package_state", return_value=(True, "verified")):
            status, _ = agent.supervise_update("update-3", ["sudo", "-n", "/usr/bin/dnf"], {})
        self.assertEqual(status, "success")
        self.assertEqual(progress.call_count, 2)
        self.assertEqual(sleep.call_count, 2)
        proc.kill.assert_not_called()
        proc.terminate.assert_not_called()

    def test_lost_process_identity_keeps_guard(self):
        agent.write_journal({"task_id": "update-4", "phase": "running", "identity": {"pid": 123}, "started": 1}, self.block)
        with mock.patch.object(agent, "process_identity", return_value=None):
            agent.recover_update_guard()
        self.assertEqual(agent.json.loads(self.block.read_text())["phase"], "unknown")

    def test_verified_guard_recovers_result_before_unblocking(self):
        agent.write_journal({"phase": "running", "task_id": "update-5"})
        agent.write_journal({"phase": "verified", "task_id": "update-5", "status": "success", "log": "verified"}, self.block)
        agent.recover_update_guard()
        self.assertFalse(self.block.exists())
        self.assertEqual(agent.json.loads(self.journal.read_text())["result"]["status"], "success")

    def test_verification_failure_blocks_update(self):
        proc = mock.Mock(pid=123, returncode=0, **{"poll.return_value": 0})
        with mock.patch.object(agent.subprocess, "Popen", return_value=proc), \
             mock.patch.object(agent, "process_identity", return_value=None), \
             mock.patch.object(agent, "verify_package_state", return_value=(False, "inconsistent")):
            status, log = agent.supervise_update("update-6", ["sudo", "-n", "/usr/bin/dnf"], {})
        self.assertEqual(status, "failed")
        self.assertIn("inconsistent", log)
        self.assertEqual(agent.json.loads(self.block.read_text())["phase"], "failed")

    def test_recovery_requires_matching_evidence(self):
        guard = {"phase": "unknown", "task_id": "update-8", "manager": "apt-get",
                 "marker": "orbit-test", "plan": {"targets": {"curl:amd64": "2"}}}
        agent.write_journal(guard, self.block)
        agent.write_journal({"phase": "running", "task_id": "update-8"})
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl:amd64": ["2"]}), \
             mock.patch.object(agent, "apt_history_changes", return_value={"curl:amd64": "2"}), \
             mock.patch.object(agent, "package_processes_active", return_value=False), \
             mock.patch.object(agent, "report_recovery_status") as report:
            agent.recover_update_guard()
        self.assertFalse(self.block.exists())
        self.assertEqual(agent.json.loads(self.journal.read_text())["result"]["status"], "success")
        self.assertEqual([call[0][1] for call in report.call_args_list], ["recovering", "recovered"])

    def test_missing_history_keeps_recovery_blocked(self):
        guard = {"phase": "unknown", "task_id": "update-9", "manager": "apt-get",
                 "marker": "orbit-test", "plan": {"targets": {"curl:amd64": "2"}}}
        agent.write_journal(guard, self.block)
        agent.write_journal({"phase": "running", "task_id": "update-9"})
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl:amd64": ["2"]}), \
             mock.patch.object(agent, "apt_history_changes", return_value=None), \
             mock.patch.object(agent, "report_recovery_status"):
            agent.recover_update_guard()
        self.assertEqual(agent.json.loads(self.block.read_text())["phase"], "recovery_required")
        self.assertEqual(agent.json.loads(self.journal.read_text())["result"]["status"], "failed")

    def test_progress_thresholds_do_not_stop_process(self):
        now = agent.time.time()
        with mock.patch.object(agent, "api_request") as request:
            agent.report_update_progress("update-7", now - 4000, now - 4000)
        payload = request.call_args[1]["payload"]
        self.assertEqual(payload["status"], "stalled")
        self.assertTrue(payload["alert"])

    def test_unverified_update_stops_reboot_in_same_batch(self):
        def timed_out(task):
            self.block.write_text("blocked")
            return "update", "failed", True
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request", return_value={"tasks": [
                 {"task_id": "1", "action": "update"}, {"task_id": "2", "action": "reboot"}]}), \
             mock.patch.object(agent, "process_task", side_effect=timed_out) as process:
            self.assertEqual(agent.run_agent(), 1)
            self.assertEqual(process.call_count, 1)

    def test_conditional_reboot_requires_fresh_verification(self):
        task = {"task_id": "reboot", "action": "reboot", "requires_success_of": "update",
                "package_manager": "apt-get", "verified_targets": {"curl:amd64": "2"}}
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl:amd64": ["2"]}):
            self.assertTrue(agent.can_reboot_after_update(task))
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl:amd64": ["1"]}):
            self.assertFalse(agent.can_reboot_after_update(task))
        self.block.write_text("blocked")
        self.assertFalse(agent.can_reboot_after_update(task))

    def test_conditional_reboot_is_deferred_without_proof(self):
        task = {"task_id": "reboot", "action": "reboot", "requires_success_of": "update"}
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request", return_value={"tasks": [task]}), \
             mock.patch.object(agent, "process_task") as process:
            self.assertEqual(agent.run_agent(), 1)
            process.assert_not_called()

    def test_conditional_reboot_is_fetched_in_same_cycle_after_update_ack(self):
        updates = [{"task_id": "u1", "action": "update"}, {"task_id": "u2", "action": "update"}]
        reboot = {"task_id": "r1", "action": "reboot", "requires_success_of": "u2",
                  "package_manager": "dnf", "verified_targets": {"curl.x86_64": "0:2-1"}}
        followup = updates + [{"task_id": "other", "action": "update"}, reboot]
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request", side_effect=[{"tasks": updates}, {"tasks": followup}]) as request, \
             mock.patch.object(agent, "can_reboot_after_update", return_value=True) as verify, \
             mock.patch.object(agent, "process_task", side_effect=[("update", "success", True),
                                ("update", "success", True), ("reboot", "success", True)]) as process:
            self.assertEqual(agent.run_agent(), 0)
            self.assertEqual([call.args[0] for call in process.call_args_list], updates + [reboot])
            verify.assert_called_once_with(reboot)
            self.assertEqual(request.call_count, 2)

    def test_unacknowledged_update_never_fetches_reboot(self):
        with mock.patch.object(agent, "deliver_journal", return_value=True), \
             mock.patch.object(agent, "api_request", return_value={"tasks": [{"task_id": "u1", "action": "update"}]}) as request, \
             mock.patch.object(agent, "process_task", return_value=("update", "success", False)):
            self.assertEqual(agent.run_agent(), 1)
            self.assertEqual(request.call_count, 1)

    def test_update_without_plan_cannot_authorize_reboot(self):
        self.assertEqual(agent.update_verification_fields({"phase": "verified", "manager": "dnf"}), {})
        fields = agent.update_verification_fields({"phase": "verified", "manager": "dnf",
                                                   "plan": {"targets": {"curl.x86_64": "0:2-1"}}})
        self.assertTrue(fields["verified_update"])
        self.assertEqual(fields["package_manager"], "dnf")

    def test_target_mismatch_fails_update_and_keeps_guard(self):
        proc = mock.Mock(pid=123, returncode=0, **{"poll.return_value": 0})
        with mock.patch.object(agent, "prepare_recovery_plan", return_value={"targets": {"curl.x86_64": "0:2-1"}}), \
             mock.patch.object(agent.subprocess, "Popen", return_value=proc), \
             mock.patch.object(agent, "process_identity", return_value=None), \
             mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl.x86_64": ["0:1-1"]}):
            status, _ = agent.supervise_update("update", ["sudo", "-n", "/usr/bin/dnf", "update"], {}, ["curl"])
        self.assertEqual(status, "failed")
        self.assertEqual(agent.json.loads(self.block.read_text())["phase"], "failed")


class EvidenceTests(unittest.TestCase):
    def test_apt_history_requires_unique_marker_and_complete_transaction(self):
        history = ("Start-Date: today\nCommandline: apt-get -o Orbit::Task-ID=orbit-test install curl\n"
                   "Upgrade: curl:amd64 (1, 2)\nEnd-Date: later\n")
        with mock.patch.object(agent.Path, "read_text", return_value=history):
            self.assertEqual(agent.apt_history_changes("orbit-test"), {"curl:amd64": "2"})
            self.assertIsNone(agent.apt_history_changes("other"))
        with mock.patch.object(agent.Path, "read_text", return_value=history.replace("End-Date: later", "Error: failed")):
            self.assertIsNone(agent.apt_history_changes("orbit-test"))

    def test_dnf_plan_includes_dependencies_and_rejects_removals(self):
        output = ("Upgrading:\n curl x86_64 2-1 repo 1 M\nInstalling dependencies:\n"
                  " libx x86_64 1-1 repo 1 M\nTransaction Summary\nInstall 1 Package\nUpgrade 1 Package\n")
        with mock.patch.object(agent.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=output)):
            self.assertEqual(agent.dnf_transaction_plan(["curl"]), {"curl.x86_64": "0:2-1", "libx.x86_64": "0:1-1"})
        with mock.patch.object(agent.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=output + "Remove 1 Package\n")):
            self.assertIsNone(agent.dnf_transaction_plan(["curl"]))

    def test_rpm_requires_exact_history_inventory_match(self):
        guard = {"manager": "dnf", "marker": "orbit-test", "plan": {
            "targets": {"curl.x86_64": "0:2-1"}, "inventory_before": {"curl.x86_64": ["0:1-1"]}}}
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl.x86_64": ["0:2-1"]}), \
             mock.patch.object(agent, "dnf_history_changes", return_value=({"curl-2-1.x86_64"}, {"curl-1-1.x86_64"})), \
             mock.patch.object(agent, "package_processes_active", return_value=False):
            self.assertTrue(agent.verify_recovered_update(guard)[0])
        with mock.patch.object(agent, "verify_package_state", return_value=(True, "ok")), \
             mock.patch.object(agent, "package_snapshot", return_value={"curl.x86_64": ["0:2-1"]}), \
             mock.patch.object(agent, "dnf_history_changes", return_value=({"curl-2-1.x86_64"}, set())):
            self.assertFalse(agent.verify_recovered_update(guard)[0])


if __name__ == "__main__":
    unittest.main()
