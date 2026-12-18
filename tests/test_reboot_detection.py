import os
import sys
import unittest
from unittest import mock

if os.name == "nt":
    sys.modules["fcntl"] = mock.MagicMock()

import orbit_agent as agent


class RebootDetectionTests(unittest.TestCase):
    def detect(self, paths, results):
        with mock.patch.object(agent.Path, "exists", return_value=False), \
             mock.patch.object(agent.shutil, "which", side_effect=lambda name: paths.get(name)), \
             mock.patch.object(agent.subprocess, "run", side_effect=results), \
             mock.patch.object(agent.os, "uname", return_value=mock.Mock(release="5.1.x86_64"), create=True):
            return agent.check_needs_reboot()

    def test_dnf_plugin_without_standalone(self):
        results = [mock.Mock(returncode=1, stdout="Reboot is required", stderr="")]
        self.assertTrue(self.detect({"dnf": "/usr/bin/dnf"}, results))

    def test_missing_plugin_detects_new_kernel(self):
        results = [mock.Mock(returncode=1, stdout="", stderr="No such command"),
                   mock.Mock(returncode=0, stdout="kernel-core-5.2.x86_64 date\n", stderr="")]
        self.assertTrue(self.detect({"dnf": "/usr/bin/dnf", "rpm": "/usr/bin/rpm"}, results))

    def test_missing_plugin_and_same_kernel_is_unknown(self):
        results = [mock.Mock(returncode=1, stdout="", stderr="No such command"),
                   mock.Mock(returncode=0, stdout="kernel-core-5.1.x86_64 date\n", stderr="")]
        self.assertIsNone(self.detect({"dnf": "/usr/bin/dnf", "rpm": "/usr/bin/rpm"}, results))

    def test_new_kernel_overrides_negative_plugin(self):
        results = [mock.Mock(returncode=0, stdout="", stderr=""),
                   mock.Mock(returncode=0, stdout="kernel-core-5.2.x86_64 date\n", stderr="")]
        self.assertTrue(self.detect({"needs-restarting": "/usr/bin/needs-restarting", "rpm": "/usr/bin/rpm"}, results))

    def test_debian_without_reboot_marker(self):
        self.assertFalse(self.detect({"apt-get": "/usr/bin/apt-get"}, []))


if __name__ == "__main__":
    unittest.main()
