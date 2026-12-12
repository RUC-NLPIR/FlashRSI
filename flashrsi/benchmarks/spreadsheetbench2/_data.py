"""Render workbook rows as Harbor tasks; upstream evaluator bytes stay unchanged."""

import hashlib
import json
import os
import re
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from filelock import FileLock
from huggingface_hub import constants, hf_hub_download

from flashrsi.benchmarks._git import _download_git

_SOURCE = "KAKA22/SpreadsheetBench-v2"
_REVISION = "5a2215ed4121945ab09d8723df2995602090b042"
_ARCHIVE = "spreadsheetbench-v2-09-10.zip"
_UPSTREAM = "https://github.com/RUCKBReasoning/SpreadsheetBench-2.git"
_UPSTREAM_REVISION = "a7bdc2d358e052d35a94768e1f487c0d9e9c0011"
_CATEGORIES = ("Debugging", "Financial_Model", "Template")


_DOCKERFILE = "SWE-agent/spreadsheet.Dockerfile"
_ORIGINAL_FILES = (
    "evaluation/evaluation.py",
    "evaluation/open_spreadsheet.py",
    _DOCKERFILE,
)
_TOOLS = (
    "SWE-agent/tools/view_xlsx/bin/view_xlsx",
    "SWE-agent/tools/submit/bin/submit",
)
_INPUT_HELPERS = (
    "harbor/sanitize_input.py",
    "harbor/sanitize_package.py",
    "harbor/unused_strings.py",
)
_RECALC = (
    "evaluation/open_spreadsheet.py",
    "evaluation/recalc.py",
    "evaluation/datatables.py",
)
_VERIFIED_FILES = (
    *_ORIGINAL_FILES,
    *_TOOLS,
    *_INPUT_HELPERS,
    *_RECALC[1:],
    "evaluation/root_failures.py",
)


def _release(version):
    if version == "original":
        return _REVISION, _UPSTREAM_REVISION, _ARCHIVE, _ORIGINAL_FILES
    if version == "verified":
        return (
            "639f0bb8ddcc547cc35d40b8270458935cc8da64",
            "3f71185636520f659f1edf303bd1b4d5451bb46b",
            "spreadsheetbench-v2-verified.zip",
            _VERIFIED_FILES,
        )
    raise ValueError("SpreadsheetBench2 version must be original or verified")


def _prepare_tasks(category, data_path, prepared=None, version="original"):
    revision, code_revision, archive_name, resources = _release(version)
    verified = version == "verified"
    if prepared:
        native = {name: Path(prepared["code"][name]).read_bytes() for name in resources}
    else:
        paths = ["evaluation", "SWE-agent"]
        if verified:
            paths.append("harbor")
        upstream = _download_git(_UPSTREAM, code_revision, paths)
        native = {name: (upstream / name).read_bytes() for name in resources}
    dockerfile = native[_DOCKERFILE].decode("utf-8").replace("\r\n", "\n")
    archive_root = "spreadsheetbench-v2-verified" if verified else "spreadsheetbench-v2"
    categories = _CATEGORIES if category == "all" else (category,)
    root = None
    if data_path is not None:
        if not isinstance(data_path, (str, Path)) or not str(data_path).strip():
            raise ValueError(
                "SpreadsheetBench2 data_path must be a native dataset directory"
            )
        root = Path(data_path).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"SpreadsheetBench2 directory does not exist: {root}")
    directories = []
    with ExitStack() as stack:
        archive = None
        if root is None:
            archive = stack.enter_context(
                ZipFile(
                    prepared["archive"]
                    if prepared
                    else hf_hub_download(
                        _SOURCE,
                        archive_name,
                        repo_type="dataset",
                        revision=revision,
                    )
                )
            )

        def read(category, relative):
            path = PurePosixPath(relative)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in relative
                or ":" in relative
            ):
                raise ValueError(f"Invalid SpreadsheetBench2 relative path: {relative}")
            if archive is not None:
                return archive.read(f"{archive_root}/{category}/{relative}")
            file = (root / category / relative).resolve()
            if not file.is_relative_to(root):
                raise ValueError(
                    "SpreadsheetBench2 data path escapes dataset directory"
                )
            return file.read_bytes()

        for selected in categories:
            rows = json.loads(read(selected, "dataset.json"))
            for row in rows:
                if not isinstance(row, dict) or any(
                    not isinstance(row.get(key), str) or not row[key].strip()
                    for key in (
                        "id",
                        "instruction",
                        "spreadsheet_path",
                        "golden_response_path",
                        "answer_position",
                    )
                ):
                    raise ValueError(
                        "SpreadsheetBench2 row requires native nonempty string fields"
                    )
                if not re.fullmatch(r"[A-Za-z0-9_-]+", row["id"]):
                    raise ValueError(
                        "SpreadsheetBench2 id must use letters, digits, underscores or hyphens"
                    )
                directories.append(
                    _materialize(
                        selected,
                        row,
                        read(selected, row["spreadsheet_path"]),
                        read(selected, row["golden_response_path"]),
                        native,
                        dockerfile,
                        verified,
                    )
                )
    return directories, (
        {"source": "local", "revision": "local", "data_path": str(root)} if root else {}
    )


