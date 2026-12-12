"""Regression tests for memory.check(): each node file gets exactly one index line.

    python3 -m unittest discover -s tests
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import memory


class CheckIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        memory.MEMORY_DIR = os.path.join(root, "memory")
        memory.NODES_DIR = os.path.join(memory.MEMORY_DIR, "nodes")
        memory.INSTRUCTIONS = os.path.join(memory.MEMORY_DIR, "instructions.md")
        memory.INDEX = os.path.join(memory.MEMORY_DIR, "index.md")
        memory.HISTORY_DIR = os.path.join(root, "history")
        os.makedirs(memory.MEMORY_DIR)
        # A .git dir makes ensure() skip `git init` + the initial commit;
        # these tests are about index bookkeeping, not versioning.
        os.makedirs(os.path.join(memory.MEMORY_DIR, ".git"))
        memory.ensure()

    def tearDown(self):
        self.tmp.cleanup()

    def _node(self, slug):
        with open(os.path.join(memory.NODES_DIR, slug + ".md"), "w") as f:
            f.write("---\ndescription: about %s\n---\n" % slug)

    def _index(self):
        with open(memory.INDEX) as f:
            return f.read()

    def test_dotted_and_plain_names_are_listed_once(self):
        for slug in ("alice", "dr.smith", "cafe"):
            self._node(slug)
        memory.check()
        first = self._index()
        for slug in ("alice", "dr.smith", "cafe"):
            self.assertEqual(first.count("(nodes/%s.md)" % slug), 1, slug)
        added, _ = memory.check()
        self.assertEqual(added, [])
        self.assertEqual(self._index(), first)

    def test_unicode_name_is_listed_once(self):
        self._node("café")
        memory.check()
        memory.check()
        self.assertEqual(self._index().count("(nodes/café.md)"), 1)


if __name__ == "__main__":
    unittest.main()
