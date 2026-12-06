"""Stand in for an installed TestRunner with invented reports and logs."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

BANNER = "Farming Simulator 25 TestRunner - Version 0.9.24 - build date 2026-11-03 13:17"
MODULES = (
    "DXTCheck", "MipMapCheck", "TextureCheck", "I3DCheck", "ModDescCheck", "PreFabCheck", "VehicleCheck", "PlaceableCheck",
    "MapCheck", "SlotCheck", "ObsoleteFiles", "PublicLuaCheck", "EditorCheck", "ShaderCheckEditor",
)
EDITOR_GROUPS = {"EditorCheck", "ShaderCheckEditor"}


def write_report(xml: Path, unpacked: Path, game: Path, editor: Path, scenario: str) -> None:
    outcome = "FAIL" if scenario == "failed-report" else "PASS"
    report = ET.Element("testResult")
    metadata = ET.SubElement(report, "metaData")
    ET.SubElement(metadata, "version").text = "0.9.23" if scenario == "version-mismatch" else "0.9.24"
    ET.SubElement(metadata, "builddate").text = "2026-11-03 13:17:00"
    config = ET.SubElement(metadata, "config")
    ET.SubElement(config, "testdatapath").text = str(unpacked)
    ET.SubElement(config, "gamepath").text = str(game)
    ET.SubElement(ET.SubElement(config, "output"), "directory").text = str(xml.parent)
    results = ET.SubElement(report, "results", testrunOutcome=outcome)
    ET.SubElement(results, "dataCollectorResults", outcome="PASS", total="6", failed="0",
                  succeeded="5" if scenario == "collector-count" else "6")
    modules = ET.SubElement(results, "moduleResults", outcome=outcome, total="15",
                           failed="1" if outcome == "FAIL" else "0", succeeded="14" if outcome == "FAIL" else "15")
    for name in MODULES:
        if name == "ModDescCheck" and scenario == "missing-module":
            continue
        passed = "False" if name == "ModDescCheck" and scenario in {"failed-report", "failed-module"} else "True"
        group = ET.SubElement(modules, "testGroup", name=name, passed=passed)
        if name in EDITOR_GROUPS:
            ET.SubElement(group, "editorPath").text = str(editor.with_name("WrongEditor.exe") if scenario == "wrong-editor" else editor)
    ET.SubElement(modules, "descriptionExample", name="DescBuilder")
    ET.ElementTree(report).write(xml, encoding="utf-8", xml_declaration=True)
    if scenario == "malformed-report":
        with xml.open("ab") as stream:
            stream.write(b"<broken>")
    if scenario == "extra-report":
        xml.with_name("testResult_unrelated_PASS.xml").write_bytes(xml.read_bytes())


def run(args: list[str], scenario: str) -> int:
    archive, game, editor, output = (Path(args[index]) for index in (0, 2, 4, 6))
    assert args == [str(archive), "-g", str(game), "-e", str(editor), "--outputPath", str(output), "--logPath", str(output),
                    "--verbose", "--noPause", "--disableAutoOpen"]
    assert archive == Path(os.environ["FIXTURE_ZIP_PATH"])
    assert game == output.parent.parent / "Game installation"
    assert editor == output.parent.parent / "Editor installation" / "GIANTS_Editor.exe"
    with ZipFile(archive) as package:
        assert package.read("modDesc.xml") == b"<modDesc/>"

    print(BANNER, flush=True)
    if scenario == "timeout":
        time.sleep(1)
        return 0
    unpacked = output / f"{archive.stem}_tmp_123"
    stem = f"testResult_{unpacked.name}_{'FAIL' if scenario == 'failed-report' else 'PASS'}"
    xml = output / f"{stem}.xml"
    html = output / f"{stem}.html"
    log = [f"INFO Config - Config.{name}: {path}" for name, path in (
        ("test_data_path", unpacked), ("game_path", game), ("editor_path", editor), ("output_dir", output),
    )]
    if scenario == "skipped-editor":
        log.extend(("INFO EditorCheck - Skipping Editor Check due to set 'SKIP_GUI_PROGRAMS' flag",
                    "INFO ShaderCheckEditor - Skipping Editor Shader Check due to set 'SKIP_GUI_PROGRAMS' flag"))
    else:
        log.extend(f"INFO {name} - No i3d files to check." for name in sorted(EDITOR_GROUPS))
    log.extend(f"INFO AbstractModule - module {name} result: {'FAILURE' if name == 'ModDescCheck' and scenario == 'failed-report' else 'SUCCESS'}"
               for name in (*MODULES, "DescBuilder"))
    if scenario != "missing-report":
        write_report(xml, unpacked, game, editor, scenario)
        html.write_text("<html><title>Fixture result</title></html>", encoding="utf-8")
        log.extend(f"INFO TestRunner - Saving test result to '{report.as_posix()}'" for report in (html, xml))
    if scenario != "unfinished":
        log.append("INFO root - Finished execution")
    lines = "".join(f"13:17:{second:02d} {line}\n" for second, line in enumerate(log))
    (output / "TestRunner.log").write_text(f"{BANNER}\n{lines}", encoding="utf-8")
    if scenario == "changed-zip":
        try:
            with ZipFile(archive, "a") as package:
                package.writestr("changed.txt", "Changed after TestRunner opened the ZIP.")
        except PermissionError:
            print("Fixture could not write the ZIP.")
    return 17 if scenario == "nonzero" else 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:], os.environ.get("FIXTURE_TESTRUNNER_SCENARIO", "pass")))
