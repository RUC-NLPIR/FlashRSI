"""Run the pinned Verified evaluator in Harbor's separate verifier."""

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation import process_single_item
from recalc import recalc_dataset, recalc_outputs


def main():
    root = Path(__file__).parent
    record = json.loads((root / "record.json").read_text(encoding="utf-8"))
    row, category = record["row"], record["category"]
    output = Path("/logs/artifacts") / f"{row['id']}_output.xlsx"
    if output.is_symlink() or output.parent.is_symlink():
        raise ValueError("SpreadsheetBench2 output must not be a symlink")
    with TemporaryDirectory() as directory:
        # Only the expected deliverable enters the grader. Original data-table
        # definitions must survive alongside LibreOffice's recalculated values.
        work = Path(directory)
        originals = work / "outputs"
        originals.mkdir()
        if output.is_file():
            shutil.copyfile(output, originals / output.name)
        dataset = recalc_dataset(
            str(root / "data" / category), work_dir=str(work / "data")
        )
        outputs = recalc_outputs(str(originals), work_dir=str(work / "recalculated"))
        result, _ = process_single_item(
            row, dataset, outputs, {}, category, orig_outputs_dir=str(originals)
        )
    log = Path("/logs/verifier")
    log.mkdir(parents=True, exist_ok=True)
    (log / "native-result.json").write_text(json.dumps(result))
    if result.get("graded") is False:
        raise RuntimeError(result["error_message"])
    (log / "reward.json").write_text(
        json.dumps(
            {
                "reward": result["accuracy"],
                "regression_accuracy": result["regression_accuracy"],
                "modification_accuracy": result["modification_accuracy"],
            }
        )
    )


if __name__ == "__main__":
    main()