def _original_files(category, row, workbook, golden, native, dockerfile):
    package = Path(__file__).parent
    recalculate = (package / "_recalculate.py").read_bytes()
    # Preserve the original filename: the official Debugging grader selects
    # Color / Embedded comparison modes from spreadsheet_path.
    private_input = "original/" + PurePosixPath(row["spreadsheet_path"]).name
    record = {
        "category": category,
        "row": {
            **row,
            "spreadsheet_path": private_input,
            "golden_response_path": "golden.xlsx",
        },
    }
    return {
        "environment/Dockerfile": (
            dockerfile + "\n"
            "RUN pip install tqdm\n"
            "COPY open_spreadsheet.py _recalculate.py /opt/spreadsheetbench2/\n"
            "COPY input.xlsx /app/input.xlsx\n"
            "RUN /usr/local/bin/python /opt/spreadsheetbench2/_recalculate.py /app/input.xlsx\n"
            "RUN mkdir -p /logs/artifacts && chmod 444 /app/input.xlsx\n"
            "WORKDIR /app\n"
        ).encode(),
        "environment/input.xlsx": workbook,
        "environment/open_spreadsheet.py": native["evaluation/open_spreadsheet.py"],
        "environment/_recalculate.py": recalculate,
        # Harbor builds a separate verifier from tests/, not environment/.
        # Install the same native tools there; private grading files belong
        # only to that container, never in the agent's image.
        # Separate mode skips verifier test upload: this private image must
        # already contain /tests. Its context is never used for the agent.
        "tests/Dockerfile": (
            dockerfile + "\nRUN pip install tqdm\nCOPY . /tests/\n"
        ).encode(),
        "tests/test.sh": b"#!/bin/bash\nset -euo pipefail\n/usr/local/bin/python /tests/_verify.py\n",
        "tests/_verify.py": (package / "_verify.py").read_bytes(),
        "tests/_recalculate.py": recalculate,
        "tests/evaluation.py": native["evaluation/evaluation.py"],
        "tests/open_spreadsheet.py": native["evaluation/open_spreadsheet.py"],
        "tests/record.json": json.dumps(record, ensure_ascii=False).encode(),
        "tests/" + private_input: workbook,
        "tests/golden.xlsx": golden,
    }


