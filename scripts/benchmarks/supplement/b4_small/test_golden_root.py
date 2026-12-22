"""golden_root must survive udev's window in which a partition is listed without its filesystem."""
import ast
import types
from pathlib import Path

import pytest


@pytest.mark.parametrize("name", ["reuse_guest.py", "cold_guest.py"])
@pytest.mark.parametrize("late", [0, 1, 5, 99])
def test_waits_for_the_probe(name, late):
    tree = ast.parse((Path(__file__).parent / name).read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "golden_root")
    calls = []

    def disk(vid, gib):
        calls.append(vid)
        if len(calls) == 1 and late:
            return {"name": "vdb"}
        fs = "ext4" if len(calls) > late else None
        return {"name": "vdb", "children": [{"name": "vdb1", "fstype": fs, "size": 9 * 2**30}, {"name": "vdb15", "fstype": "vfat", "size": 1}]}

    env = {"disk": disk, "time": types.SimpleNamespace(sleep=lambda s: None),
           "subprocess": types.SimpleNamespace(run=lambda *a, **k: None)}
    exec(compile(ast.Module([fn], []), name, "exec"), env)
    if late > 60:
        with pytest.raises(RuntimeError, match="not found"):
            env["golden_root"]("v", 20)
    else:
        assert env["golden_root"]("v", 20)[1]["name"] == "vdb1"
