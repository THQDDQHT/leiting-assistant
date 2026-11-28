import subprocess
import sys
from pathlib import Path

from tools.check_project import check_all
from tools.pack_for_mfa import pack_to

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_all_maa_schemas_and_references_valid():
    errors = check_all()
    assert errors == [], "项目完整性校验发现错误：\n" + "\n".join(errors)


def test_maafw_cpp_engine_loads_pipeline_bundle(tmp_path: Path):
    # AgentServer 与 Framework 主库在 maafw 中互斥，需在独立子进程验证 C++ Resource 加载。
    script = "\n".join(
        [
            "from maa.resource import Resource",
            "from maa.toolkit import Toolkit",
            f"Toolkit.init_option({str(tmp_path)!r})",
            "res = Resource()",
            f"job = res.post_bundle({str(PROJECT_ROOT / 'assets' / 'resource')!r}).wait()",
            "assert job.succeeded, f'bundle load failed: {job.status}'",
            "nodes = set(res.node_list)",
            "for n in ('Task_StartupAndHome', 'Task_DeepSpaceCruise', 'Task_SessionReport'):",
            "    assert n in nodes, f'missing {n}'",
            "print(len(nodes))",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert int(proc.stdout.strip().splitlines()[-1]) >= 40


def test_pack_for_mfa_outputs_complete_bundle(tmp_path: Path):
    out = pack_to(tmp_path, python_exec=r"D:\projects\leiting-assistant\.venv\Scripts\python.exe")
    assert (out / "interface.json").exists()
    assert (out / "resource" / "pipeline" / "00_common_router.json").exists()
    assert (out / "agent" / "main.py").exists()