def _verified_files(category, row, workbook, golden, native, dockerfile):
    package = Path(__file__).parent
    # Both Docker builds use the upstream recipe, including its COPY of the CLI tools.
    files = {
        f"{context}/{tool}": native[tool]
        for context in ("environment", "tests")
        for tool in _TOOLS
    }
    for name in (*_RECALC, *_INPUT_HELPERS):
        files["environment/prepare/" + Path(name).name] = native[name]
    for name in (*_RECALC, "evaluation/evaluation.py", "evaluation/root_failures.py"):
        files["tests/" + Path(name).name] = native[name]
    # Keep the original filenames for Debugging's filename-based comparison modes.
    # The verifier needs the untouched golden as well as its recalculated copy.
    root = f"tests/data/{category}/"
    files.update(
        {
            "environment/prepare/input.xlsx": workbook,
            "environment/prepare/prepare.py": (
                package / "_verified_input.py"
            ).read_bytes(),
            "environment/Dockerfile": (
                dockerfile + "\nWORKDIR /app\n"
                "RUN --mount=type=bind,source=prepare,target=/opt/prepare "
                f"python /opt/prepare/prepare.py {category}\n"
                "RUN mkdir -p /logs/artifacts && chmod 444 /app/input.xlsx\n"
            ).encode(),
            "tests/Dockerfile": (
                dockerfile + "\nENV SSB_DATA_ROOT=/tests/data\nCOPY . /tests/\n"
            ).encode(),
            "tests/test.sh": b"#!/bin/bash\nset -euo pipefail\n/usr/local/bin/python /tests/_verify.py\n",
            "tests/_verify.py": (package / "_verified_verify.py").read_bytes(),
            "tests/record.json": json.dumps(
                {"category": category, "row": row}, ensure_ascii=False
            ).encode(),
            root + row["spreadsheet_path"]: workbook,
            root + row["golden_response_path"]: golden,
        }
    )
    return files


def _materialize(category, row, workbook, golden, native, dockerfile, verified):
    from harbor.models.task.task import Task as HarborTask

    files = {
        "instruction.md": (
            row["instruction"] + "\n\nSpreadsheetBench2 task environment:\n"
            "Use your native shell tool to work with files in /app.\n"
            "The task's Python interpreter is /usr/local/bin/python; "
            "it is separate from the harness Python environment.\n"
            "Input workbook: /app/input.xlsx (read-only).\n"
            f"Save the completed workbook to /logs/artifacts/{row['id']}_output.xlsx.\n"
            "The host evaluates that output workbook after the session ends.\n"
        ).encode(),
        "task.toml": (
            'version = "1.0"\n[metadata]\n'
            f'category = "{category}"\n'
            "[agent]\ntimeout_sec = 1800\n"
            '[verifier]\ntimeout_sec = 600\nenvironment_mode = "separate"\n'
            "[environment]\nbuild_timeout_sec = 1800\ncpus = 2\nmemory_mb = 4096\n"
        ).encode(),
    }
    build = _verified_files if verified else _original_files
    files.update(build(category, row, workbook, golden, native, dockerfile))
    digest = hashlib.sha256()
    for name, content in sorted(files.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    fingerprint = digest.hexdigest()
    cache = (
        Path(constants.HF_HOME).resolve() / "flashrsi/spreadsheetbench2" / fingerprint
    )
    if os.name == "nt" and not str(cache).startswith("\\\\?\\"):
        cache = Path("\\\\?\\" + str(cache))
    cache.mkdir(parents=True, exist_ok=True)
    destination = cache / f"{category.lower().replace('_', '-')}-{row['id']}"
    with FileLock(str(cache / ".lock")):
        checksum_file = cache / "checksum.txt"
        if not destination.exists():
            with TemporaryDirectory(dir=cache, prefix=".prepare-") as temp:
                task_dir = Path(temp) / destination.name
                for name, content in files.items():
                    path = task_dir / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                checksum = HarborTask(task_dir).checksum
                task_dir.rename(destination)
                checksum_file.write_text(checksum, encoding="utf-8")
        if not checksum_file.is_file() or HarborTask(
            destination
        ).checksum != checksum_file.read_text(encoding="utf-8"):
            raise ValueError(
                "SpreadsheetBench2 generated task cache changed; use a fresh cache"
            )
    return destination
