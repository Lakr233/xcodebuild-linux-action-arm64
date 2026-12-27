import subprocess
import unittest


class CleanupTests(unittest.TestCase):
    def test_mount_ownership(self):
        for actual, code in [(12, 0), (13, 1)]:
            script = """
target=/tmp/fixture
mount_id=12
mountpoint(){ return 0; }
findmnt(){ echo %d; }
sudo(){ echo "$@"; }
source scripts/unmount-workspace.sh
""" % actual
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(result.returncode, code)
            self.assertEqual(result.stdout.strip(), "" if code else "umount -- /tmp/fixture")
